#!/bin/bash
# Keep a backup of the Pi's network profiles and restore them if a power cut has wiped them.
#
#   sudo ./net-backup.sh             # back up the current profiles (push.sh runs this)
#   sudo ./net-backup.sh --restore   # restore wiped profiles, then back up (net-backup.service, at boot)
#   sudo ./net-backup.sh --status    # show what is backed up
#
# The buoys are switched off by pulling power. If that happens just after NetworkManager has rewritten
# a profile, the file can be left empty (ext4 keeps the rename but not the data), and the Pi no longer
# knows its Wi-Fi network: it boots fine but never joins it. Seen on drifter3, 2026-11-05: the netplan
# file and the profile made from it were both 0 bytes.
#
# Profiles: /etc/NetworkManager/system-connections/*.nmconnection and /etc/netplan/*.yaml (Raspberry
# Pi OS keeps NetworkManager profiles in either). Backups go to /var/lib/drifter-net-backup (root only:
# they hold Wi-Fi passwords), written atomically and synced, and only when a profile changed.
#
# At boot (before NetworkManager starts) a backed-up profile is restored when its file is empty or
# unreadable, or when it is missing and either an empty half-written temp file is left in its place or
# no Wi-Fi profile survives at all. A profile deleted on purpose stays deleted (the next backup drops it),
# as long as another Wi-Fi profile remains or the backup has run since (push.sh, or the next boot).

set -euo pipefail
umask 077  # the backups hold Wi-Fi passwords
BACKUP=${NET_BACKUP_DIR:-/var/lib/drifter-net-backup}
# (both overridable for testing)
read -ra DIRS <<< "${NET_PROFILE_DIRS:-/etc/NetworkManager/system-connections /etc/netplan}"
MODE=backup
case "${1:-}" in
    --restore) MODE=restore ;;
    --status) MODE=status ;;
    ""|--backup) ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 1 ;;
esac
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $*" >&2; exit 1; }

log() { echo "net-backup: $*"; }
# a profile worth keeping: not empty, and looks like a keyfile or netplan YAML
valid() { [ -s "$1" ] && grep -qE '^\[connection\]|^network:' "$1"; }
is_wifi() { grep -qE '^type=(wifi|802-11-wireless)|^ *wifis:' "$1" 2>/dev/null; }
patterns() { case "$1" in */netplan) echo "*.yaml" ;; *) echo "*.nmconnection" ;; esac; }

wifi_left() {  # any valid Wi-Fi profile on disk?
    local d f
    for d in "${DIRS[@]}"; do
        for f in "$d"/$(patterns "$d"); do
            [ -f "$f" ] && valid "$f" && is_wifi "$f" && return 0
        done
    done
    return 1
}

restore() {
    local d f live name n=0 wifi=0
    wifi_left && wifi=1
    for d in "${DIRS[@]}"; do
        [ -d "$BACKUP$d" ] || continue
        for f in "$BACKUP$d"/*; do
            [ -f "$f" ] || continue
            name=$(basename "$f")
            live="$d/$name"
            if [ -e "$live" ]; then
                valid "$live" && continue
                why="empty or unreadable"
            elif compgen -G "$live.??????" > /dev/null; then
                why="missing, with a half-written temp file left"
            elif [ "$wifi" -eq 0 ] && is_wifi "$f"; then
                why="missing, and no Wi-Fi profile left"
            else
                continue
            fi
            install -D -m 600 -o root -g root "$f" "$live"
            log "restored $live ($why)"
            n=$((n + 1))
        done
        # empty temp files from an interrupted write (name.XXXXXX)
        for f in "$d"/*.??????; do
            [ -f "$f" ] && [ ! -s "$f" ] && rm -f "$f" && log "removed empty temp file $f"
        done
    done
    if [ "$n" -gt 0 ]; then
        sync
        # netplan's profiles are generated before any service runs: regenerate them from the restored YAML
        compgen -G "/etc/netplan/*.yaml" > /dev/null && command -v netplan > /dev/null && netplan generate
    fi
    return 0
}

backup() {
    local d f dest n=0 healthy=1
    for d in "${DIRS[@]}"; do
        for f in "$d"/*.??????; do [ -f "$f" ] && healthy=0; done
        for f in "$d"/$(patterns "$d"); do
            [ -f "$f" ] || continue
            if ! valid "$f"; then
                log "not backing up $f: empty or unreadable (restore with --restore)"
                healthy=0
                continue
            fi
            dest="$BACKUP$f"
            cmp -s "$f" "$dest" 2>/dev/null && continue
            install -d -m 700 "$(dirname "$dest")"
            install -m 600 "$f" "$dest.tmp"
            sync "$dest.tmp"
            mv -f "$dest.tmp" "$dest"
            log "backed up $f"
            n=$((n + 1))
        done
    done
    # drop backups of profiles deleted on purpose, but only from a healthy, Wi-Fi-connected set
    if [ "$healthy" -eq 1 ] && wifi_left; then
        for d in "${DIRS[@]}"; do
            for f in "$BACKUP$d"/*; do
                [ -f "$f" ] || continue
                if [ ! -e "$d/$(basename "$f")" ]; then
                    rm -f "$f"
                    log "dropped backup of deleted $d/$(basename "$f")"
                    n=$((n + 1))
                fi
            done
        done
    fi
    [ "$n" -eq 0 ] || sync
    return 0
}

case "$MODE" in
    restore) restore; backup ;;
    backup) backup ;;
    status)
        if [ -d "$BACKUP" ]; then
            find "$BACKUP" -type f -printf '%TY-%Tm-%Td %TH:%TM  %s bytes  %P\n' | sed "s|  etc/|  /etc/|" | sort -k4
        else
            echo "no backup yet"
        fi
        ;;
esac

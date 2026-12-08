#!/bin/bash
# Base station Wi-Fi fallback: if no saved network is around, start the base station's own hotspot, so
# the web app can still be reached (runs as drifterbase-wifi.service, as root).
#
#   ~/drifter/wifi-fallback.sh
#
# Every few seconds it looks at wlan0 (the Pi's own Wi-Fi; the radio link's Alfa is not touched):
# - on a saved network: nothing to do
# - not connected for BOOT_GRACE s after boot, or LOST_GRACE s after losing a network: rescan, and
#   if a saved network is in range give NetworkManager JOIN_WAIT s more to join it; otherwise start
#   the hotspot (NetworkManager profile drifterbase-hotspot, made by install-base.sh: 10.42.0.1, with
#   DHCP for whoever joins)
# - on the hotspot: every RETRY_EVERY s, when no person is connected (the drifters don't count), stop it
#   for up to LEAVE_WAIT s to look for saved networks, and start it again if none is joined. The web
#   app's "Try saved networks now" does the same at once (it touches $RETRY_FILE).
# The drifters never do this: they only join saved networks (including this hotspot, as a last choice).

set -uo pipefail
IFACE=${WIFI_IFACE:-wlan0}
HOTSPOT=drifterbase-hotspot
RETRY_FILE=/run/drifterbase-wifi-retry
LEASES=/var/lib/NetworkManager/dnsmasq-$IFACE.leases
BOOT_GRACE=60
LOST_GRACE=45
JOIN_WAIT=60
RETRY_EVERY=300
LEAVE_WAIT=45
TICK=5

log() { echo "$*"; }
now() { cut -d. -f1 /proc/uptime; }
state() { nmcli -e no -t -f GENERAL.STATE dev show "$IFACE" 2>/dev/null | sed -n 's/^GENERAL.STATE:\([0-9]*\).*/\1/p'; }
current() { nmcli -e no -t -f GENERAL.CONNECTION dev show "$IFACE" 2>/dev/null | sed -n 's/^GENERAL.CONNECTION://p'; }
connected() { [ "$(state)" = 100 ] && [ -n "$(current)" ]; }
on_hotspot() { [ "$(current)" = "$HOTSPOT" ]; }
have_hotspot() { nmcli -t -f NAME con show 2>/dev/null | grep -qxF "$HOTSPOT"; }

known_ssids() {  # saved client networks
    local u
    for u in $(nmcli -t -f UUID,TYPE con show 2>/dev/null | awk -F: '$2 == "802-11-wireless" { print $1 }'); do
        nmcli -e no -t -f 802-11-wireless.mode,802-11-wireless.ssid con show "$u" 2>/dev/null |
            awk -F: '/^802-11-wireless.mode:ap/ { ap = 1 } /^802-11-wireless.ssid:/ { sub(/^[^:]*:/, ""); s = $0 }
                     END { if (!ap && s != "") print s }'
    done
}

known_in_range() {
    local known visible
    known=$(known_ssids)
    [ -n "$known" ] || return 1
    visible=$(nmcli -e no -t -f SSID dev wifi list ifname "$IFACE" --rescan yes 2>/dev/null)
    grep -qxFf <(echo "$known") <<< "$visible"
}

people() {  # devices on the hotspot other than drifters (by their DHCP hostname)
    local n=0 mac host
    for mac in $(iw dev "$IFACE" station dump 2>/dev/null | awk '/^Station/ { print $2 }'); do
        host=$(awk -v m="$mac" 'tolower($2) == tolower(m) { print $4 }' "$LEASES" 2>/dev/null)
        case "$host" in drifter*) ;; *) n=$((n + 1)) ;; esac
    done
    echo "$n"
}

start_hotspot() {
    if ! have_hotspot; then
        [ -n "${warned:-}" ] || log "no $HOTSPOT profile (install-base.sh makes it): cannot start a hotspot"
        warned=1
        return 1
    fi
    if out=$(nmcli con up "$HOTSPOT" 2>&1); then
        log "hotspot $HOTSPOT on (10.42.0.1)"
    else
        log "could not start the hotspot: $(echo "$out" | tail -n 1)"
    fi
    hotspot_since=$(now)
}

lost_since=$(now)
grace=$BOOT_GRACE
hotspot_since=0
joining=0
up=""
rm -f "$RETRY_FILE"
log "watching $IFACE: hotspot if no saved network within ${BOOT_GRACE}s"

while true; do
    t=$(now)
    if on_hotspot; then
        asked=0
        if [ -e "$RETRY_FILE" ]; then
            rm -f "$RETRY_FILE"
            asked=1
            log "asked to look for saved networks"
        fi
        if [ "$asked" -eq 1 ] || { [ $((t - hotspot_since)) -ge $RETRY_EVERY ] && [ "$(people)" -eq 0 ] &&
                                   [ -n "$(known_ssids)" ]; }; then
            log "stopping the hotspot to look for saved networks"
            nmcli con down "$HOTSPOT" > /dev/null 2>&1
            nmcli dev wifi rescan ifname "$IFACE" > /dev/null 2>&1
            end=$(( $(now) + LEAVE_WAIT ))
            while [ "$(now)" -lt "$end" ] && ! connected; do sleep 2; done
            if connected && ! on_hotspot; then
                log "joined $(current)"
                lost_since=$(now)
                grace=$LOST_GRACE
            else
                log "no saved network joined"
                start_hotspot
            fi
        fi
        up=""
        lost_since=$(now)  # if the hotspot is stopped from outside, the grace starts from then
        grace=$LOST_GRACE
        joining=0
    elif connected; then
        c=$(current)
        [ "$c" = "$up" ] || log "on $c"
        up=$c
        lost_since=$t
        grace=$LOST_GRACE
        joining=0
    else
        if [ -n "$up" ]; then
            log "lost $up"
            up=""
        fi
        if [ $((t - lost_since)) -ge "$grace" ]; then
            if [ "$joining" -eq 0 ] && known_in_range; then
                log "a saved network is in range: waiting up to ${JOIN_WAIT}s for it"
                joining=1
                lost_since=$((t - grace + JOIN_WAIT))
            else
                log "no saved network joined: starting the hotspot"
                start_hotspot
                joining=0
            fi
        fi
    fi
    sleep "$TICK"
done

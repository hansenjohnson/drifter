#!/bin/bash
# Push the drifter software (drifter/, radio/ and the live-streaming code) to one or more drifter Pis.
#
#   ./push.sh drifter2                  # drifter2.local, or a Host alias from ~/.ssh/config
#   ./push.sh drifter1 drifter2 drifter3
#   ./push.sh --no-restart drifter2     # copy files but leave a running recording alone
#   ./push.sh --provision drifter3      # first set up drivers, packages, gpsd and chrony
#   ./push.sh --provision --wfb drifter3   # ... and the wfb-ng radio link
#
# For each Pi it copies deploy.sh, recorder.py, provision.sh, the radio scripts and the services from
# drifter/ and radio/ to /home/admin/drifter/ (all in the one folder), and the live-streaming code
# (python/src/tdoa/common and drifter) to /home/admin/drifter/py/. It installs and
# enables deploy.service, installs stream.service without enabling it, and writes a VERSION file
# (the git commit of this repo, recorded in every .log). It then restarts recording and shows the
# start of its log; the new run starts a new dep_NN folder. With --provision it runs provision.sh
# first and reboots the Pi if needed. On units with the wfb-ng radio installed it also copies
# the buoy key (~/.config/drifter/wfb/drone.key) and enables wfb-tx and stream. It also enables
# net-backup.service and backs up the Pi's network profiles, which are restored at boot if a power
# cut wipes them (net-backup.sh), and led.service, the status light, where SPI is on (provision.sh
# turns it on). It authorizes the base station's ssh key (~/.config/drifter/base.pub,
# from push-base.sh), so the base station's web app can change settings. deploy.env, the web app's
# per-drifter settings, is left alone.

set -euo pipefail

REMOTE_USER="admin"
REMOTE_DIR="/home/admin/drifter"    # must match deploy.service and SCRIPT_DIR in deploy.sh
REPO="$(cd "$(dirname "$0")" && pwd)"
# repo paths; on the Pi they all go in REMOTE_DIR
FILES=(drifter/deploy.sh drifter/recorder.py drifter/provision.sh drifter/net-backup.sh
       drifter/systemd/deploy.service drifter/systemd/stream.service
       drifter/systemd/wfb-tx.service drifter/systemd/net-backup.service drifter/systemd/led.service
       radio/install-wfb.sh radio/wfb-setup.sh radio/wfb-tx.sh radio/wfb-power.sh radio/wfb-radio.sh)
SOURCES=(drifter radio python/src)  # for the -dirty warning
WFB_KEY="$HOME/.config/drifter/wfb/drone.key"   # buoy key for the wfb-ng link (wfb_keygen)
BASE_PUB="$HOME/.config/drifter/base.pub"       # the base station's ssh key (push-base.sh fetches it)

usage() { sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

RESTART=1
PROVISION=0
WFB=0
HOSTS=()
for arg in "$@"; do
    case "$arg" in
        --no-restart) RESTART=0 ;;
        --provision) PROVISION=1 ;;
        --wfb) WFB=1 ;;
        -h|--help) usage ;;
        -*) echo "Unknown option: $arg" >&2; usage 1 ;;
        *) HOSTS+=("$arg") ;;
    esac
done
[ ${#HOSTS[@]} -gt 0 ] || usage 1

# Catch a broken setting such as CHANNELS="2 (missing quote): bash still parses it, but the
# quote swallows the following lines and leaves EXT_DIRECTORY, SCRIPT_DIR etc. empty
if bad=$(grep -nE '^[A-Z_]+="[^"]*$|^[A-Z_]+="[^"]*"[^"#[:space:]]' "$REPO/drifter/deploy.sh"); then
    echo "drifter/deploy.sh has a setting with unbalanced quotes; not pushing:" >&2
    echo "$bad" >&2
    exit 1
fi
for var in EXT_DIRECTORY SCRIPT_DIR CHANNELS SAMPLE_RATE FILE_DURATION; do
    val=$(bash -c "eval \"\$(sed -n '/^# Configuration/,/^STARTUP_LOG/p' '$REPO/drifter/deploy.sh')\"; echo \"\$$var\"")
    if [ -z "$val" ]; then
        echo "drifter/deploy.sh: $var is empty; not pushing" >&2
        exit 1
    fi
done

# Version stamp: commit (with -dirty if there are uncommitted changes), push time and who pushed
VERSION="$(git -C "$REPO" describe --always --dirty 2>/dev/null || echo unknown)"
VERSION_LINE="$VERSION pushed $(date -u +%Y-%m-%dT%H:%M:%SZ) by $(whoami)@$(hostname -s)"
if [ -n "$(git -C "$REPO" status --porcelain -- "${SOURCES[@]}" 2>/dev/null)" ]; then
    echo "Warning: ${SOURCES[*]} have uncommitted changes; the Pi will record version $VERSION" >&2
fi

# Share one SSH connection per Pi, so a password is asked for at most once
CTL_DIR="$(mktemp -d)"
trap 'rm -rf "$CTL_DIR"' EXIT
SSH_OPTS=(-T -o ControlMaster=auto -o ControlPath="$CTL_DIR/%C" -o ControlPersist=30 -o ConnectTimeout=10)

push_one() {
    local host=$1 user=$REMOTE_USER dest rsync_dest rc reboot=0
    if [[ "$host" == *@* ]]; then
        user=${host%%@*}
        host=${host#*@}
    fi
    # A bare name with no ~/.ssh/config entry is reached over mDNS
    if [[ "$host" != *.* && "$host" != *:* ]] &&
       [ "$(ssh -G "$host" 2>/dev/null | awk '$1 == "hostname" { print $2 }')" == "$host" ]; then
        host="$host.local"
    fi
    dest="$user@$host"
    # rsync needs IPv6 addresses (e.g. fe80::...%eth1) in brackets
    if [[ "$host" == *:* ]]; then rsync_dest="$user@[$host]"; else rsync_dest="$dest"; fi

    echo "==> $dest"
    ssh "${SSH_OPTS[@]}" "$dest" "mkdir -p $REMOTE_DIR/py/tdoa"
    (cd "$REPO" && rsync -rtv -e "ssh ${SSH_OPTS[*]}" "${FILES[@]}" "$rsync_dest:$REMOTE_DIR/")
    # live streaming: tdoa.common and tdoa.drifter (standard library + numpy only, so they run on the
    # Pi as is). The rest of the package is left out, and removed if an older push left it there.
    rsync -rtv --delete --delete-excluded -e "ssh ${SSH_OPTS[*]}" --exclude __pycache__ \
        --include /__init__.py --include '/common/***' --include '/drifter/***' --exclude '*' \
        "$REPO/python/src/tdoa/" "$rsync_dest:$REMOTE_DIR/py/tdoa/"

    if [ "$PROVISION" -eq 1 ]; then
        echo "Provisioning (drivers, packages, gpsd, chrony)..."
        set +e
        ssh "${SSH_OPTS[@]}" "$dest" "sudo -n bash $REMOTE_DIR/provision.sh $([ "$WFB" -eq 1 ] && echo --wfb)"
        rc=$?
        set -e
        case $rc in
            0) ;;
            10) reboot=1 ;;
            *) echo "provision.sh failed (exit $rc)" >&2; return 1 ;;
        esac
    fi

    if [ -f "$WFB_KEY" ]; then
        ssh "${SSH_OPTS[@]}" "$dest" 'if [ -x /usr/local/bin/wfb_tx ]; then sudo install -D -m 600 /dev/stdin /etc/drifter-wfb/drone.key; else cat > /dev/null; fi' < "$WFB_KEY"
    fi

    # let the base station's web app change settings and restart (over Wi-Fi)
    if [ -f "$BASE_PUB" ]; then
        ssh "${SSH_OPTS[@]}" "$dest" 'k=$(cat); install -d -m 700 ~/.ssh; touch ~/.ssh/authorized_keys
grep -qxF "$k" ~/.ssh/authorized_keys || { echo "$k" >> ~/.ssh/authorized_keys; echo "authorized the base station ssh key"; }' < "$BASE_PUB"
    fi

    ssh "${SSH_OPTS[@]}" "$dest" bash -s <<EOF
set -e
sudo -n true 2>/dev/null || { echo "sudo on \$(hostname) needs a password; push.sh expects passwordless sudo for $user" >&2; exit 1; }
cd $REMOTE_DIR
chmod +x deploy.sh recorder.py provision.sh install-wfb.sh wfb-setup.sh wfb-tx.sh wfb-power.sh wfb-radio.sh net-backup.sh
echo '$VERSION_LINE' > VERSION
sudo install -m 644 deploy.service /etc/systemd/system/deploy.service
# streaming is started by hand for now (sudo systemctl start stream); its destination is in stream.env
sudo install -m 644 stream.service /etc/systemd/system/stream.service
[ -f stream.env ] || echo "STREAM_DEST=127.0.0.1:5600" > stream.env
sudo install -m 644 wfb-tx.service /etc/systemd/system/wfb-tx.service
sudo install -m 644 net-backup.service /etc/systemd/system/net-backup.service
sudo install -m 644 led.service /etc/systemd/system/led.service
sudo systemctl daemon-reload
sudo systemctl enable --quiet deploy.service net-backup.service
# the status light needs SPI (harmless without an LED connected)
if grep -qx 'dtparam=spi=on' /boot/firmware/config.txt; then
    sudo systemctl enable --quiet led.service
else
    echo "SPI is off, so the status light is not enabled; use ./push.sh --provision"
fi
# back up the network profiles (Wi-Fi passwords), restored at boot if a power cut wipes them
sudo ./net-backup.sh
# units with the radio stream from boot: wfb_tx, and stream_tx feeding it
if [ -x /usr/local/bin/wfb_tx ] && sudo test -f /etc/drifter-wfb/drone.key; then
    sudo systemctl enable --quiet wfb-tx.service stream.service
    echo "wfb-ng radio installed: wfb-tx and stream enabled"
    # the stream goes to wfb_tx: a destination left from streaming over ordinary Wi-Fi would bypass the radio
    if ! grep -qx 'STREAM_DEST=127.0.0.1:5600' stream.env; then
        echo "stream.env: \$(grep ^STREAM_DEST stream.env || echo 'no STREAM_DEST') -> STREAM_DEST=127.0.0.1:5600 (wfb_tx)"
        sed -i '/^STREAM_DEST=/d' stream.env
        echo "STREAM_DEST=127.0.0.1:5600" >> stream.env
    fi
fi
# flush to the SD card now: a power cut soon after a push otherwise leaves empty files,
# and an empty deploy.service counts as masked, so recording would not start on boot
sync
echo "Installed version $VERSION on \$(hostname)"
if ! python3 -c "import alsaaudio" 2>/dev/null; then
    echo "python3-alsaaudio is not installed, so recorder.py cannot run; use ./push.sh --provision" >&2
    exit 1
fi
python3 -c "import numpy" 2>/dev/null || echo "Warning: python3-numpy is missing, so live streaming cannot run; use ./push.sh --provision" >&2
EOF

    if [ "$reboot" -eq 1 ]; then
        echo "Rebooting to load the new drivers; recording starts on boot"
        ssh "${SSH_OPTS[@]}" "$dest" "sudo systemctl reboot" || true
        echo "After it is back up, check with: ssh $dest 'sudo $REMOTE_DIR/provision.sh'"
    elif [ "$RESTART" -eq 1 ]; then
        echo "Restarting deploy.service (waiting a few seconds for the startup log)..."
        ssh "${SSH_OPTS[@]}" "$dest" bash -s <<EOF
sudo systemctl restart deploy.service
# restart the radio link, streaming and status light too where they are enabled, so they run the new code
for s in wfb-tx stream led; do
    if systemctl is-enabled --quiet \$s 2>/dev/null; then sudo systemctl restart \$s; fi
done
sleep 8
systemctl --no-pager --lines=0 status deploy.service || true
for s in wfb-tx stream led; do
    if systemctl is-enabled --quiet \$s 2>/dev/null; then echo "\$s: \$(systemctl is-active \$s)"; fi
done
echo
# the startup log moves into the data folder once recording starts
LOG=$REMOTE_DIR/log.txt
[ -f "\$LOG" ] || LOG="\$(ls -td /external/drifter/dep_*/ 2>/dev/null | head -n 1)log.txt"
tail -n 25 "\$LOG" 2>/dev/null || echo "No startup log found"
EOF
    else
        echo "Not restarting; the new code runs from the next boot or 'sudo systemctl restart deploy'"
    fi
    ssh "${SSH_OPTS[@]}" -O exit "$dest" 2>/dev/null || true
}

FAILED=()
for h in "${HOSTS[@]}"; do
    set +e
    ( set -e; push_one "$h" )
    rc=$?
    set -e
    [ $rc -eq 0 ] || { echo "!! push to $h failed" >&2; FAILED+=("$h"); }
    echo
done

if [ ${#FAILED[@]} -gt 0 ]; then
    echo "Failed: ${FAILED[*]}" >&2
    exit 1
fi
echo "Pushed $VERSION to: ${HOSTS[*]}"

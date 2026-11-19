#!/bin/bash
# Push the recording software in src/ to one or more drifter Pis.
#
#   ./push.sh drifter2                  # drifter2.local, or a Host alias from ~/.ssh/config
#   ./push.sh drifter1 drifter2 drifter3
#   ./push.sh --no-restart drifter2     # copy files but leave a running recording alone
#   ./push.sh --provision drifter3      # first set up drivers, packages, gpsd and chrony
#   ./push.sh --provision --wfb drifter3   # ... and the wfb-ng radio link
#   ./push.sh --rfd drifter3            # set up the RFD900x 900 MHz modem (plugged in) and stream over it too
#
# For each Pi it copies deploy.sh, recorder.py, provision.sh and the services to /home/admin/drifter/
# (and the live-streaming code, python/src/tdoa/stream, to /home/admin/drifter/py/), installs and
# enables deploy.service, installs stream.service without enabling it, and writes a VERSION file
# (the git commit of this repo, recorded in every .log). It then restarts recording and shows the
# start of its log; the new run starts a new dep_NN folder. With --provision it runs provision.sh
# first and reboots the Pi if needed. On units with the wfb-ng radio installed it also copies
# the buoy key (~/.config/drifter/wfb/drone.key) and enables wfb-tx and stream. It also enables
# net-backup.service and backs up the Pi's network profiles, which are restored at boot if a power
# cut wipes them (net-backup.sh). With --rfd it names the modem /dev/rfd900 (install-rfd.sh), adds the
# 900 MHz destination to stream.env (STREAM_ARGS: 4410 Hz, 5-bit ADPCM, 160 ms packets) and enables
# rfd.service (the bridge); later pushes keep it running.

set -euo pipefail

REMOTE_USER="admin"
REMOTE_DIR="/home/admin/drifter"    # must match deploy.service and SCRIPT_DIR in deploy.sh
REPO="$(cd "$(dirname "$0")" && pwd)"
FILES=(deploy.sh recorder.py provision.sh deploy.service stream.service
       install-wfb.sh wfb-setup.sh wfb-tx.sh wfb-tx.service wfb-power.sh wfb-radio.sh
       net-backup.sh net-backup.service install-rfd.sh rfd.service)
WFB_KEY="$HOME/.config/drifter/wfb/drone.key"   # buoy key for the wfb-ng link (wfb_keygen)

usage() { sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

RESTART=1
PROVISION=0
WFB=0
RFD=0
RFD_STREAM_ARGS="--dest 127.0.0.1:5610@4410,adpcm5,160ms"   # stream_tx -> the 900 MHz bridge: 4410 Hz, 5-bit ADPCM, ~3.6 kB/s
HOSTS=()
for arg in "$@"; do
    case "$arg" in
        --no-restart) RESTART=0 ;;
        --provision) PROVISION=1 ;;
        --wfb) WFB=1 ;;
        --rfd) RFD=1 ;;
        -h|--help) usage ;;
        -*) echo "Unknown option: $arg" >&2; usage 1 ;;
        *) HOSTS+=("$arg") ;;
    esac
done
[ ${#HOSTS[@]} -gt 0 ] || usage 1

# Catch a broken setting such as CHANNELS="2 (missing quote): bash still parses it, but the
# quote swallows the following lines and leaves EXT_DIRECTORY, SCRIPT_DIR etc. empty
if bad=$(grep -nE '^[A-Z_]+="[^"]*$|^[A-Z_]+="[^"]*"[^"#[:space:]]' "$REPO/src/deploy.sh"); then
    echo "src/deploy.sh has a setting with unbalanced quotes; not pushing:" >&2
    echo "$bad" >&2
    exit 1
fi
for var in EXT_DIRECTORY SCRIPT_DIR TIME_LIMIT CHANNELS SAMPLE_RATE FILE_DURATION; do
    val=$(bash -c "eval \"\$(sed -n '/^# Configuration/,/^STARTUP_LOG/p' '$REPO/src/deploy.sh')\"; echo \"\$$var\"")
    if [ -z "$val" ]; then
        echo "src/deploy.sh: $var is empty; not pushing" >&2
        exit 1
    fi
done

# Version stamp: commit (with -dirty if there are uncommitted changes), push time and who pushed
VERSION="$(git -C "$REPO" describe --always --dirty 2>/dev/null || echo unknown)"
VERSION_LINE="$VERSION pushed $(date -u +%Y-%m-%dT%H:%M:%SZ) by $(whoami)@$(hostname -s)"
if [ -n "$(git -C "$REPO" status --porcelain -- src 2>/dev/null)" ]; then
    echo "Warning: src/ has uncommitted changes; the Pi will record version $VERSION" >&2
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
    ssh "${SSH_OPTS[@]}" "$dest" "mkdir -p $REMOTE_DIR/py"
    (cd "$REPO/src" && rsync -rtv -e "ssh ${SSH_OPTS[*]}" "${FILES[@]}" "$rsync_dest:$REMOTE_DIR/")
    # live streaming (tdoa.stream: standard library + numpy only, so it runs on the Pi as is)
    (cd "$REPO/python/src" && rsync -rtvR --delete --exclude __pycache__ -e "ssh ${SSH_OPTS[*]}" \
        tdoa/__init__.py tdoa/stream/ "$rsync_dest:$REMOTE_DIR/py/")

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

    ssh "${SSH_OPTS[@]}" "$dest" bash -s <<EOF
set -e
sudo -n true 2>/dev/null || { echo "sudo on \$(hostname) needs a password; push.sh expects passwordless sudo for $user" >&2; exit 1; }
cd $REMOTE_DIR
chmod +x deploy.sh recorder.py provision.sh install-wfb.sh wfb-setup.sh wfb-tx.sh wfb-power.sh wfb-radio.sh net-backup.sh install-rfd.sh
echo '$VERSION_LINE' > VERSION
sudo install -m 644 deploy.service /etc/systemd/system/deploy.service
# streaming is started by hand for now (sudo systemctl start stream); its destination is in stream.env
sudo install -m 644 stream.service /etc/systemd/system/stream.service
[ -f stream.env ] || echo "STREAM_DEST=127.0.0.1:5600" > stream.env
sudo install -m 644 wfb-tx.service /etc/systemd/system/wfb-tx.service
sudo install -m 644 net-backup.service /etc/systemd/system/net-backup.service
sudo install -m 644 rfd.service /etc/systemd/system/rfd.service
sudo systemctl daemon-reload
sudo systemctl enable --quiet deploy.service net-backup.service
# back up the network profiles (Wi-Fi passwords), restored at boot if a power cut wipes them
sudo ./net-backup.sh
# units with the radio stream from boot: wfb_tx, and stream_tx feeding it
if [ -x /usr/local/bin/wfb_tx ] && sudo test -f /etc/drifter-wfb/drone.key; then
    sudo systemctl enable --quiet wfb-tx.service stream.service
    echo "wfb-ng radio installed: wfb-tx and stream enabled"
fi
# the 900 MHz modem: name it, stream to its bridge too, and run the bridge from boot
if [ "$RFD" -eq 1 ]; then
    sudo ./install-rfd.sh
    grep -q '^STREAM_ARGS=.*5610' stream.env || echo 'STREAM_ARGS=$RFD_STREAM_ARGS' >> stream.env
fi
# earlier 900 MHz streams (uncompressed before 2026-11-17, too big for air rate 64; then 4-bit ADPCM): move them on
if grep -qxE 'STREAM_ARGS=--dest 127.0.0.1:5610@4410(,adpcm,80ms)?' stream.env 2>/dev/null; then
    sed -i -E 's/^STREAM_ARGS=--dest 127.0.0.1:5610@4410(,adpcm,80ms)?\$/STREAM_ARGS=$RFD_STREAM_ARGS/' stream.env
    echo "stream.env: 900 MHz stream now \$(grep ^STREAM_ARGS stream.env)"
fi
if [ "$RFD" -eq 1 ]; then
    sudo systemctl enable --quiet rfd.service stream.service
    echo "RFD900x set up: rfd and stream enabled (stream.env: \$(grep ^STREAM_ARGS stream.env))"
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
# restart the radio links and streaming too where they are enabled, so they run the new code
for s in wfb-tx rfd stream; do
    if systemctl is-enabled --quiet \$s 2>/dev/null; then sudo systemctl restart \$s; fi
done
sleep 8
systemctl --no-pager --lines=0 status deploy.service || true
for s in wfb-tx rfd stream; do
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

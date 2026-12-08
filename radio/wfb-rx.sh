#!/bin/bash
# Boat side of the wfb-ng link: receive buoys and forward them to tdoa-stream-rx (UDP 127.0.0.1:5600).
#
#   radio/wfb-rx.sh [radio_port ...]          # default: 1 2 3 4 (one per buoy: the unit number)
#   cd python && uv run tdoa-stream-rx      # in another terminal (its jitter buffer waits for repairs)
#
# Needs radio/install-wfb.sh --boat (driver, monitor mode on plug-in, wfb_rx allowed to capture)
# and the ground key in ~/.config/drifter/wfb/gs.key (or $WFB_GS_KEY). One wfb_rx per port, so
# each buoy keeps its own error-correction stream; their statistics go to ~/.cache/drifter/wfb/.

set -euo pipefail
[ -f /etc/default/drifter-wfb ] && . /etc/default/drifter-wfb
# how long wfb_rx waits to repair a block: long enough for the buoys' big FEC blocks (wfb-radio.sh profiles)
BLOCK_TIMEOUT=${WFB_RX_BLOCK_TIMEOUT_MS:-6000}
KEY="${WFB_GS_KEY:-$HOME/.config/drifter/wfb/gs.key}"
LOGS="${WFB_LOG_DIR:-$HOME/.cache/drifter/wfb}"
PORTS=("$@")
[ ${#PORTS[@]} -gt 0 ] || PORTS=(1 2 3 4)
[ -r "$KEY" ] || { echo "no ground key at $KEY" >&2; exit 1; }

wlan=""
for dev in /sys/class/net/*; do
    if [ "$(basename "$(readlink -f "$dev/device/driver" 2>/dev/null)" 2>/dev/null)" = "rtl88xxau_wfb" ]; then
        wlan=$(basename "$dev")
        break
    fi
done
[ -n "$wlan" ] || { echo "no adapter on the rtl88xxau_wfb driver; is it plugged in?" >&2; exit 1; }
IW=$(command -v iw || echo /usr/sbin/iw)  # Debian keeps iw in /usr/sbin, off a normal user's PATH
"$IW" dev "$wlan" info | grep -q "type monitor" ||
    { echo "$wlan is not in monitor mode; run: sudo /usr/local/sbin/wfb-setup.sh" >&2; exit 1; }

mkdir -p "$LOGS"
pids=()
trap 'kill "${pids[@]}" 2>/dev/null; wait' EXIT INT TERM
for p in "${PORTS[@]}"; do
    wfb_rx -K "$KEY" -p "$p" -c 127.0.0.1 -u 5600 -T "$BLOCK_TIMEOUT" "$wlan" > "$LOGS/rx-port$p.log" 2>&1 &
    pids+=($!)
done
echo "wfb_rx on $wlan for radio ports ${PORTS[*]} -> 127.0.0.1:5600 (logs in $LOGS); Ctrl-C to stop"
wait

#!/bin/bash
# Buoy side of the wfb-ng link (run by wfb-tx.service): set the adapter up, then run wfb_tx.
# wfb_tx takes stream_tx's packets on UDP 5600 (stream.service's default destination) and
# broadcasts them with forward error correction on radio port WFB_RADIO_PORT.
# Settings: /etc/default/drifter-wfb (written by install-wfb.sh).

set -euo pipefail
[ -f /etc/default/drifter-wfb ] && . /etc/default/drifter-wfb
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -z "${WFB_RADIO_PORT:-}" ]; then
    # one radio port per buoy, so the boat can tell them apart: the unit number (drifter3 -> 3)
    u=$(hostname -s)
    u=${u#drifter}
    u=${u#[-_]}
    if [[ "$u" =~ ^[0-9]+$ ]] && [ "$u" -le 255 ]; then WFB_RADIO_PORT=$u; else WFB_RADIO_PORT=0; fi
fi
wlan=$("$HERE/wfb-setup.sh" | head -n 1)
echo "wfb-tx: $wlan radio port $WFB_RADIO_PORT, MCS ${WFB_MCS:-1}, FEC ${WFB_FEC_K:-8}/${WFB_FEC_N:-12}"
# -T: close a part-filled FEC block after 100 ms, so status packets aren't held up when audio stops
exec /usr/local/bin/wfb_tx -K "${WFB_KEY:-/etc/drifter-wfb/drone.key}" -p "$WFB_RADIO_PORT" -u "${WFB_UDP_PORT:-5600}" \
    -k "${WFB_FEC_K:-8}" -n "${WFB_FEC_N:-12}" -T "${WFB_FEC_TIMEOUT_MS:-100}" -M "${WFB_MCS:-1}" -B 20 "$wlan"

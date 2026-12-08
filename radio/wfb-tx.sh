#!/bin/bash
# Buoy side of the wfb-ng link (run by wfb-tx.service): set the adapter up, then run wfb_tx.
# wfb_tx takes stream_tx's packets on UDP 5600 (stream.service's default destination) and
# broadcasts them with forward error correction on radio port WFB_RADIO_PORT.
# Settings: /etc/default/drifter-wfb (written by install-wfb.sh, changed with wfb-radio.sh).
#
# Defaults ("robust" profile) favour riding through dropouts over latency: FEC blocks of 100 data
# packets sent as 200 (~4 s of audio at stream_tx's 40 ms packets), MCS 0 with STBC and LDPC, and the
# 100 recovery packets 20 ms apart (~2 s). wfb_tx sends a block's recovery packets right after its
# data, so they are spread over half the block: then no ~2 s dropout can take more than half of any
# block. The cost is latency: wfb_tx doesn't read new audio while it paces out recovery packets, so
# audio waits up to ~2 s once per block (measured: median 0.14 s, max ~2.1 s), plus up to ~2 s more
# while wfb_rx repairs a dropout.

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
K=${WFB_FEC_K:-100} N=${WFB_FEC_N:-200} MCS=${WFB_MCS:-0} STBC=${WFB_STBC:-1} LDPC=${WFB_LDPC:-1}
FEC_DELAY=${WFB_FEC_DELAY_US:-20000}
wlan=$("$HERE/wfb-setup.sh" | head -n 1)
echo "wfb-tx: $wlan radio port $WFB_RADIO_PORT, FEC $K/$N (delay ${FEC_DELAY} us), MCS $MCS, STBC $STBC, LDPC $LDPC"
# -C: local control port for wfb_tx_cmd (wfb-radio.sh changes FEC and MCS/STBC/LDPC live)
# -T: close a part-filled FEC block after 100 ms, so status packets aren't held up when audio stops
# -R: room for incoming packets while the sender pauses between spread-out recovery packets
exec /usr/local/bin/wfb_tx -K "${WFB_KEY:-/etc/drifter-wfb/drone.key}" -p "$WFB_RADIO_PORT" -u "${WFB_UDP_PORT:-5600}" \
    -C "${WFB_CONTROL_PORT:-8000}" -k "$K" -n "$N" -F "$FEC_DELAY" -T "${WFB_FEC_TIMEOUT_MS:-100}" -R 1048576 \
    -M "$MCS" -S "$STBC" -L "$LDPC" -B 20 "$wlan"

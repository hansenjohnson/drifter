#!/bin/bash
# Show or change the wfb-ng radio's transmit power, now and from the next boot.
#
#   src/wfb-power.sh                              # show this machine's setting
#   sudo src/wfb-power.sh 30                      # set the laptop's adapter to index 30
#   src/wfb-power.sh 30 --hosts drifter2,drifter3 # set the buoys' (over ssh, from the laptop)
#   src/wfb-power.sh --hosts drifter3             # show the buoys'
#
# POWER is the driver's raw power index 1-63 (63 = max; roughly 0.5 dB per step, not calibrated
# in dBm: measure RSSI at the other end), or "default" for the driver's own calibrated per-channel
# power. Saved as WFB_TXPOWER_INDEX in /etc/default/drifter-wfb and applied at once with
# wfb-setup.sh; a running wfb_tx/wfb_rx keeps going. Stay within FCC limits in the field.

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
CONF=/etc/default/drifter-wfb
POWER=""
HOSTS=""
while [ $# -gt 0 ]; do
    case "$1" in
        --hosts) HOSTS="$2"; shift 2 ;;
        -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) POWER="$1"; shift ;;
    esac
done
if [ -n "$POWER" ] && [ "$POWER" != "default" ] &&
   ! { [[ "$POWER" =~ ^[0-9]+$ ]] && [ "$POWER" -ge 1 ] && [ "$POWER" -le 63 ]; }; then
    echo "POWER must be 1-63 or 'default'" >&2
    exit 1
fi

if [ -n "$HOSTS" ]; then
    rc=0
    IFS=, read -ra hosts <<< "$HOSTS"
    for h in "${hosts[@]}"; do
        target="$h"
        # bare names without a ~/.ssh/config entry are reached over mDNS, as in push.sh
        if [[ "$h" != *@* && "$h" != *.* ]] && [ "$(ssh -G "$h" 2>/dev/null | awk '$1 == "hostname" { print $2 }')" == "$h" ]; then
            target="$h.local"
        fi
        [[ "$target" == *@* ]] || target="admin@$target"
        if out=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$target" "sudo -n /home/admin/drifter/wfb-power.sh $POWER" 2>&1); then
            echo "$h: $out"
        else
            echo "$h: failed: $out"
            rc=1
        fi
    done
    exit $rc
fi

show() {
    local set
    set=$(sed -n 's/^WFB_TXPOWER_INDEX=\([^ #]*\).*/\1/p' "$CONF" 2>/dev/null)
    echo -n "setting ${set:-20 (built-in default)}"
    for dev in /sys/class/net/*; do
        if [ "$(basename "$(readlink -f "$dev/device/driver" 2>/dev/null)" 2>/dev/null)" = "rtl88xxau_wfb" ]; then
            # the driver reports a forced index as negative "dBm"
            echo -n "; $(basename "$dev") now: $(iw dev "$(basename "$dev")" info | awk '/txpower/ { print $2 }' | sed 's/^-\([0-9]*\)\.00$/index \1/; s/^[0-9].*/driver default/')"
        fi
    done
    echo
}

if [ -z "$POWER" ]; then
    show
    exit 0
fi
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $POWER" >&2; exit 1; }
if grep -q '^WFB_TXPOWER_INDEX=' "$CONF" 2>/dev/null; then
    sed -i "s/^WFB_TXPOWER_INDEX=[^ #]*/WFB_TXPOWER_INDEX=$POWER/" "$CONF"
else
    echo "WFB_TXPOWER_INDEX=$POWER" >> "$CONF"
fi
"$HERE/wfb-setup.sh" > /dev/null 2>&1 || { echo "saved, but the adapter could not be set now (is it plugged in?)" >&2; exit 1; }
show

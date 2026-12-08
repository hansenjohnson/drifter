#!/bin/bash
# Put the wfb-ng radio (RTL8812AU on the patched 88XXau_wfb driver) into monitor mode.
#
#   sudo ./wfb-setup.sh [--iface IF] [--wait SECONDS] [channel] [txpower_index]
#
# Channel and power default to WFB_CHANNEL / WFB_TXPOWER_INDEX in /etc/default/drifter-wfb,
# else 165 and 20. Only interfaces bound to the rtl88xxau_wfb driver are touched, so the Pi's
# built-in Wi-Fi (and the laptop's) keep working. Channel 165 (5825 MHz) is UNII-3: no radar
# detection needed, allowed outdoors in the US. The power index is the driver's raw 1-63 gain
# scale (63 = max, roughly 0.5 dB per step, not calibrated in dBm), or "default" for the driver's
# own calibrated per-channel power; keep it low on the bench and within FCC limits in the field.
# --wait: give a just-plugged adapter up to SECONDS to appear (and be renamed by udev).
# Prints the name of each interface it set up.

set -euo pipefail
[ -f /etc/default/drifter-wfb ] && . /etc/default/drifter-wfb
ONLY=""
WAIT=0
while [ $# -gt 0 ]; do
    case "$1" in
        --iface) ONLY="$2"; shift 2 ;;
        --wait) WAIT="$2"; shift 2 ;;
        *) break ;;
    esac
done
CHANNEL="${1:-${WFB_CHANNEL:-165}}"
TXPOWER_INDEX="${2:-${WFB_TXPOWER_INDEX:-20}}"
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $*" >&2; exit 1; }
if [ "$TXPOWER_INDEX" = "default" ]; then
    TXPOWER_MBM=2000  # any positive value clears the driver's index override (the number itself is ignored)
elif [[ "$TXPOWER_INDEX" =~ ^[0-9]+$ ]] && [ "$TXPOWER_INDEX" -ge 1 ] && [ "$TXPOWER_INDEX" -le 63 ]; then
    TXPOWER_MBM="-$((TXPOWER_INDEX * 100))"  # negative = force this power index
else
    echo "txpower_index must be 1-63 or 'default'" >&2
    exit 1
fi
IW=$(command -v iw || echo /usr/sbin/iw)

adapters() {
    for dev in /sys/class/net/*; do
        drv=$(basename "$(readlink -f "$dev/device/driver" 2>/dev/null)" 2>/dev/null || true)
        if [ "$drv" = "rtl88xxau_wfb" ] && { [ -z "$ONLY" ] || [ "$(basename "$dev")" = "$ONLY" ]; }; then
            basename "$dev"
        fi
    done
}

deadline=$((SECONDS + WAIT))
while true; do
    udevadm settle -t 10 2>/dev/null || true  # let udev finish naming a new interface
    wlans=$(adapters)
    if [ -n "$wlans" ] || [ "$SECONDS" -ge "$deadline" ]; then
        break
    fi
    sleep 1
done

found=0
for wlan in $wlans; do
    found=1
    if command -v nmcli >/dev/null && nmcli -t -f GENERAL.STATE device show "$wlan" 2>/dev/null | grep -qv unmanaged; then
        nmcli device set "$wlan" managed no
        sleep 1
    fi
    if ! "$IW" dev "$wlan" info | grep -q "type monitor"; then
        ip link set "$wlan" down
        "$IW" dev "$wlan" set monitor otherbss
    fi
    ip link set "$wlan" up
    "$IW" dev "$wlan" set channel "$CHANNEL" HT20
    "$IW" dev "$wlan" set txpower fixed "$TXPOWER_MBM"
    "$IW" dev "$wlan" info | grep -E "type|channel|txpower" | sed "s/^/$wlan: /" >&2
    echo "$wlan"
done
[ "$found" -eq 1 ] || { echo "no interface uses the rtl88xxau_wfb driver (is the adapter plugged in and the driver loaded?)" >&2; exit 1; }

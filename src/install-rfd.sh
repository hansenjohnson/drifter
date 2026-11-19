#!/bin/bash
# Set up an RFD900 900 MHz modem (on a USB serial adapter: FTDI or CH9102) for the drifter link: on a buoy (run by
# push.sh --rfd) or on the boat laptop.
#
#   sudo ./install-rfd.sh                        # buoy: the one USB serial adapter plugged in
#   sudo ./install-rfd.sh --boat                 # boat laptop
#   sudo ./install-rfd.sh --device /dev/ttyUSB1  # pick one when several adapters are plugged in
#
# - a udev rule naming this adapter's modem /dev/rfd900 (matched by its serial number, so other
#   USB serial devices are left alone), group dialout, FTDI latency timer 1 ms if it is an FTDI
#   (default 16 ms adds receive latency), and keeps ModemManager and gpsd's USB hotplug off it (both probe serial devices
#   and would write to the modem)
# - adds the user (sudo's caller, else admin) to dialout
# - buoy only: gpsd's USB hotplug off altogether (USBAUTO="false"; the GPS is on the Pi's serial port)
# One modem per machine: running it again with another cable moves /dev/rfd900 to that one.

set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $*" >&2; exit 1; }
BOAT=0
DEV=""
while [ $# -gt 0 ]; do
    case "$1" in
        --boat) BOAT=1; shift ;;
        --device) DEV="$2"; shift 2 ;;
        -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option $1 (see --help)" >&2; exit 1 ;;
    esac
done
RULES=/etc/udev/rules.d/99-drifter-rfd.rules

prop() { udevadm info --query=property --name="$1" | sed -n "s/^$2=//p"; }

if [ -z "$DEV" ]; then
    found=()
    for t in /dev/ttyUSB* /dev/ttyACM*; do
        [ -e "$t" ] || continue
        case "$(prop "$t" ID_VENDOR_ID)" in 0403|1a86) found+=("$t") ;; esac
    done
    if [ ${#found[@]} -eq 0 ]; then
        echo "No USB serial adapter found (FTDI 0403 or CH9102 1a86): plug in the modem's (and check dmesg)" >&2
        exit 1
    elif [ ${#found[@]} -gt 1 ]; then
        echo "Several USB serial adapters: ${found[*]}; pick the modem with --device" >&2
        for t in "${found[@]}"; do echo "  $t: $(prop "$t" ID_SERIAL)" >&2; done
        exit 1
    fi
    DEV=${found[0]}
fi
SERIAL=$(prop "$DEV" ID_SERIAL_SHORT)
[ -n "$SERIAL" ] || { echo "$DEV has no USB serial number to match on" >&2; exit 1; }
VENDOR=$(prop "$DEV" ID_VENDOR_ID)

echo "== udev rule ($RULES): $DEV, USB $VENDOR serial $SERIAL -> /dev/rfd900"
cat > "$RULES" <<EOF
# RFD900 modem on its USB serial adapter (drifter repo: src/install-rfd.sh). /dev/rfd900; ModemManager and
# gpsd's hotplug (SYSTEMD_WANTS=gpsdctl@...) leave it alone.
SUBSYSTEM=="tty", ATTRS{idVendor}=="$VENDOR", ATTRS{serial}=="$SERIAL", SYMLINK+="rfd900", GROUP="dialout", MODE="0660", ENV{ID_MM_DEVICE_IGNORE}="1", ENV{SYSTEMD_WANTS}=""
EOF
# FTDI adapters buffer for 16 ms by default; CH9102 (cdc_acm) has no such setting
if [ "$VENDOR" = "0403" ]; then
    echo 'SUBSYSTEM=="usb-serial", DRIVER=="ftdi_sio", ATTRS{serial}=="'"$SERIAL"'", ATTR{latency_timer}="1"' >> "$RULES"
fi
udevadm control --reload
udevadm trigger --action=add --subsystem-match=tty --subsystem-match=usb-serial
udevadm settle
if [ -e /dev/rfd900 ]; then echo "  /dev/rfd900 -> $(readlink -f /dev/rfd900)"; else echo "  /dev/rfd900 did not appear" >&2; exit 1; fi

U=${SUDO_USER:-admin}
if id "$U" >/dev/null 2>&1 && ! id -nG "$U" | grep -qw dialout; then
    usermod -aG dialout "$U"
    echo "== $U added to dialout (log in again for it to apply)"
fi

if [ "$BOAT" -eq 0 ] && [ -f /etc/default/gpsd ] && grep -q '^USBAUTO="true"' /etc/default/gpsd; then
    sed -i 's/^USBAUTO="true"/USBAUTO="false"/' /etc/default/gpsd
    systemctl restart gpsd.socket gpsd.service 2>/dev/null || true
    echo "== gpsd USB hotplug off (/etc/default/gpsd; the GPS is on the serial port)"
fi
if [ "$BOAT" -eq 1 ]; then
    echo "Done. Check the modem: cd python && uv run tdoa-rfd show"
else
    echo "Done. Check the modem (stop the bridge first: sudo systemctl stop rfd):"
    echo "  PYTHONPATH=/home/admin/drifter/py python3 -m tdoa.stream.rfd show"
fi

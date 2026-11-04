#!/bin/bash
# Install the wfb-ng radio link: on a buoy (run by provision.sh --wfb) or on the boat laptop.
#
#   sudo ./install-wfb.sh            # buoy (transmits; wfb-tx.service, installed by push.sh)
#   sudo ./install-wfb.sh --boat     # boat laptop (receives; src/wfb-rx.sh)
#
# For the Alfa AWUS036ACH (RTL8812AU), both ends:
# - packages: dkms, iw, git, kernel headers, libpcap/libsodium headers
# - the patched RTL8812AU driver wfb-ng needs (svpcom/rtl8812au, pinned) via DKMS, so kernel
#   updates rebuild it; its USB 3 mode switch is turned off (the adapter drops off the bus
#   when it tries it, and USB 2 is plenty), and the in-tree rtw88_8812au driver is blocked
# - wfb-ng (svpcom/wfb-ng, pinned): wfb_tx, wfb_rx, wfb_keygen in /usr/local/bin
# - wfb-setup.sh in /usr/local/sbin; radio settings in /etc/default/drifter-wfb (kept if present)
# --boat also: monitor mode whenever the adapter is plugged in (udev rule + drifter-wfb-monitor.service),
#   and lets wfb_rx capture without root (setcap).
# Safe to run again: steps already done at the pinned versions are skipped.

set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 $*" >&2; exit 1; }
BOAT=0
[ "${1:-}" = "--boat" ] && BOAT=1
HERE="$(cd "$(dirname "$0")" && pwd)"
export LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive

DRV_REPO=https://github.com/svpcom/rtl8812au.git
DRV_COMMIT=6e75916416de1dce5ecd37f824896bebf96aaf8f   # branch v5.2.20, 2026-08-20
DRV_VER=5.2.20.2                                       # PACKAGE_VERSION in its dkms.conf
WFB_REPO=https://github.com/svpcom/wfb-ng.git
WFB_COMMIT=89f50a361b5bc78f6740e832cdf1680a6ea9a819   # master, 2026-10-19
WFB_SRC=/usr/local/src/wfb-ng
KVER="$(uname -r)"

# fetch REPO COMMIT DIR: DIR holds exactly that commit afterwards
fetch() {
    if [ "$(git -C "$3" rev-parse HEAD 2>/dev/null)" != "$2" ]; then
        rm -rf "$3"
        git init -q "$3"
        git -C "$3" fetch -q --depth 1 "$1" "$2"
        git -C "$3" -c advice.detachedHead=false checkout -q FETCH_HEAD
    fi
}

echo "== Packages"
apt-get install -y -q dkms iw git make g++ "linux-headers-$KVER" libpcap-dev libsodium-dev >/dev/null
echo "  ok"

echo "== RTL8812AU driver (DKMS, $DRV_VER at ${DRV_COMMIT:0:7})"
if dkms status -m rtl8812au -v "$DRV_VER" -k "$KVER" 2>/dev/null | grep -q installed; then
    echo "  already installed for $KVER"
else
    dkms remove -m rtl8812au -v "$DRV_VER" --all >/dev/null 2>&1 || true
    fetch "$DRV_REPO" "$DRV_COMMIT" "/usr/src/rtl8812au-$DRV_VER"
    if [ "$(uname -m)" = "aarch64" ]; then  # 64-bit Raspberry Pi (driver README: "RPI 3 B+")
        sed -i 's/^CONFIG_PLATFORM_I386_PC = y/CONFIG_PLATFORM_I386_PC = n/; s/^CONFIG_PLATFORM_ARM64_RPI = n/CONFIG_PLATFORM_ARM64_RPI = y/' \
            "/usr/src/rtl8812au-$DRV_VER/Makefile"
    fi
    rm -f "/lib/modules/$KVER/updates/88XXau_wfb.ko"  # a hand-installed copy would shadow the DKMS one
    dkms add -m rtl8812au -v "$DRV_VER" >/dev/null
    echo "  building (about 1 min on a laptop, 10 min on a Pi 3B+)..."
    dkms build -m rtl8812au -v "$DRV_VER" >/dev/null
    dkms install -m rtl8812au -v "$DRV_VER" >/dev/null
    echo "  installed"
fi
cat > /etc/modprobe.d/88XXau_wfb.conf <<'EOF'
# drifter (src/install-wfb.sh): stay on USB 2; the adapter drops off the bus when the driver switches it to USB 3
options 88XXau_wfb rtw_switch_usb_mode=0
EOF
cat > /etc/modprobe.d/blacklist-rtw88_8812au.conf <<'EOF'
# drifter (src/install-wfb.sh): wfb-ng needs the patched 88XXau_wfb driver for the RTL8812AU
blacklist rtw88_8812au
EOF
modprobe -r rtw88_8812au 2>/dev/null || true
lsmod | grep -q '^88XXau_wfb' || modprobe 88XXau_wfb

echo "== wfb-ng (${WFB_COMMIT:0:7})"
if [ "$(git -C "$WFB_SRC" rev-parse HEAD 2>/dev/null)" = "$WFB_COMMIT" ] && [ -x /usr/local/bin/wfb_tx ]; then
    echo "  already installed"
else
    fetch "$WFB_REPO" "$WFB_COMMIT" "$WFB_SRC"
    make -s -C "$WFB_SRC" -j"$(nproc)" VERSION=0.0.0 COMMIT="$WFB_COMMIT" wfb_tx wfb_rx wfb_keygen
    install -m 755 "$WFB_SRC/wfb_tx" "$WFB_SRC/wfb_rx" "$WFB_SRC/wfb_keygen" /usr/local/bin/
    echo "  installed wfb_tx, wfb_rx, wfb_keygen"
fi

echo "== Settings"
install -m 755 "$HERE/wfb-setup.sh" /usr/local/sbin/wfb-setup.sh
if [ -d /etc/NetworkManager/conf.d ]; then
    # otherwise NetworkManager takes the adapter as a Wi-Fi client the moment it appears
    cat > /etc/NetworkManager/conf.d/90-drifter-wfb.conf <<'EOF'
# drifter (src/install-wfb.sh): the wfb-ng adapter is a raw radio, not a network connection
[keyfile]
unmanaged-devices=driver:rtl88xxau_wfb
EOF
    systemctl reload NetworkManager 2>/dev/null || true
fi
if [ ! -f /etc/default/drifter-wfb ]; then
    cat > /etc/default/drifter-wfb <<'EOF'
# wfb-ng radio settings (drifter repo: src/install-wfb.sh). Both ends must use the same channel.
WFB_CHANNEL=165          # 5825 MHz (UNII-3): no radar detection needed, allowed outdoors in the US
WFB_TXPOWER_INDEX=20     # driver power index 1-63 (63 = max): low on the bench, within FCC limits in the field
# Buoys only (wfb-tx.service):
#WFB_RADIO_PORT=3        # default: the unit number from the hostname (drifter3 -> 3)
WFB_MCS=1
WFB_FEC_K=8              # 8 data packets ...
WFB_FEC_N=12             # ... sent as 12 (4 recovery packets per block)
WFB_KEY=/etc/drifter-wfb/drone.key
EOF
    echo "  wrote /etc/default/drifter-wfb"
else
    echo "  kept /etc/default/drifter-wfb"
fi

if [ "$BOAT" -eq 1 ]; then
    echo "== Boat: monitor mode on plug-in, wfb_rx without root"
    cat > /etc/systemd/system/drifter-wfb-monitor.service <<'EOF'
[Unit]
Description=Put the wfb-ng adapter into monitor mode (drifter src/install-wfb.sh)
After=NetworkManager.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/wfb-setup.sh --wait 20
EOF
    cat > /etc/udev/rules.d/90-drifter-wfb.rules <<'EOF'
# drifter (src/install-wfb.sh): monitor mode whenever the RTL8812AU adapter is plugged in.
# Matched on the USB device: its network interface appears while the driver is still probing, so
# udev does not know that interface's driver yet; the service waits for it instead.
ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0bda", ATTR{idProduct}=="8812", TAG+="systemd", ENV{SYSTEMD_WANTS}+="drifter-wfb-monitor.service"
EOF
    systemctl daemon-reload
    udevadm control --reload
    setcap cap_net_raw,cap_net_admin=eip /usr/local/bin/wfb_rx
    if ls /sys/bus/usb/drivers/rtl88xxau_wfb/*:* >/dev/null 2>&1; then
        systemctl start drifter-wfb-monitor.service && echo "  adapter set to monitor mode"
    fi
    echo "  ok"
fi
echo "Done."

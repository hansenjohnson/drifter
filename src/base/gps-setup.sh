#!/bin/bash
# GPS position and time for the base station (Raspberry Pi 5 + Adafruit Ultimate GPS HAT), as root.
# Run by install-base.sh on every push; only settings that differ are changed.
#
#   sudo ~/drifter/gps-setup.sh
#
# - gpsd, gpsd-clients, pps-tools and chrony (chrony replaces systemd-timesyncd)
# - boot config: the HAT's serial port on GPIO 14/15 (dtparam=uart0=on: /dev/ttyAMA0 on a Pi 5, whose
#   /dev/serial0 is the debug connector) and its PPS on GPIO 4 (/dev/pps0), as on the drifters
# - gpsd reads /dev/ttyAMA0 and /dev/pps0; chrony takes the second from the NMEA sentences and locks
#   to the PPS edge, keeping the internet servers as a fallback (until the GPS has a fix, or with no HAT)
# Exit status: 0 = done, 10 = done but the boot config changed: reboot (or power off to fit the HAT).
# Like provision.sh for the drifters, minus the audio and with the Pi 5's serial port.

set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0" >&2; exit 1; }
export LC_ALL=C.UTF-8  # not the ssh client's locale, which the Pi may lack (apt and perl complain)

CONFIG=/boot/firmware/config.txt
GPS_TTY=/dev/ttyAMA0
PACKAGES=(gpsd gpsd-clients pps-tools chrony)
REBOOT=0
changed() { echo "  changed: $*"; }

write_file() {  # PATH < content: replace PATH if the content differs; returns 1 if unchanged
    local path=$1 tmp
    tmp=$(mktemp)
    cat > "$tmp"
    if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
        rm -f "$tmp"
        return 1
    fi
    if [ -f "$path" ] && [ ! -f "$path.orig" ]; then cp -p "$path" "$path.orig"; fi
    install -D -m 644 "$tmp" "$path"
    rm -f "$tmp"
    changed "$path"
}

echo "== GPS packages"
missing=()
for p in "${PACKAGES[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p")
done
if [ ${#missing[@]} -gt 0 ]; then
    echo "  installing: ${missing[*]}"
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}" > /dev/null
else
    echo "  all installed"
fi

echo "== Boot config ($CONFIG)"
need=()
for line in "dtparam=uart0=on" "dtoverlay=pps-gpio,gpiopin=4"; do
    grep -qxF "$line" "$CONFIG" || need+=("$line")
done
if [ ${#need[@]} -gt 0 ]; then
    [ -f "$CONFIG.orig" ] || cp -p "$CONFIG" "$CONFIG.orig"
    # appended under a fresh [all], so no earlier [pi5]/[cm4]... section swallows them
    { echo ""; echo "[all]"; echo "# Adafruit Ultimate GPS HAT (added by gps-setup.sh): serial on GPIO 14/15, PPS on GPIO 4"
      printf '%s\n' "${need[@]}"; } >> "$CONFIG"
    changed "$CONFIG (${need[*]})"
    REBOOT=1
else
    echo "  up to date"
fi
if grep -qE "console=(ttyAMA0)\b" /boot/firmware/cmdline.txt; then
    sed -i -E 's/console=ttyAMA0,[0-9]+ ?//' /boot/firmware/cmdline.txt
    changed "serial console removed from the GPS port"
    REBOOT=1
fi

echo "== gpsd (/etc/default/gpsd)"
if write_file /etc/default/gpsd <<EOF
# Written by gps-setup.sh: the GPS HAT's serial port and PPS
DEVICES="$GPS_TTY /dev/pps0"
START_DAEMON="true"
# -n: read the GPS even with no client, so chrony always has the time
GPSD_OPTIONS="-n"
# no hot-plugged USB GPS (and keep gpsd off other USB serial devices)
USBAUTO="false"
EOF
then GPSD_CHANGED=1; else GPSD_CHANGED=0; echo "  up to date"; fi
systemctl enable --quiet gpsd.socket gpsd.service

echo "== chrony (/etc/chrony/conf.d/drifter-gps.conf)"
if write_file /etc/chrony/conf.d/drifter-gps.conf <<'EOF'
# Written by gps-setup.sh. The NMEA time (via gpsd's shared memory) only says which second it is;
# the PPS edge marks the second precisely. Offset as on the drifters (provision.sh): it only has to
# be right to well within half a second. The internet servers in chrony.conf remain the fallback.
refclock SHM 0 refid NMEA offset 0.29 delay 0.2 noselect
refclock PPS /dev/pps0 refid PPS lock NMEA prefer
EOF
then CHRONY_CHANGED=1; else CHRONY_CHANGED=0; echo "  up to date"; fi
grep -qE '^\s*confdir\s+/etc/chrony/conf.d' /etc/chrony/chrony.conf ||
    echo "  warning: /etc/chrony/chrony.conf does not read conf.d; add: confdir /etc/chrony/conf.d" >&2
systemctl enable --quiet chrony.service
if [ "$GPSD_CHANGED" -eq 1 ]; then systemctl restart gpsd.socket gpsd.service || true; fi
if [ "$CHRONY_CHANGED" -eq 1 ]; then systemctl restart chrony.service || true; fi

if [ "$REBOOT" -eq 1 ]; then
    echo "GPS set up; the serial port and PPS appear after a reboot (or once the HAT is fitted and powered up)"
    exit 10
fi

echo "== GPS checks"
ok() { if eval "$2" > /dev/null 2>&1; then echo "  ok    $1"; else echo "  --    $1${3:+ ($3)}"; fi; }
ok "serial port $GPS_TTY" "[ -e $GPS_TTY ]"
ok "PPS device /dev/pps0" "[ -e /dev/pps0 ]"
ok "gpsd running" "systemctl is-active gpsd.service"
ok "chrony running" "systemctl is-active chrony.service"
ok "GPS talking (NMEA on $GPS_TTY)" "timeout 5 gpspipe -r -n 6 | grep -q '^\\\$G'" "is the HAT fitted?"
ok "chrony locked to PPS" "chronyc -n sources | grep -q '^#\\* *PPS'" "needs a fix and a few minutes"
exit 0

#!/bin/bash
# One-time system setup for a drifter Pi, following setup.md steps 4-9: audio and PPS
# device overlays, GPS serial port, packages, gpsd and chrony configs.
#
#   sudo ./provision.sh                 # on the Pi
#   ./push.sh --provision drifter2      # or from the laptop, together with the software push
#   ./push.sh --provision --wfb drifter3   # also the wfb-ng radio link (install-wfb.sh)
#
# Safe to run again: only settings that differ are changed, and each config file it
# replaces is first backed up once as <file>.orig.
# Exit status: 0 = done, 10 = done but a reboot is needed for driver/serial changes.

set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0" >&2; exit 1; }
WFB=0
[ "${1:-}" = "--wfb" ] && WFB=1

DRIFTER_USER="admin"
CONFIG=/boot/firmware/config.txt
CMDLINE=/boot/firmware/cmdline.txt
PACKAGES=(gpsd gpsd-clients pps-tools chrony exfat-fuse exfatprogs python3-alsaaudio python3-numpy rsync)

REBOOT=0
changed() { echo "  changed: $*"; }

# write_file PATH < content: replace PATH if the content differs; returns 1 if unchanged
write_file() {
    local path=$1 tmp
    tmp=$(mktemp)
    cat > "$tmp"
    if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
        rm -f "$tmp"
        return 1
    fi
    if [ -f "$path" ] && [ ! -f "$path.orig" ]; then cp -p "$path" "$path.orig"; fi
    install -m 644 "$tmp" "$path"
    rm -f "$tmp"
    changed "$path"
}

echo "== Packages"
missing=()
for p in "${PACKAGES[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p")
done
if [ ${#missing[@]} -gt 0 ]; then
    echo "  installing: ${missing[*]}"
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
else
    echo "  all installed"
fi
if ! python3 -c "import alsaaudio, sys; sys.exit(not hasattr(alsaaudio.PCM, 'htimestamp'))"; then
    echo "python3-alsaaudio is older than 0.10 (no PCM.htimestamp); recorder.py will not run" >&2
    exit 1
fi

echo "== Boot config ($CONFIG)"
before=$(md5sum < "$CONFIG")
[ -f "$CONFIG.orig" ] || cp -p "$CONFIG" "$CONFIG.orig"
# Deactivate the native sound cards so the HiFiBerry is the only one
sed -i -E 's/^[[:space:]]*dtparam=audio=on/# dtparam=audio=on/' "$CONFIG"
sed -i -E '/^[[:space:]]*dtoverlay=vc4-kms-v3d/{/noaudio/!s/[[:space:]]*$/,noaudio/}' "$CONFIG"
# HiFiBerry ADC, PPS on GPIO 4 (not 18 as in the online tutorial) and the GPS UART
need=()
for line in "dtoverlay=hifiberry-adc" "dtoverlay=pps-gpio,gpiopin=4" "init_uart_baud=9600" "enable_uart=1"; do
    grep -qxF "$line" "$CONFIG" || need+=("$line")
done
if [ ${#need[@]} -gt 0 ]; then
    { echo ""; echo "[all]"; echo "# Drifter hardware (added by provision.sh)"; printf '%s\n' "${need[@]}"; } >> "$CONFIG"
fi
if [ "$(md5sum < "$CONFIG")" != "$before" ]; then
    changed "$CONFIG"
    REBOOT=1
else
    echo "  up to date"
fi

echo "== Serial console"
# The GPS uses the serial port, so the login console must not
if grep -qE 'console=(serial0|ttyS0|ttyAMA0)' "$CMDLINE"; then
    raspi-config nonint do_serial_cons 1
    changed "serial console disabled ($CMDLINE)"
    REBOOT=1
else
    echo "  already disabled"
fi

echo "== Time zone"
if [ "$(timedatectl show -p Timezone --value)" != "UTC" ]; then
    timedatectl set-timezone UTC
    changed "time zone set to UTC"
else
    echo "  UTC"
fi

echo "== gpsd (/etc/default/gpsd)"
if write_file /etc/default/gpsd <<'EOF'
# Devices gpsd should collect to at boot time.
# They need to be read/writeable, either by user gpsd or the group dialout.
DEVICES="/dev/ttyS0 /dev/pps0"

# Start the gpsd daemon automatically at boot time
START_DAEMON="true"

# Other options you want to pass to gpsd
GPSD_OPTIONS="-n"

# Automatically hot add/remove USB GPS devices via gpsdctl. Off: the GPS is on the serial port, and
# the hotplug would grab (and write to) USB serial devices such as the RFD900x modem's FTDI cable
USBAUTO="false"
EOF
then
    GPSD_CHANGED=1
else
    GPSD_CHANGED=0
    echo "  up to date"
fi
systemctl enable --quiet gpsd.socket gpsd.service

echo "== chrony (/etc/chrony/chrony.conf)"
if write_file /etc/chrony/chrony.conf <<'EOF'
# Welcome to the chrony configuration file. See chrony.conf(5) for more
# information about usable directives.

# Include configuration files found in /etc/chrony/conf.d.
confdir /etc/chrony/conf.d

# Use Debian vendor zone.
pool 2.debian.pool.ntp.org iburst

# Use time sources from DHCP.
sourcedir /run/chrony-dhcp

# Use NTP sources found in /etc/chrony/sources.d.
sourcedir /etc/chrony/sources.d

# This directive specify the location of the file containing ID/key pairs for
# NTP authentication.
keyfile /etc/chrony/chrony.keys

# This directive specify the file into which chronyd will store the rate
# information.
driftfile /var/lib/chrony/chrony.drift

# Save NTS keys and cookies.
ntsdumpdir /var/lib/chrony

# Uncomment the following line to turn logging on.
#log tracking measurements statistics

# Log files location.
logdir /var/log/chrony

# Stop bad estimates upsetting machine clock.
maxupdateskew 100.0

# This directive enables kernel synchronisation (every 11 minutes) of the
# real-time clock. Note that it can't be used along with the 'rtcfile' directive.
rtcsync

# Step the system clock instead of slewing it if the adjustment is larger than
# one second, but only in the first three clock updates.
makestep 1 3

# Get TAI-UTC offset and leap seconds from the system tz database.
# This directive must be commented out when using time sources serving
# leap-smeared time.
leapsectz right/UTC

# Add NMEA and PPS sources from GPS hat
refclock SHM 0 refid NMEA offset 0.29 delay 0.2 noselect
refclock PPS /dev/pps0 refid PPS lock NMEA prefer
EOF
then
    CHRONY_CHANGED=1
else
    CHRONY_CHANGED=0
    echo "  up to date"
fi
systemctl enable --quiet chrony.service

if [ "$REBOOT" -eq 0 ] && [ "$GPSD_CHANGED" -eq 1 ]; then systemctl restart gpsd.socket gpsd.service; fi
if [ "$REBOOT" -eq 0 ] && [ "$CHRONY_CHANGED" -eq 1 ]; then systemctl restart chrony.service; fi

if [ "$WFB" -eq 1 ]; then
    bash "$(dirname "$0")/install-wfb.sh"
fi

echo "== Folders and groups"
install -d -o "$DRIFTER_USER" -g "$DRIFTER_USER" "/home/$DRIFTER_USER/drifter"
mkdir -p /external/drifter
usermod -aG audio "$DRIFTER_USER"
echo "  ok"

echo
if [ "$REBOOT" -eq 1 ]; then
    echo "Provisioning done. Reboot to load the new drivers and serial settings: sudo reboot"
    exit 10
fi

# Hardware checks (only meaningful once the overlays are loaded)
echo "== Checks"
status=0
check() {
    if eval "$2" > /dev/null 2>&1; then echo "  ok    $1"; else echo "  FAIL  $1"; status=1; fi
}
check "HiFiBerry ADC listed by arecord -l" "arecord -l | grep -q sndrpihifiberry"
check "PPS device /dev/pps0" "[ -e /dev/pps0 ]"
check "GPS serial port /dev/serial0" "[ -e /dev/serial0 ]"
check "gpsd running" "systemctl is-active gpsd.service"
check "chrony running" "systemctl is-active chrony.service"
check "python3-alsaaudio importable" "python3 -c 'import alsaaudio'"
echo
if chronyc sources | grep -q '^#\* *PPS'; then
    echo "  ok    chrony locked to PPS"
else
    echo "  (chrony not locked to PPS yet; this needs a GPS fix and a few minutes)"
fi
echo
[ "$status" -eq 0 ] && echo "Provisioning done." || echo "Provisioning done, but some checks failed (see above)."
exit "$status"

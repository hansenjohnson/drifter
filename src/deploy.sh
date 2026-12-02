#!/bin/bash

# Configuration - Set your GPS device and file path here
UNIT_ID=""                                      # The ID of the drifter; leave empty to derive it from the hostname (see below)
GPS_DEVICE="/dev/serial0"                       # Your GPS device
AUDIO_DEVICE="hw:CARD=sndrpihifiberry,DEV=0"    # Audio input device (hw: avoids any resampling)
SAMPLE_RATE="44100"                             # Sample rate (44.1 kHz is standard for audio)
CHANNELS="2"                                   # 1 = hydrophone only; 2 = hydrophone + PPS on input 2 (see setup.md)
FILE_DURATION="300"                             # File duration (seconds)
ADC_GAIN="48"                                   # Hydrophone preamp gain, in mixer steps: -12 dB + 0.5 dB x value (0-104), so 48 = +12 dB
PPS_GAIN="0"                                    # PPS channel preamp gain, same steps (0 = -12 dB, the minimum; only used when CHANNELS=2)
EXT_DIRECTORY="/external/drifter/"              # Path to external storage
EXT_DEVICE=""                                   # Recording drive; empty = the first exFAT partition found (the SD card has none). Set e.g. LABEL=DRIFTER or UUID=... if several exFAT drives are plugged in
SCRIPT_DIR="/home/admin/drifter"                # Location of deploy.sh and recorder.py
STREAM_TAP="127.0.0.1:5700"                     # Live-streaming tap: recorder.py copies the audio here for stream_tx (empty = off)
STARTUP_LOG="$SCRIPT_DIR/log.txt"               # Initial path to startup log file

# Derive the unit ID from the hostname: a leading "drifter" is dropped (drifter2 -> 2,
# drifter-north -> north, buoyA -> buoyA). Characters other than letters, digits and _
# become _, since "-" separates the fields of the data file names (NNN-UNIT<id>-...).
if [ -z "$UNIT_ID" ]; then
    UNIT_ID=$(hostname -s)
    UNIT_ID=${UNIT_ID#drifter}
    UNIT_ID=${UNIT_ID#[-_]}
    [ -z "$UNIT_ID" ] && UNIT_ID=$(hostname -s)
fi
UNIT_ID=${UNIT_ID//[^A-Za-z0-9_]/_}

# delay startup (wait 3s to make sure pi is booted prior to logging)
sleep 3

# write to startup log file
exec >> $STARTUP_LOG 2>&1

# Print parameters
echo ""
echo "#################################################"
echo "## Drifter started at: $(date +'%Y-%m-%d %H:%M:%S %Z') ##"
echo "#################################################"

echo ""
echo "Using the following parameters:"
echo "    UNIT_ID=$UNIT_ID"
echo "    GPS_DEVICE=$GPS_DEVICE"
echo "    AUDIO_DEVICE=$AUDIO_DEVICE"
echo "    SAMPLE_RATE=$SAMPLE_RATE"
echo "    CHANNELS=$CHANNELS"
echo "    ADC_GAIN=$ADC_GAIN"
echo "    PPS_GAIN=$PPS_GAIN"
echo "    FILE_DURATION=$FILE_DURATION"
echo "    EXT_DIRECTORY=$EXT_DIRECTORY"
echo "    EXT_DEVICE=${EXT_DEVICE:-auto}"
echo "    LOCAL_TIMEZONE=$(date +%Z)"
echo "    STREAM_TAP=${STREAM_TAP:-off}"
echo "    CODE_VERSION=$(head -n 1 "$SCRIPT_DIR/VERSION" 2>/dev/null || echo unknown)"
echo ""

# Check if the external drive is mounted. A drive that drops off USB and comes back (as when the
# radio adapter on the same hub is replugged) gets a new device name (sda1 -> sdb1) and leaves a
# dead mount behind that still counts as mounted but gives I/O errors; replace it. The recorder
# exits on such a write error mid-run, and systemd restarts this script, which remounts here.
if mountpoint -q "$EXT_DIRECTORY"; then
    MOUNTED_DEV=$(findmnt -no SOURCE "$EXT_DIRECTORY")
    if [ -b "$MOUNTED_DEV" ] && ls "$EXT_DIRECTORY" > /dev/null 2>&1; then
        echo "External drive is mounted! ($MOUNTED_DEV)"
    else
        echo "External drive mount is stale ($MOUNTED_DEV is gone or unreadable); unmounting it"
        sudo umount -l "$EXT_DIRECTORY"
    fi
fi
if ! mountpoint -q "$EXT_DIRECTORY"; then
    echo "External drive is not mounted. Mounting now..."
    DEV="$EXT_DEVICE"
    if [ -z "$DEV" ]; then
        # -c /dev/null: probe the devices now rather than trust blkid's cache, which can list a vanished sda1
        EXFAT_DEVS=$(sudo blkid -c /dev/null -t TYPE=exfat -o device | sort)
        DEV=$(echo "$EXFAT_DEVS" | head -n 1)
        [ "$(echo "$EXFAT_DEVS" | grep -c .)" -gt 1 ] && echo "Several exFAT partitions ($(echo $EXFAT_DEVS)); using $DEV (set EXT_DEVICE to choose)"
    fi
    sudo mkdir -p "$EXT_DIRECTORY"
    # don't fall back to recording onto the SD card; systemd retries after RestartSec
    if [ -z "$DEV" ]; then
        echo "No exFAT drive found (is the external drive plugged in?), exiting"
        exit 1
    fi
    if ! sudo mount -t exfat -o uid=admin,gid=admin "$DEV" "$EXT_DIRECTORY"; then
        echo "Could not mount $DEV on $EXT_DIRECTORY, exiting"
        exit 1
    fi
    echo "Mounted $(findmnt -no SOURCE "$EXT_DIRECTORY") on $EXT_DIRECTORY"
fi

# Create a data directory
prefix="dep_" # prefix for data directory
padding=2  # Number of digits in the folder name, e.g., 001, 002, etc.

# Find the highest existing numbered folder
cd $EXT_DIRECTORY
max=0
for dir in ${prefix}[0-9]*; do
    if [[ -d "$dir" ]]; then
        num=$(basename "$dir" | sed -E "s/^${prefix}0*([0-9]+)$/\1/")
        if [[ "$num" =~ ^[0-9]+$ ]]; then
            (( num > max )) && max=$num
        fi
    fi
done

# Increment and pad with zeros
next=$((max + 1))
padded=$(printf "%0${padding}d" "$next")

# Create the new directory
DATA_DIRECTORY="$EXT_DIRECTORY/${prefix}${padded}"
mkdir -p "$DATA_DIRECTORY"
echo "Created directory: $DATA_DIRECTORY"
echo ""

# Set gain level (left = hydrophone, right = PPS)
echo "Setting preamp gain to step $ADC_GAIN = $(( ADC_GAIN / 2 - 12 )) dB (hydrophone), step $PPS_GAIN = $(( PPS_GAIN / 2 - 12 )) dB (input 2)"
amixer -D sysdefault cset name='ADC Capture Volume' $ADC_GAIN,$PPS_GAIN
echo ""

echo "Confirming GPS is active"
# Start gpsd if it's not already running
if ! pgrep -x "gpsd" > /dev/null; then
    echo "Starting gpsd..."
    sudo gpsd $GPS_DEVICE
    sleep 3 # wait to allow to start
fi
echo ""

echo "Confirming CHRONY is active"
# Start chrony if it's not already running
if ! pgrep -x "chronyd" > /dev/null; then
    echo "Starting chrony daemon..."
    sudo systemctl start chrony
    sleep 3 # wait to allow to start
fi
echo ""

echo "Killing any existing gpspipe, arecord or recorder jobs"
pkill gpspipe
pkill arecord
pkill -f recorder.py
echo ""

# Recording (and so live streaming, which taps the recorder) starts at once, without waiting for
# a GPS fix or PPS time sync. Until chrony locks to PPS the clock is the Pi's stale boot time (no
# RTC); chrony steps it when the GPS first gives it time (makestep in chrony.conf). That is all
# recorded: the .gps logs record PPS from the fix on, files recorded before it are re-timed in
# post-processing (tdoa.timing.carried_offsets), and each stream packet is marked with the clock's
# state then (TIMING_SYSTEM before the lock, TIMING_GPS after).
GPS_MODE=$(gpspipe -w -n 4 -x 2 | grep -o '"mode":[0-9]*' | tail -n 1 | cut -d':' -f2)
case "$GPS_MODE" in
    2|3) echo "GPS has a fix (mode $GPS_MODE)" ;;
    *) echo "No GPS fix yet (mode ${GPS_MODE:-unknown}); recording anyway, the clock is set when it comes" ;;
esac
if [ "$(chronyc tracking | sed -n 's/^Leap status *: *//p')" = "Normal" ] && chronyc sources | grep -q '^#\* *PPS'; then
    echo "Time synchronised to PPS"
else
    echo "Not yet synchronised to PPS; recording anyway"
fi
echo ""

echo "Chrony time sources:"
chronyc sources
echo ""
echo "Chrony time sync details:"
chronyc tracking
echo ""

# Main recording
echo ""
echo "### Starting recording... ###"
echo ""

# Move startup log file; the recorder keeps appending its own messages to it
mv "$STARTUP_LOG" "$DATA_DIRECTORY/log.txt"
exec >> "$DATA_DIRECTORY/log.txt" 2>&1

# One continuous capture, split into gapless files of FILE_DURATION seconds with
# timing sidecars (.tim), gpsd logs (.gps) and status logs (.log)
exec python3 "$SCRIPT_DIR/recorder.py" \
    --unit "$UNIT_ID" \
    --dir "$DATA_DIRECTORY" \
    --device "$AUDIO_DEVICE" \
    --rate "$SAMPLE_RATE" \
    --channels "$CHANNELS" \
    --duration "$FILE_DURATION" \
    --gain "$ADC_GAIN" \
    --pps-gain "$PPS_GAIN" \
    --gps-device "$GPS_DEVICE" \
    --time-limit 0 \
    --tap "$STREAM_TAP"

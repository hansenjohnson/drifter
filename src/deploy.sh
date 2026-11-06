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
TIME_LIMIT="300"                                # Maximum time to wait for a GPS fix, then for time sync, before starting to record (seconds each; the sync wait is skipped without a fix)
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

# Seconds since boot. Unlike the wall clock this does not jump when chrony steps the clock
# (by months after a cold boot, as the Pi has no RTC), so it is used to time the waits below.
uptime_s() { cut -d. -f1 /proc/uptime; }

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
echo "    TIME_LIMIT=$TIME_LIMIT"
echo "    LOCAL_TIMEZONE=$(date +%Z)"
echo "    STREAM_TAP=${STREAM_TAP:-off}"
echo "    CODE_VERSION=$(head -n 1 "$SCRIPT_DIR/VERSION" 2>/dev/null || echo unknown)"
echo ""

# Check if the external drive is mounted
if mountpoint -q "$EXT_DIRECTORY"; then
    echo "External drive is mounted!"
else
    echo "External drive is not mounted. Mounting now..."
    sudo mkdir -p "$EXT_DIRECTORY"
    if ! sudo mount -t exfat -o uid=admin,gid=admin /dev/sda1 "$EXT_DIRECTORY"; then
        # don't fall back to recording onto the SD card; systemd retries after RestartSec
        echo "Could not mount /dev/sda1 on $EXT_DIRECTORY, exiting"
        exit 1
    fi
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

# Record the start time
START_TIME=$(uptime_s)

echo "Waiting to acquire GPS fix..."
GPS_FIX=0
while true; do

    # Get the current time
    CURRENT_TIME=$(uptime_s)

    # Calculate elapsed time
    ELAPSED_TIME=$((CURRENT_TIME - START_TIME))

    # Get the GPS fix status using gpspipe and check if we have a valid fix
    GPS_MODE=$(gpspipe -w -n 4 -x 2 | grep -o '"mode":[0-9]*' | cut -d':' -f2)

    if [[ "$GPS_MODE" == "2" || "$GPS_MODE" == "3" ]]; then
        echo "GPS fix obtained! Time to fix: $ELAPSED_TIME s"
        echo ""
        GPS_FIX=1
        break
    fi

    if [ "$ELAPSED_TIME" -ge "$TIME_LIMIT" ]; then
        echo "Time limit exceeded :( Starting to record without GPS..."
        echo ""
        break
    fi

    echo "No GPS fix yet, waiting..."
    sleep 3

done

# Update the start time
START_TIME=$(uptime_s)

# Synchronized means chrony has selected PPS (#* in chronyc sources) and reports a normal leap status.
# Recording starts regardless after TIME_LIMIT; files recorded before sync are re-timed in post-processing.
# Skipped when there is no GPS fix: without one the GPS gives no PPS to lock to.
if [ "$GPS_FIX" -eq 1 ]; then
    echo "Waiting for chrony to lock to PPS..."
    while true; do

        # Get the current time
        CURRENT_TIME=$(uptime_s)

        # Calculate elapsed time
        ELAPSED_TIME=$((CURRENT_TIME - START_TIME))

        LEAP_STATUS=$(chronyc tracking | sed -n 's/^Leap status *: *//p')
        PPS_SELECTED=$(chronyc sources | grep -c '^#\* *PPS')

        if [ "$LEAP_STATUS" == "Normal" ] && [ "$PPS_SELECTED" -ge 1 ]; then
            echo "Time synchronised to PPS! Time to sync: $ELAPSED_TIME s"
            echo ""

            # Step the clock once now so recording starts on GPS time (chrony slews after this)
            echo "Synchronizing time with GPS..."
            sudo chronyc makestep
            echo ""
            break
        fi

        if [ "$ELAPSED_TIME" -ge "$TIME_LIMIT" ]; then
            echo "Time limit exceeded :( Starting to record without PPS time sync..."
            echo ""
            break
        fi

        echo "No PPS time sync yet (leap status: $LEAP_STATUS), waiting..."
        sleep 3
    done
else
    echo "No GPS fix, so no PPS to lock to: not waiting for time sync. Starting to record without it..."
    echo ""
fi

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
    --time-limit "$TIME_LIMIT" \
    --tap "$STREAM_TAP"

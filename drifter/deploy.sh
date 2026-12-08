#!/bin/bash

# Configuration - Set your GPS device and file path here
UNIT_ID=""                                      # The ID of the drifter; leave empty to derive it from the hostname (see below)
GPS_DEVICE="/dev/serial0"                       # Your GPS device
AUDIO_DEVICE="hw:CARD=sndrpihifiberry,DEV=0"    # Audio input device (hw: avoids any resampling)
SAMPLE_RATE="44100"                             # Sample rate (44.1 kHz is standard for audio)
CHANNELS="2"                                   # 1 = hydrophone only; 2 = hydrophone + PPS on input 2 (see docs/setup.md)
FILE_DURATION="300"                             # File duration (seconds)
ADC_GAIN="48"                                   # Hydrophone preamp gain, in mixer steps: -12 dB + 0.5 dB x value (0-104), so 48 = +12 dB
PPS_GAIN="0"                                    # PPS channel preamp gain, same steps (0 = -12 dB, the minimum; only used when CHANNELS=2)
EXT_DIRECTORY="/external/drifter/"              # Path to external storage
EXT_DEVICE=""                                   # Recording drive; empty = the first exFAT partition found (the SD card has none). Set e.g. LABEL=DRIFTER or UUID=... if several exFAT drives are plugged in
EXT_RESERVE_GB="0.2"                            # Stop writing to the drive below this much free space (GB); the live stream carries on
EXT_MOUNT_TIMEOUT="90"                          # At startup, keep trying to mount the drive this long (seconds), then record to the SD card instead
EXT_REMOUNT_TIMEOUT="20"                        # The same after the drive failed mid-recording (shorter: recording and streaming are stopped meanwhile)
SD_DIRECTORY="/home/admin/drifter-data/"        # Fallback recordings on the Pi's SD card, when the drive cannot be mounted
SD_RESERVE_GB="4"                               # Stop writing to the SD card below this much free space (GB), so the OS keeps working
SD_CHECK_INTERVAL="30"                          # While on the SD card, look for the drive this often (seconds) and switch back to it
SCRIPT_DIR="/home/admin/drifter"                # Location of deploy.sh and recorder.py
STREAM_TAP="127.0.0.1:5700"                     # Live-streaming tap: recorder.py copies the audio here for stream_tx (empty = off)
STARTUP_LOG="$SCRIPT_DIR/log.txt"               # Initial path to startup log file

# Per-drifter overrides of the settings above, e.g. ADC_GAIN="60": written by the base station's web
# app (tdoa.base), and kept by push.sh, which only replaces this file
[ -f "$SCRIPT_DIR/deploy.env" ] && . "$SCRIPT_DIR/deploy.env"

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

# Recorder state for the status telemetry (in RAM); recorder.py rewrites it every second once running
STATE_FILE="/dev/shm/drifter-recorder.json"

# Seconds since boot. Unlike the wall clock this does not jump when chrony steps the clock
# (by months after a cold boot, as the Pi has no RTC), so it times the waits below.
uptime_s() { cut -d. -f1 /proc/uptime; }

# Tell the telemetry what we are doing before the recorder runs (e.g. still trying to mount the drive)
write_state() {  # STORE ERROR
    printf '{"t": %s, "boot": %s, "pid": %s, "store": "%s", "writing": false, "paused": "starting", "err": "%s"}\n' \
        "$(date +%s)" "$(cut -d' ' -f1 /proc/uptime)" "$$" "$1" "$2" > "$STATE_FILE.tmp" && mv "$STATE_FILE.tmp" "$STATE_FILE"
}

# deploy.sh --after-storage-failure [quick]: run again by itself (not by systemd, whose restart waits
# 30 s) when the recorder lost its drive: look for the drive for only EXT_REMOUNT_TIMEOUT, or with
# "quick" (it failed again within a minute of being remounted after a failure) go straight to the SD card.
AFTER_FAILURE=""
if [ "${1:-}" = "--after-storage-failure" ]; then
    AFTER_FAILURE="${2:-remount}"
fi

# delay startup (wait 3s to make sure pi is booted prior to logging)
[ -n "$AFTER_FAILURE" ] || sleep 3

# write to startup log file
exec >> $STARTUP_LOG 2>&1

# Print parameters
echo ""
echo "#################################################"
echo "## Drifter started at: $(date +'%Y-%m-%d %H:%M:%S %Z') ##"
[ -n "$AFTER_FAILURE" ] && echo "## (again after the drive failed mid-recording)  ##"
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
echo "    EXT_MOUNT_TIMEOUT=$EXT_MOUNT_TIMEOUT"
echo "    SD_DIRECTORY=$SD_DIRECTORY"
echo "    LOCAL_TIMEZONE=$(date +%Z)"
echo "    STREAM_TAP=${STREAM_TAP:-off}"
echo "    CODE_VERSION=$(head -n 1 "$SCRIPT_DIR/VERSION" 2>/dev/null || echo unknown)"
echo ""

# mount_drive [quiet]: make sure the external drive is mounted and readable on EXT_DIRECTORY.
# A drive that drops off USB and comes back (as when the radio adapter on the same hub is
# replugged) gets a new device name (sda1 -> sdb1) and leaves a dead mount behind that still
# counts as mounted but gives I/O errors; that is replaced. So is a mount that has gone read-only
# (the kernel does that after filesystem errors). The recorder exits on a write error mid-run, and
# this script runs again (--after-storage-failure) and remounts here.
writable() {  # can we create a file on the drive? (timeout: a dying drive can hang)
    timeout 5 touch "$EXT_DIRECTORY/.drifter-write-test" 2> /dev/null &&
        timeout 5 rm -f "$EXT_DIRECTORY/.drifter-write-test" 2> /dev/null
}
mount_drive() {
    local quiet=${1:-} dev devs
    if mountpoint -q "$EXT_DIRECTORY"; then
        dev=$(findmnt -no SOURCE "$EXT_DIRECTORY")
        if [ -b "$dev" ] && timeout 5 ls "$EXT_DIRECTORY" > /dev/null 2>&1 && writable; then
            [ -n "$quiet" ] || echo "External drive is mounted! ($dev)"
            return 0
        fi
        echo "External drive mount is stale ($dev is gone, unreadable or read-only); unmounting it"
        sudo umount -l "$EXT_DIRECTORY"
    fi
    dev="$EXT_DEVICE"
    if [ -z "$dev" ]; then
        # -c /dev/null: probe the devices now rather than trust blkid's cache, which can list a vanished sda1
        devs=$(sudo blkid -c /dev/null -t TYPE=exfat -o device | sort)
        dev=$(echo "$devs" | head -n 1)
        [ "$(echo "$devs" | grep -c .)" -gt 1 ] && echo "Several exFAT partitions ($(echo $devs)); using $dev (set EXT_DEVICE to choose)"
    fi
    if [ -z "$dev" ]; then
        [ -n "$quiet" ] || echo "No exFAT drive found (is the external drive plugged in?)"
        return 1
    fi
    sudo mkdir -p "$EXT_DIRECTORY"
    if ! sudo mount -t exfat -o uid=admin,gid=admin "$dev" "$EXT_DIRECTORY"; then
        echo "Could not mount $dev on $EXT_DIRECTORY"
        return 1
    fi
    if ! writable; then
        echo "Mounted $dev, but cannot write to it; unmounting it"
        sudo umount -l "$EXT_DIRECTORY"
        return 1
    fi
    echo "Mounted $(findmnt -no SOURCE "$EXT_DIRECTORY") on $EXT_DIRECTORY"
}

# Record to the external drive; if it cannot be mounted within EXT_MOUNT_TIMEOUT (EXT_REMOUNT_TIMEOUT
# after a failure mid-recording), to the SD card (SD_DIRECTORY), keeping SD_RESERVE_GB free for the
# OS. While on the SD card the drive is looked for every SD_CHECK_INTERVAL seconds, and recording
# moves back to it when it turns up.
USE_DRIVE=0
if [ "$AFTER_FAILURE" = "quick" ]; then
    echo "!! The drive failed again within a minute of being mounted: not using it for now"
    MOUNT_TIMEOUT=$EXT_REMOUNT_TIMEOUT
else
    MOUNT_TIMEOUT=$EXT_MOUNT_TIMEOUT
    [ -n "$AFTER_FAILURE" ] && MOUNT_TIMEOUT=$EXT_REMOUNT_TIMEOUT
    START_TIME=$(uptime_s)
    ATTEMPT=1
    while true; do
        if mount_drive; then
            USE_DRIVE=1
            break
        fi
        if [ $(( $(uptime_s) - START_TIME )) -ge "$MOUNT_TIMEOUT" ]; then
            break
        fi
        write_state none "waiting for the drive (attempt $ATTEMPT)"
        echo "Retrying in 5 s (attempt $ATTEMPT; falling back to the SD card after ${MOUNT_TIMEOUT} s)"
        ATTEMPT=$((ATTEMPT + 1))
        sleep 5
    done
fi
if [ "$USE_DRIVE" -eq 1 ]; then
    STORE="external"
    DATA_ROOT="$EXT_DIRECTORY"
    RESERVE_GB="$EXT_RESERVE_GB"
else
    STORE="sd"
    DATA_ROOT="$SD_DIRECTORY"
    RESERVE_GB="$SD_RESERVE_GB"
    [ "$AFTER_FAILURE" = "quick" ] ||
        echo "!! Could not mount the external drive within ${MOUNT_TIMEOUT} s: recording to the SD card in $SD_DIRECTORY"
    echo "!! (stops below $SD_RESERVE_GB GB free; moves back to the drive when it turns up)"
    mkdir -p "$SD_DIRECTORY"
fi
echo ""

# Create a data directory
prefix="dep_" # prefix for data directory
padding=2  # Number of digits in the folder name, e.g., 001, 002, etc.

# Find the highest existing numbered folder
cd "$DATA_ROOT"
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
DATA_DIRECTORY="${DATA_ROOT%/}/${prefix}${padded}"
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
# post-processing (tdoa.analysis.timing.carried_offsets), and each stream packet is marked with the clock's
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
RECORDER=(python3 "$SCRIPT_DIR/recorder.py"
    --unit "$UNIT_ID"
    --dir "$DATA_DIRECTORY"
    --device "$AUDIO_DEVICE"
    --rate "$SAMPLE_RATE"
    --channels "$CHANNELS"
    --duration "$FILE_DURATION"
    --gain "$ADC_GAIN"
    --pps-gain "$PPS_GAIN"
    --gps-device "$GPS_DEVICE"
    --time-limit 0
    --tap "$STREAM_TAP"
    --store "$STORE"
    --reserve-gb "$RESERVE_GB"
    --state-file "$STATE_FILE")

REC_START=$(uptime_s)
"${RECORDER[@]}" &
REC_PID=$!
# stopping the service: let the recorder close its files, then end
trap 'kill -TERM "$REC_PID" 2>/dev/null; wait "$REC_PID"; exit 0' TERM INT

if [ "$STORE" = "sd" ]; then
    # On the SD card: move back to the drive as soon as it can be mounted (after a drive that kept
    # failing, give it 10 minutes first, so a flaky one does not bounce the recording back and forth)
    NEXT_CHECK=$SD_CHECK_INTERVAL
    [ "$AFTER_FAILURE" = "quick" ] && NEXT_CHECK=600
    while kill -0 "$REC_PID" 2>/dev/null; do
        sleep "$NEXT_CHECK" &
        wait $!  # (waiting on sleep in the background lets the TERM trap run at once)
        NEXT_CHECK=$SD_CHECK_INTERVAL
        kill -0 "$REC_PID" 2>/dev/null || break
        if mount_drive quiet; then
            echo "External drive is back: stopping the SD card recording and moving to the drive"
            kill -TERM "$REC_PID"
            wait "$REC_PID"
            trap - TERM INT
            exec "$SCRIPT_DIR/deploy.sh"
        fi
    done
fi

wait "$REC_PID"
CODE=$?
# exit 2 = recorder.py's storage failure; any other failure counts as one too when the drive has gone
if [ "$CODE" -ne 0 ] && [ "$STORE" = "external" ] && ! writable; then
    CODE=2
fi
if [ "$CODE" -eq 2 ]; then
    # Storage failed (recorder.py exit 2): start over at once rather than wait for systemd's 30 s
    # restart, looking for the drive only briefly. Logging goes back to the SD card: the old log may
    # be on the drive that just failed.
    exec >> "$STARTUP_LOG" 2>&1
    trap - TERM INT
    RAN=$(( $(uptime_s) - REC_START ))
    if [ "$STORE" = "external" ] && [ -n "$AFTER_FAILURE" ] && [ "$RAN" -lt 60 ]; then
        echo "!! Writing to the drive failed again, ${RAN} s after it was remounted; starting over on the SD card"
        exec "$SCRIPT_DIR/deploy.sh" --after-storage-failure quick
    fi
    echo "!! Writing to $DATA_DIRECTORY failed after ${RAN} s; starting over"
    exec "$SCRIPT_DIR/deploy.sh" --after-storage-failure
fi
exit "$CODE"

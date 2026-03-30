#!/bin/bash

# Configuration - Set your GPS device and file path here
UNIT_ID="1"                                     # The ID of the drifter
GPS_DEVICE="/dev/serial0"                       # Your GPS device
AUDIO_DEVICE="sysdefault"                       # Audio input device (modify if necessary)
SAMPLE_RATE="44100"                             # Sample rate (44.1 kHz is standard for audio)
FILE_DURATION="300"                             # File duration (seconds)
ADC_GAIN="48"                                   # ADC preamp gain (dB)
EXT_DIRECTORY="/external/drifter/"              # Path to external storage
TIME_LIMIT="30"                                 # Maximum time to wait for a GPS fix and time sync before starting to record (seconds)
STARTUP_LOG="/home/admin/drifter/log.txt"          # Initial path to startup log file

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
echo "    ADC_GAIN=$ADC_GAIN"
echo "    FILE_DURATION=$FILE_DURATION"
echo "    EXT_DIRECTORY=$EXT_DIRECTORY"
echo "    TIME_LIMIT=$TIME_LIMIT"
echo "    LOCAL_TIMEZONE=$(date +%Z)"
echo ""

# Check if the external drive is mounted
if mount | grep -q $EXT_DIRECTORY; then
    echo "External drive is mounted!"
else
    echo "External drive is not mounted. Mounting now..."
    sudo mkdir -p $EXT_DIRECTORY
    sudo mount -t exfat -o uid=admin,gid=admin /dev/sda1 $EXT_DIRECTORY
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

# Set gain level
echo "Setting preamp gain to $ADC_GAIN dB"
amixer -D sysdefault cset name='ADC Capture Volume' $ADC_GAIN,$ADC_GAIN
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
# Start gpsd if it's not already running
if ! pgrep -x "chronyd" > /dev/null; then
    echo "Starting chrony daemon..."
    sudo systemctl start chrony
    sleep 3 # wait to allow to start
fi
echo ""

echo "Killing any existing gpspipe or arecord jobs"
pkill gpspipe
pkill arecord
echo ""

# Record the start time
START_TIME=$(date +%s)

echo "Waiting to acquire GPS fix..."
while true; do
    
    # Get the current time
    CURRENT_TIME=$(date +%s)
    
    # Calculate elapsed time
    ELAPSED_TIME=$((CURRENT_TIME - START_TIME))
    
    # Get the GPS fix status using gpspipe and check if we have a valid fix
    GPS_MODE=$(gpspipe -w -n 4 -x 2 | grep -o '"mode":[0-9]*' | cut -d':' -f2)
    
    if [[ "$GPS_MODE" == "2" || "$GPS_MODE" == "3" ]]; then
        echo "GPS fix obtained! Time to fix: $ELAPSED_TIME s"
        echo ""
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
START_TIME=$(date +%s)

echo "Waiting for chrony to sync time..."
while true; do
    
    # Get the current time
    CURRENT_TIME=$(date +%s)
    
    # Calculate elapsed time
    ELAPSED_TIME=$((CURRENT_TIME - START_TIME))
    
    # Get the leap status from chronyc tracking
    LEAP_STATUS=$(chronyc tracking | grep -i "Leap status" | awk '{print $4}')
    
    # Check if leap status is normal
    if [ "$LEAP_STATUS" == "Normal" ]; then
        echo "Time synchronized! Time to sync: $ELAPSED_TIME s"     
        echo ""

        # Force a time sync with the GPS        
        echo "Chrony time sources:"
        chronyc sources
        echo ""
        echo "Synchronizing time with GPS..."
        sudo chronyc makestep
        echo ""
        echo "Chrony time sync details:"
        chronyc tracking
        echo

        break
    fi

    if [ "$ELAPSED_TIME" -ge "$TIME_LIMIT" ]; then
        echo "Time limit exceeded :( Starting to record without GPS-time sync..."
        echo ""
        break
    fi

    echo "No time sync yet, waiting..."
    sleep 3
done

# Main loop to collect data and sync time
echo ""
echo "### Starting recording... ###"
echo ""

echo "#################"
echo "### ERROR LOG ###"
echo "#################"
echo ""

# Move startup log file
mv "$STARTUP_LOG" "$DATA_DIRECTORY/log.txt"

CNT=1
while true; do
    
    # Define filenames based on timestamp
    TIMESTAMP="$(date +'%Y-%m-%d_%H%M%S')"
    NUM=$(printf "%03d" "$CNT")
    GPS_FILE="$DATA_DIRECTORY/$NUM-UNIT$UNIT_ID-$TIMESTAMP.gps"
    LOG_FILE="$DATA_DIRECTORY/$NUM-UNIT$UNIT_ID-$TIMESTAMP.log"
    WAV_FILE="$DATA_DIRECTORY/$NUM-UNIT$UNIT_ID-$TIMESTAMP.wav"
    
    # create log file
    touch $LOG_FILE

    echo "## Log for files beginning at: $TIMESTAMP ##" >> "$LOG_FILE" 
    echo "File number: $NUM" >> "$LOG_FILE" 
    echo "" >> "$LOG_FILE"
    
    echo "Using the following parameters:" >> "$LOG_FILE" 
    echo "    UNIT_ID=$UNIT_ID" >> "$LOG_FILE" 
    echo "    GPS_DEVICE=$GPS_DEVICE" >> "$LOG_FILE" 
    echo "    AUDIO_DEVICE=$AUDIO_DEVICE" >> "$LOG_FILE" 
    echo "    SAMPLE_RATE=$SAMPLE_RATE" >> "$LOG_FILE" 
    echo "    ADC_GAIN=$ADC_GAIN" >> "$LOG_FILE" 
    echo "    FILE_DURATION=$FILE_DURATION" >> "$LOG_FILE" 
    echo "    DATA_DIRECTORY=$DATA_DIRECTORY" >> "$LOG_FILE" 
    echo "    TIME_LIMIT=$TIME_LIMIT" >> "$LOG_FILE" 
    echo "    LOCAL_TIMEZONE=$(date +%Z)" >> "$LOG_FILE" 
    echo "" >> "$LOG_FILE" 

    # Report system voltage
    echo "Measured system voltage:" >> "$LOG_FILE" 
    vcgencmd measure_volts >> "$LOG_FILE"
    echo "" >> "$LOG_FILE" 

    # Force a time sync with the GPS
    echo "Chrony time sources:" >> "$LOG_FILE"
    chronyc sources >> "$LOG_FILE" 2>&1
    echo "" >> "$LOG_FILE"    
    echo "Synchronizing time with GPS..." >> "$LOG_FILE"
    sudo chronyc makestep >> "$LOG_FILE" 2>&1
    echo "" >> "$LOG_FILE"
    echo "Chrony time sync details:" >> "$LOG_FILE"
    chronyc tracking >> "$LOG_FILE" 2>&1
    echo "" >> "$LOG_FILE"

    # Record GPS data
    echo "Recording to GPS file: $GPS_FILE" >> "$LOG_FILE"
    gpspipe -P -r -o $GPS_FILE & >> "$LOG_FILE" 2>&1
    GPS_PID=$!

    # Record acoustic data
    echo "Recording to WAV file: $WAV_FILE" >> "$LOG_FILE"
    arecord -D "$AUDIO_DEVICE" -r "$SAMPLE_RATE" -c 1 -f S16 -t wav -q "$WAV_FILE" & >> "$LOG_FILE" 2>&1
    PAM_PID=$!
    echo "" >> "$LOG_FILE"

    # Sleep for file duration
    echo "Recording for $FILE_DURATION seconds..." >> "$LOG_FILE"
    sleep $FILE_DURATION

    # Stop recording
    kill $GPS_PID
    kill $PAM_PID
    echo "Recording stopped" >> "$LOG_FILE"
    echo "" >> "$LOG_FILE"

    # increase counter
    ((CNT++))
done

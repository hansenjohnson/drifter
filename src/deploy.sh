#!/bin/bash

# Configuration - Set your GPS device and file path here
GPS_DEVICE="/dev/ttyUSB0"                       # Your GPS device
AUDIO_DEVICE="sysdefault"                       # Audio input device (modify if necessary)
SAMPLE_RATE="44100"                             # Sample rate (44.1 kHz is standard for audio)
FILE_DURATION="300"                             # File duration in seconds (5 minutes)
ADC_GAIN="96"                                   # ADC preamp gain (dB)
EXT_DIRECTORY="/media/external"                 # Path to external storage
DATA_DIRECTORY="$EXT_DIRECTORY/data"            # Path to data directory
REQUIRE_GPS="1"                                 # Require GPS prior to recording audio

# delay startup (wait 3s to make sure pi is booted prior to logging)
sleep 3 

# Print parameters
echo ""
echo "#############################################"
echo "## Drifter started at: $(date +'%Y-%m-%d %H:%M:%S') ##"
echo "#############################################"

echo ""
echo "Using the following parameters:"
echo "    GPS_DEVICE=$GPS_DEVICE"
echo "    AUDIO_DEVICE=$AUDIO_DEVICE"
echo "    SAMPLE_RATE=$SAMPLE_RATE"
echo "    ADC_GAIN=$ADC_GAIN"
echo "    FILE_DURATION=$FILE_DURATION"
echo "    DATA_DIRECTORY=$DATA_DIRECTORY"
echo ""

# Check if the external drive is mounted
if mount | grep -q $EXT_DIRECTORY; then
    echo "External drive is mounted!"
else
    echo "External drive is not mounted. Mounting now..."
    sudo mkdir -p $EXT_DIRECTORY
    sudo mount /dev/sda1 $EXT_DIRECTORY
fi

# Create data directory
echo "Creating output directory at: $DATA_DIRECTORY"
sudo chmod -R 777 $EXT_DIRECTORY
sudo mkdir -p $DATA_DIRECTORY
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

# 
if [ "$REQUIRE_GPS" == "1"]; then
    echo "Waiting to acquire GPS fix..."
    # Check if gpsd is providing data from the GPS device
    while true; do
        # Get the GPS fix status using gpspipe and check if we have a valid fix
        GPS_MODE=$(gpspipe -w -n 4 | grep -o '"mode":[0-9]*' | cut -d':' -f2)
        
        if [[ "$GPS_MODE" == "2" || "$GPS_MODE" == "3" ]]; then
            echo "GPS fix obtained!"
            break
        else
            echo "No GPS fix yet, waiting..."
            sleep 3
        fi
    done

    echo "Waiting for chrony to sync time..."
    # Check if gpsd is providing data from the GPS device
    while true; do
        # Get the leap status from chronyc tracking
        LEAP_STATUS=$(chronyc tracking | grep -i "Leap status" | awk '{print $4}')
        
        # Check if leap status is normal
        if [ "$LEAP_STATUS" == "Normal" ]; then
            echo "Chrony tracking activated!"        
            break
        else
            echo "Chrony is not activated yet, waiting..."
            sleep 3
        fi
    done
else
    echo "Starting recording without waiting to acquire GPS..."
done

# Main loop to collect data and sync time
echo ""
echo "### Starting recording... ###"
echo ""
while true; do
    
    # Define filenames based on timestamp
    TIMESTAMP="$(date +'%Y-%m-%d_%H%M%S')"
    GPS_FILE="$DATA_DIRECTORY/$TIMESTAMP.gps"
    LOG_FILE="$DATA_DIRECTORY/$TIMESTAMP.log"
    WAV_FILE="$DATA_DIRECTORY/$TIMESTAMP.wav"
    
    # create log file
    touch $LOG_FILE

    echo "## Log for files beginning at: $TIMESTAMP ##" >> "$LOG_FILE" 
    echo "" >> "$LOG_FILE"
    
    echo "Using the following parameters:" >> "$LOG_FILE" 
    echo "    GPS_DEVICE=$GPS_DEVICE" >> "$LOG_FILE" 
    echo "    AUDIO_DEVICE=$AUDIO_DEVICE" >> "$LOG_FILE" 
    echo "    SAMPLE_RATE=$SAMPLE_RATE" >> "$LOG_FILE" 
    echo "    ADC_GAIN=$ADC_GAIN" >> "$LOG_FILE" 
    echo "    FILE_DURATION=$FILE_DURATION" >> "$LOG_FILE" 
    echo "    DATA_DIRECTORY=$DATA_DIRECTORY" >> "$LOG_FILE" 
    echo "" >> "$LOG_FILE" 

    # Force a time sync with the GPS
    echo "Synchronizing time with GPS..." >> "$LOG_FILE"
    sudo chronyc makestep >> "$LOG_FILE" 2>&1
    echo "" >> "$LOG_FILE"
    echo "Chrony time sync details:" >> "$LOG_FILE"
    sudo chronyc tracking >> "$LOG_FILE" 2>&1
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
done

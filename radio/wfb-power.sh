#!/bin/bash
# Show or change the wfb-ng radio's transmit power (shorthand for wfb-radio.sh --power).
#
#   radio/wfb-power.sh                              # show this machine's settings
#   sudo radio/wfb-power.sh 30                      # set the laptop's adapter to index 30
#   radio/wfb-power.sh 30 --hosts drifter2,drifter3 # set the buoys' (over ssh, from the laptop)
#   radio/wfb-power.sh --hosts drifter3             # show the buoys'
#
# POWER is the driver's raw power index 1-63 (63 = max; roughly 0.5 dB per step, not calibrated
# in dBm) or "default"; see wfb-radio.sh for error correction and radio coding.

HERE="$(cd "$(dirname "$0")" && pwd)"
if [ $# -gt 0 ] && [[ "$1" != --* ]]; then
    p=$1
    shift
    exec "$HERE/wfb-radio.sh" --power "$p" "$@"
fi
exec "$HERE/wfb-radio.sh" "$@"

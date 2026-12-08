#!/bin/bash
# Show or change the wfb-ng link settings: channel, transmit power, error correction and radio coding.
#
#   radio/wfb-radio.sh                                     # show this machine's settings
#   radio/wfb-radio.sh --hosts drifter2,drifter3           # show the buoys'
#   radio/wfb-radio.sh --profile robust --hosts drifter3   # set a profile on a buoy (over ssh)
#   radio/wfb-radio.sh --power 30 --hosts drifter3         # transmit power
#   radio/wfb-radio.sh --channel 6 --hosts drifter3        # channel (then the laptop's too: both ends must match)
#   sudo radio/wfb-radio.sh --power 30                     # this machine (the laptop: power only matters on buoys)
#
# Profiles (what a buoy transmits with; wfb_rx learns the FEC from the stream):
#   robust    FEC 100/200 (~4 s blocks: rides through ~2 s dropouts), MCS 0, STBC, LDPC, FEC 20 ms apart (default)
#   balanced  FEC 50/100  (~2 s blocks: ~1 s dropouts), MCS 0, STBC, LDPC, FEC 20 ms apart
#   fast      FEC 8/12    (~0.3 s blocks: ~0.1 s), MCS 1, no STBC/LDPC: wfb-ng's low-latency defaults
# (block lengths at stream_tx's 40 ms packets; a block rides through a dropout of up to about half its
# length when its n-k recovery packets are spread over that half: --fec-delay ~ k x 40 ms / (2 (n-k)))
# Or set them one by one: --fec K/N (1 <= K <= N < 256), --fec-delay US, --mcs 0-7, --stbc 0|1, --ldpc 0|1.
# The cost is latency: wfb_tx holds new audio while it paces out recovery packets (robust: up to ~2 s
# once per block, median ~0.15 s), and wfb_rx holds packets while it repairs a block (up to ~2 s more).
# --power is the driver's raw index 1-63 (63 = max, ~0.5 dB/step, not calibrated in dBm) or "default".
# --channel: 2.4 GHz 1-11, or 5 GHz 36-48 (UNII-1) / 149-165 (UNII-3); no radar (DFS) channels. Both
# ends must use the same one: set the buoy over ssh first (the radio link is one-way), then the laptop.
#
# Saved in /etc/default/drifter-wfb and applied at once: channel and power with wfb-setup.sh, FEC and coding through
# wfb_tx_cmd on the running wfb_tx; a new --fec-delay restarts wfb-tx (a ~1 s gap). Stay within FCC limits.

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
CONF=/etc/default/drifter-wfb
HOSTS="" ARGS=() SET=()
need() { [ $# -ge 2 ] || { echo "$1 needs a value" >&2; exit 1; }; }
while [ $# -gt 0 ]; do
    case "$1" in
        --hosts) need "$@"; HOSTS="$2"; shift 2 ;;
        --channel|--power|--profile|--fec|--fec-delay|--mcs|--stbc|--ldpc) need "$@"; ARGS+=("$1" "$2"); SET+=("$1=$2"); shift 2 ;;
        -h|--help) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option $1 (see --help)" >&2; exit 1 ;;
    esac
done

if [ -n "$HOSTS" ]; then
    rc=0
    IFS=, read -ra hosts <<< "$HOSTS"
    for h in "${hosts[@]}"; do
        target="$h"
        # bare names without a ~/.ssh/config entry are reached over mDNS, as in push.sh
        if [[ "$h" != *@* && "$h" != *.* ]] && [ "$(ssh -G "$h" 2>/dev/null | awk '$1 == "hostname" { print $2 }')" == "$h" ]; then
            target="$h.local"
        fi
        [[ "$target" == *@* ]] || target="admin@$target"
        if out=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$target" "sudo -n /home/admin/drifter/wfb-radio.sh ${ARGS[*]:-}" 2>&1); then
            echo "$h: $out"
        else
            echo "$h: failed: $out"
            rc=1
        fi
    done
    exit $rc
fi

[ -f "$CONF" ] && . "$CONF"
K=${WFB_FEC_K:-100} N=${WFB_FEC_N:-200} DELAY=${WFB_FEC_DELAY_US:-20000}
MCS=${WFB_MCS:-0} STBC=${WFB_STBC:-1} LDPC=${WFB_LDPC:-1} POWER=${WFB_TXPOWER_INDEX:-20} CH=${WFB_CHANNEL:-165}
CHANNELS="1 2 3 4 5 6 7 8 9 10 11 36 40 44 48 149 153 157 161 165"  # US, no radar detection needed
CTL=${WFB_CONTROL_PORT:-8000}
IW=$(command -v iw || echo /usr/sbin/iw)  # /usr/sbin is not on a normal user's PATH on the Pi
tx_running() { systemctl is-active --quiet wfb-tx 2>/dev/null && command -v wfb_tx_cmd >/dev/null; }

show() {
    local live="" now="" nowch="" info fec radio
    for dev in /sys/class/net/*; do
        if [ "$(basename "$(readlink -f "$dev/device/driver" 2>/dev/null)" 2>/dev/null)" = "rtl88xxau_wfb" ]; then
            info=$("$IW" dev "$(basename "$dev")" info)
            # the driver reports a forced power index as negative "dBm"
            now=$(echo "$info" | awk '/txpower/ { if ($2 < 0) printf "%d", -$2; else print "default" }')
            nowch=$(echo "$info" | awk '$1 == "channel" { print $2 }')
        fi
    done
    echo -n "channel $CH${nowch:+ (now $nowch)}; power $POWER${now:+ (now $now)}; FEC $K/$N, delay ${DELAY} us; MCS $MCS, STBC $STBC, LDPC $LDPC"
    if tx_running && fec=$(wfb_tx_cmd "$CTL" get_fec 2>/dev/null) && radio=$(wfb_tx_cmd "$CTL" get_radio 2>/dev/null); then
        live="FEC $(echo "$fec" | sed -n 's/^k=//p')/$(echo "$fec" | sed -n 's/^n=//p'), MCS $(echo "$radio" | sed -n 's/^mcs_index=//p'), STBC $(echo "$radio" | sed -n 's/^stbc=//p'), LDPC $(echo "$radio" | sed -n 's/^ldpc=//p')"
        echo " (wfb_tx now: $live)"
    elif systemctl is-active --quiet wfb-tx 2>/dev/null; then
        echo " (wfb_tx running without its control port: restart wfb-tx to apply)"
    else
        echo
    fi
}

if [ ${#SET[@]} -eq 0 ]; then
    show
    exit 0
fi
new_power=$POWER new_delay=$DELAY new_ch=$CH
old_coding="$K/$N/$MCS/$STBC/$LDPC"
for kv in "${SET[@]}"; do
    opt=${kv%%=*} v=${kv#*=}
    case "$opt" in
        --profile)
            case "$v" in
                robust)   K=100 N=200 new_delay=20000 MCS=0 STBC=1 LDPC=1 ;;
                balanced) K=50  N=100 new_delay=20000 MCS=0 STBC=1 LDPC=1 ;;
                fast)     K=8   N=12  new_delay=0    MCS=1 STBC=0 LDPC=0 ;;
                *) echo "profile must be robust, balanced or fast" >&2; exit 1 ;;
            esac ;;
        --fec)
            [[ "$v" =~ ^([0-9]+)/([0-9]+)$ ]] && K=${BASH_REMATCH[1]} N=${BASH_REMATCH[2]} &&
                [ "$K" -ge 1 ] && [ "$K" -le "$N" ] && [ "$N" -lt 256 ] ||
                { echo "--fec must be K/N with 1 <= K <= N < 256" >&2; exit 1; } ;;
        --fec-delay) [[ "$v" =~ ^[0-9]+$ ]] || { echo "--fec-delay is microseconds" >&2; exit 1; }; new_delay=$v ;;
        --mcs) [[ "$v" =~ ^[0-7]$ ]] || { echo "--mcs must be 0-7" >&2; exit 1; }; MCS=$v ;;
        --stbc) [[ "$v" =~ ^[01]$ ]] || { echo "--stbc must be 0 or 1" >&2; exit 1; }; STBC=$v ;;
        --ldpc) [[ "$v" =~ ^[01]$ ]] || { echo "--ldpc must be 0 or 1" >&2; exit 1; }; LDPC=$v ;;
        --channel)
            [[ " $CHANNELS " == *" $v "* ]] ||
                { echo "--channel must be one of: $CHANNELS (2.4 GHz 1-11; 5 GHz 36-48, 149-165)" >&2; exit 1; }
            new_ch=$v ;;
        --power)
            [ "$v" = "default" ] || { [[ "$v" =~ ^[0-9]+$ ]] && [ "$v" -ge 1 ] && [ "$v" -le 63 ]; } ||
                { echo "--power must be 1-63 or 'default'" >&2; exit 1; }
            new_power=$v ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0 ${ARGS[*]}" >&2; exit 1; }

setconf() {  # KEY VALUE: replace the setting (keeping its comment) or append it
    if grep -q "^$1=" "$CONF" 2>/dev/null; then
        sed -i "s|^$1=[^ #]*|$1=$2|" "$CONF"
    else
        echo "$1=$2" >> "$CONF"
    fi
}
for kv in WFB_FEC_K=$K WFB_FEC_N=$N WFB_FEC_DELAY_US=$new_delay WFB_MCS=$MCS WFB_STBC=$STBC WFB_LDPC=$LDPC WFB_TXPOWER_INDEX=$new_power WFB_CHANNEL=$new_ch; do
    setconf "${kv%%=*}" "${kv#*=}"
done
if [ "$new_ch" != "$CH" ]; then  # the old comment names the old channel's frequency
    if [ "$new_ch" -le 14 ]; then mhz=$((2407 + 5 * new_ch)) b="2.4 GHz"; else mhz=$((5000 + 5 * new_ch)) b="5 GHz"; fi
    sed -i "s|^WFB_CHANNEL=.*|WFB_CHANNEL=$new_ch          # $mhz MHz ($b), set by wfb-radio.sh --channel; both ends must match|" "$CONF"
fi

if [ "$new_power" != "$POWER" ] || [ "$new_ch" != "$CH" ]; then
    if ! out=$("$HERE/wfb-setup.sh" 2>&1 >/dev/null); then
        echo "saved; the adapter could not be set now: $(echo "$out" | tail -n 1)" >&2
    fi
fi
POWER=$new_power CH=$new_ch
if systemctl is-active --quiet wfb-tx 2>/dev/null; then
    # only when they changed: a channel or power change needs nothing from wfb_tx, and wfb_tx_cmd can
    # time out just after a retune (seen on drifter3, 2026-11-06)
    if [ "$new_delay" != "$DELAY" ] || { [ "$K/$N/$MCS/$STBC/$LDPC" != "$old_coding" ] && ! tx_running; }; then
        systemctl restart wfb-tx  # fec_delay has no live command (and an old wfb_tx may lack -C)
        sleep 2
    elif [ "$K/$N/$MCS/$STBC/$LDPC" != "$old_coding" ]; then
        if ! { wfb_tx_cmd "$CTL" set_fec -k "$K" -n "$N" && wfb_tx_cmd "$CTL" set_radio -B 20 -M "$MCS" -S "$STBC" -L "$LDPC"; } > /dev/null 2>&1; then
            systemctl restart wfb-tx  # wfb_tx didn't answer: it reads the saved settings when it starts
            sleep 2
        fi
    fi
elif [ "$K/$N/$MCS" != "${WFB_FEC_K:-100}/${WFB_FEC_N:-200}/${WFB_MCS:-0}" ]; then
    echo "(saved; FEC and coding only matter on a transmitting buoy)" >&2
fi
DELAY=$new_delay
show

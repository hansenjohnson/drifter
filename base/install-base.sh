#!/bin/bash
# Set up the base station software on the base station Pi (run by push-base.sh, as the base user).
#
#   ~/drifter/install-base.sh
#
# - uv (in ~/.local/share/drifter-uv), then the tdoa package's venv in ~/drifter/python/.venv from
#   uv.lock, on the Pi's own python3, with the web app's extras and without the Qt GUI ones
# - base.env (kept if present, new settings added): radio ports, drifters to show, where to save the stream
# - an ssh key (~/.ssh/id_ed25519) for the web app to change the drifters' settings; push-base.sh
#   copies its public half back to the laptop, and push.sh installs it on each drifter
# - the hotspot (NetworkManager profile drifterbase-hotspot: network "drifterbase", a generated
#   password, 10.42.0.1), used by wifi-fallback.sh when no saved network is in range; its password is
#   printed below and shown on the web app's System configuration page (http://drifterbase.local/config)
# - drifterbase-wfb-rx.service (wfb_rx per radio port), drifterbase-web.service (tdoa-base: the web
#   app on port 80, which also receives and records the stream) and drifterbase-wifi.service
#   (wifi-fallback.sh), all enabled and restarted so they run the new code. drifterbase-web replaces
#   drifterbase-rx.service (tdoa-stream-rx), which is removed.
# - GPS (gps-setup.sh): gpsd and chrony for the Adafruit Ultimate GPS HAT, position and PPS time
# - the offline base maps for the web app's map page (map-setup.sh: a street map and NOAA's nautical
#   chart of MAP_RADIUS_MI around MAP_CENTER in base.env, downloaded once into ~/data/map; needs the
#   internet then, not afterwards; the chart takes 15-25 minutes the first time)
# The radio itself (driver, wfb-ng, monitor mode) comes from install-wfb.sh --boat (push-base.sh --provision).

set -euo pipefail
DIR="$HOME/drifter"
UV_VENV="$HOME/.local/share/drifter-uv"
cd "$DIR"

echo "== uv"
if [ ! -x "$UV_VENV/bin/uv" ]; then
    python3 -m venv "$UV_VENV"
    "$UV_VENV/bin/pip" install -q uv
fi
echo "  $("$UV_VENV/bin/uv" --version)"

echo "== tdoa package (python/.venv)"
# the Pi's python3 rather than .python-version's, so nothing is downloaded and Debian keeps it patched
(cd python && "$UV_VENV/bin/uv" sync -q --frozen --no-dev --extra base --python /usr/bin/python3)
python/.venv/bin/python -c "import tdoa.base.app, scipy; print('  ok, python', __import__('sys').version.split()[0])"

echo "== Settings"
if [ ! -f base.env ]; then
    cat > base.env <<EOF
# drifter base station settings (base/install-base.sh); restart the services after a change:
#   sudo systemctl restart drifterbase-wfb-rx drifterbase-web
# Read by systemd as well as bash: comments only on their own lines, no \$VARIABLES.
# The buoys' radio ports (their unit numbers) to receive:
WFB_RX_PORTS="1 2 3 4"
# Received audio, timing, stats.csv and status.jsonl:
STREAM_OUT=$HOME/data/stream
EOF
    echo "  wrote base.env"
else
    echo "  kept base.env"
fi
if ! grep -q '^MAP_CENTER=' base.env; then
    printf '%s\n' "# The map page's offline base map (map-setup.sh): centre (lat,lon) and radius in miles." \
        "# After a change: ~/drifter/map-setup.sh (downloads the new area), then restart drifterbase-web" \
        'MAP_CENTER="43.6591,-70.2568"' 'MAP_RADIUS_MI=15' >> base.env
    echo "  added MAP_CENTER, MAP_RADIUS_MI to base.env (Portland, Maine)"
fi
if ! grep -q '^BASE_UNITS=' base.env; then
    printf '%s\n' "# Drifters the web app shows even before they are heard (others appear once heard):" \
        'BASE_UNITS="1 2 3 4"' >> base.env
    echo "  added BASE_UNITS to base.env"
elif grep -qx 'BASE_UNITS="2 3"' base.env; then  # the old default, never changed: all four drifters now
    sed -i 's/^BASE_UNITS="2 3"$/BASE_UNITS="1 2 3 4"/' base.env
    echo "  BASE_UNITS in base.env: drifters 2 3 -> 1 2 3 4 (the new default)"
fi
. ./base.env
mkdir -p "$STREAM_OUT"
[ -r "$HOME/.config/drifter/wfb/gs.key" ] || echo "  warning: no ground key at ~/.config/drifter/wfb/gs.key; wfb_rx cannot decrypt" >&2

echo "== ssh key (for changing the drifters' settings)"
if [ ! -f "$HOME/.ssh/id_ed25519" ]; then
    install -d -m 700 "$HOME/.ssh"
    ssh-keygen -q -t ed25519 -N "" -C "drifterbase-web@$(hostname)" -f "$HOME/.ssh/id_ed25519"
    echo "  made ~/.ssh/id_ed25519"
else
    echo "  have ~/.ssh/id_ed25519"
fi

echo "== Hotspot (when no saved network is in range)"
WIFI_NM="$DIR/python/src/tdoa/base/wifi_nm.py"
if ! nmcli -t -f NAME con show | grep -qxF drifterbase-hotspot; then
    pw=$(python3 -c 'import secrets; a = "abcdefghjkmnpqrstuvwxyz23456789"
print("-".join("".join(secrets.choice(a) for _ in range(4)) for _ in range(3)))')
    printf '{"cmd": "hotspot", "ssid": "drifterbase", "psk": "%s"}' "$pw" | sudo python3 "$WIFI_NM"
    echo
fi
# the web app's name on the hotspot, for phones that don't look up .local names themselves
sudo install -d /etc/NetworkManager/dnsmasq-shared.d
echo "address=/$(hostname).local/10.42.0.1" | sudo tee /etc/NetworkManager/dnsmasq-shared.d/drifterbase.conf > /dev/null
echo '{"cmd": "list", "secrets": true}' | sudo python3 "$WIFI_NM" | python3 -c '
import json, sys
h = json.load(sys.stdin).get("hotspot") or {}
print("  network %s, password %s, then http://10.42.0.1/" % (h.get("ssid"), h.get("psk")))'

# GPS HAT: position and time (gpsd, chrony with PPS); a reboot loads the serial port and PPS
chmod +x gps-setup.sh
set +e
sudo ./gps-setup.sh
GPS_RC=$?
set -e
[ "$GPS_RC" -eq 0 ] || [ "$GPS_RC" -eq 10 ] || { echo "gps-setup.sh failed (exit $GPS_RC)" >&2; exit 1; }

# offline base map for the map page (only downloads what is missing; warns, never fails, without internet)
chmod +x map-setup.sh
./map-setup.sh

echo "== Services"
chmod +x wfb-rx.sh install-base.sh wifi-fallback.sh
if [ -f /etc/systemd/system/drifterbase-rx.service ]; then  # replaced by drifterbase-web (both use UDP 5600)
    sudo systemctl disable --now --quiet drifterbase-rx.service || true
    sudo rm -f /etc/systemd/system/drifterbase-rx.service
    echo "  removed drifterbase-rx (replaced by drifterbase-web)"
fi
SERVICES="drifterbase-wfb-rx.service drifterbase-web.service drifterbase-wifi.service"
sudo install -m 644 $SERVICES /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --quiet $SERVICES
sudo systemctl restart $SERVICES
sync
echo "Done: http://$(hostname).local/"
echo "Check with: systemctl status drifterbase-wfb-rx drifterbase-web drifterbase-wifi; journalctl -u drifterbase-wifi"
[ "$GPS_RC" -ne 10 ] || echo "Reboot to finish the GPS setup (or power off now to fit the GPS HAT): sudo reboot"

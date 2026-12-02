#!/bin/bash
# Set up the base station software on the base station Pi (run by push-base.sh, as the base user).
#
#   ~/drifter/install-base.sh
#
# - uv (in ~/.local/share/drifter-uv), then the tdoa package's venv in ~/drifter/python/.venv from
#   uv.lock, on the Pi's own python3 and without the Qt GUI extras
# - base.env (kept if present): radio ports to receive and where to save the stream
# - drifterbase-wfb-rx.service (wfb_rx per radio port) and drifterbase-rx.service (tdoa-stream-rx),
#   both enabled and restarted so they run the new code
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
(cd python && "$UV_VENV/bin/uv" sync -q --frozen --no-dev --python /usr/bin/python3)
python/.venv/bin/python -c "import tdoa.stream.rx, scipy; print('  ok, python', __import__('sys').version.split()[0])"

echo "== Settings"
if [ ! -f base.env ]; then
    cat > base.env <<EOF
# drifter base station settings (src/base/install-base.sh); restart the services after a change:
#   sudo systemctl restart drifterbase-wfb-rx drifterbase-rx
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
. ./base.env
mkdir -p "$STREAM_OUT"
[ -r "$HOME/.config/drifter/wfb/gs.key" ] || echo "  warning: no ground key at ~/.config/drifter/wfb/gs.key; wfb_rx cannot decrypt" >&2

echo "== Services"
chmod +x wfb-rx.sh install-base.sh
sudo install -m 644 drifterbase-wfb-rx.service drifterbase-rx.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --quiet drifterbase-wfb-rx.service drifterbase-rx.service
sudo systemctl restart drifterbase-wfb-rx.service drifterbase-rx.service
sync
echo "Done. Check with: systemctl status drifterbase-wfb-rx drifterbase-rx; journalctl -u drifterbase-rx -f"

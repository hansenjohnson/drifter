#!/bin/bash
# Push the base station software to the base station Pi (receives the buoys over wfb-ng).
#
#   ./push-base.sh                      # drifterbase@drifterbase.local
#   ./push-base.sh --provision          # first install the radio: driver, wfb-ng, monitor mode
#   ./push-base.sh user@host            # another base station
#
# Copies the tdoa package (python/) to ~/drifter/python and the radio scripts and services
# (src/wfb-*.sh, src/install-wfb.sh, src/base/) to ~/drifter, copies the ground key
# (~/.config/drifter/wfb/gs.key), writes a VERSION file (this repo's git commit), then runs
# install-base.sh there: the tdoa venv, base.env, and the drifterbase-wfb-rx and drifterbase-rx
# services (restarted so they run the new code). The base user needs passwordless sudo.

set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
GS_KEY="$HOME/.config/drifter/wfb/gs.key"   # ground key for the wfb-ng link (wfb_keygen)

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

PROVISION=0
DEST="drifterbase@drifterbase.local"
for arg in "$@"; do
    case "$arg" in
        --provision) PROVISION=1 ;;
        -h|--help) usage ;;
        -*) echo "Unknown option: $arg" >&2; usage 1 ;;
        *) DEST="$arg" ;;
    esac
done
SSH_OPTS=(-o ConnectTimeout=10 -o ServerAliveInterval=30)

VERSION="$(git -C "$REPO" rev-parse --short HEAD)$(git -C "$REPO" diff --quiet HEAD -- src python/src || echo -dirty)"
echo "== $DEST (version $VERSION)"
ssh "${SSH_OPTS[@]}" "$DEST" 'sudo -n true 2>/dev/null || { echo "sudo on $(hostname) needs a password; push-base.sh expects passwordless sudo" >&2; exit 1; }
mkdir -p ~/drifter/python'

rsync -a -e "ssh ${SSH_OPTS[*]}" \
    "$REPO"/src/{install-wfb.sh,wfb-setup.sh,wfb-rx.sh,wfb-radio.sh,wfb-power.sh} \
    "$REPO"/src/base/ "$DEST:drifter/"
rsync -a --delete -e "ssh ${SSH_OPTS[*]}" --exclude __pycache__ --exclude .venv \
    "$REPO"/python/{pyproject.toml,uv.lock,README.md,.python-version,src} "$DEST:drifter/python/"
echo "$VERSION" | ssh "${SSH_OPTS[@]}" "$DEST" 'cat > ~/drifter/VERSION'

if [ -f "$GS_KEY" ]; then
    ssh "${SSH_OPTS[@]}" "$DEST" 'install -d -m 700 ~/.config/drifter/wfb && install -m 600 /dev/stdin ~/.config/drifter/wfb/gs.key' < "$GS_KEY"
else
    echo "warning: no ground key at $GS_KEY; the base station cannot decrypt the buoys" >&2
fi

if [ "$PROVISION" -eq 1 ]; then
    echo "== Radio (install-wfb.sh --boat)"
    ssh "${SSH_OPTS[@]}" "$DEST" 'sudo -n bash ~/drifter/install-wfb.sh --boat'
fi

ssh "${SSH_OPTS[@]}" "$DEST" 'bash ~/drifter/install-base.sh'

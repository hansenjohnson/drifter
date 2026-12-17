#!/bin/bash
# Push the base station software to the base station Pi (receives the buoys over wfb-ng).
#
#   ./push-base.sh                      # drifterbase@drifterbase.local
#   ./push-base.sh --provision          # first install the radio: driver, wfb-ng, monitor mode
#   ./push-base.sh user@host            # another base station
#
# Copies the tdoa package (python/) to ~/drifter/python and the radio scripts, base station scripts
# and services (radio/, base/, base/systemd/; all in the one folder) to ~/drifter, copies the ground key
# (~/.config/drifter/wfb/gs.key), writes a VERSION file (this repo's git commit), then runs
# install-base.sh there: the tdoa venv, base.env, an ssh key, the hotspot, and the drifterbase-wfb-rx,
# drifterbase-web and drifterbase-wifi services (restarted to run the new code). The base user needs passwordless
# sudo. Finally it copies the base station's public ssh key to ~/.config/drifter/base.pub, which
# push.sh authorizes on each drifter so the web app can change their settings.

set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
GS_KEY="$HOME/.config/drifter/wfb/gs.key"   # ground key for the wfb-ng link (wfb_keygen)

usage() { sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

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

VERSION="$(git -C "$REPO" rev-parse --short HEAD)$(git -C "$REPO" diff --quiet HEAD -- radio base python/src || echo -dirty)"
echo "== $DEST (version $VERSION)"
ssh "${SSH_OPTS[@]}" "$DEST" 'sudo -n true 2>/dev/null || { echo "sudo on $(hostname) needs a password; push-base.sh expects passwordless sudo" >&2; exit 1; }
mkdir -p ~/drifter/python'

rsync -a -e "ssh ${SSH_OPTS[*]}" --exclude systemd/ --exclude README.md --exclude __pycache__ \
    "$REPO"/radio/{install-wfb.sh,wfb-setup.sh,wfb-rx.sh,wfb-radio.sh,wfb-power.sh} \
    "$REPO"/base/ "$REPO"/base/systemd/ "$DEST:drifter/"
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

BASE_PUB="$HOME/.config/drifter/base.pub"
mkdir -p "$(dirname "$BASE_PUB")"
# (an `a && b` list doesn't trip set -e, so check: a failed fetch must not be reported as saved)
if ssh "${SSH_OPTS[@]}" "$DEST" 'cat ~/.ssh/id_ed25519.pub' > "$BASE_PUB.tmp" && [ -s "$BASE_PUB.tmp" ]; then
    mv "$BASE_PUB.tmp" "$BASE_PUB"
    echo "Saved the base station's ssh key to $BASE_PUB: push.sh authorizes it on the drifters"
else
    rm -f "$BASE_PUB.tmp"
    echo "warning: could not fetch the base station's ssh key; $BASE_PUB is unchanged (run push-base.sh again)" >&2
    exit 1
fi

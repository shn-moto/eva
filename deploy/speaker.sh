#!/usr/bin/env bash
# Deploy an extra speaker (services/speaker) to a Linux box with aplay and passwordless sudo, from git -
# a commit that is on origin. Run from Git Bash in the repo root:
#
#   deploy/speaker.sh <ssh host> [alsa device] [ref]     # deploy/speaker.sh raspberrypi plughw:0,0
#
# -> /opt/eva-speaker + the systemd unit eva-speaker (:8086). Then add it on the admin page «Динамики».
set -euo pipefail
host=${1:?ssh host}
dev=${2:-}
ref=${3:-origin/main}
SSH=(ssh -o ConnectTimeout=10 -o BatchMode=yes "$host")
git fetch -q origin
sha=$(git rev-parse --verify "$ref^{commit}")
git branch -r --contains "$sha" | grep -q "origin/" || { echo "commit $sha is not on origin - push it first" >&2; exit 1; }

git archive "$sha" services/speaker | "${SSH[@]}" 'sudo mkdir -p /opt/eva-speaker && sudo tar -x -C /opt/eva-speaker --strip-components=2'
if [ -n "$dev" ]; then "${SSH[@]}" "echo SPEAKER_DEV=$dev | sudo tee /opt/eva-speaker/speaker.env >/dev/null"; fi
"${SSH[@]}" "echo $sha | sudo tee /opt/eva-speaker/DEPLOYED >/dev/null
sudo cp /opt/eva-speaker/eva-speaker.service /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable -q eva-speaker; sudo systemctl restart eva-speaker
for i in 1 2 3 4 5 6 7 8 9 10; do curl -sf localhost:8086/health && echo && exit 0; sleep 1; done
echo NOT up; sudo journalctl -u eva-speaker -n 15 --no-pager; exit 1"

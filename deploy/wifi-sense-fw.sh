#!/usr/bin/env bash
# The nodes' firmware (services/wifi-sense/esp32) to the hub: built from the working tree, which must be a commit
# on origin, then every node updates itself within a minute (it asks the hub every 30 s). Run from Git Bash:
#
#   deploy/wifi-sense-fw.sh           build all the boards, put them on the hub, set "fw" = VERSION
#   deploy/wifi-sense-fw.sh --build   build only
#   deploy/wifi-sense-fw.sh --node 10 the new firmware on node 10 alone first ("fw_try"); the rest stay where they are
#                                     until the plain run (2026-12-21: v10 brought BLE - tried on one node)
#
# VERSION in src/main.cpp must be raised first: a node updates only to a higher one.
set -euo pipefail
[ -f deploy/local.env ] && { set -a; . deploy/local.env; set +a; }
HOST=${HOST:?set HOST in deploy/local.env}
HUB_KEY=${HUB_KEY:?}; HUB_KEY=${HUB_KEY/#\~/$HOME}
PIO=${PIO:-$HOME/.platformio/penv/Scripts/pio.exe}
D=services/wifi-sense/esp32
git fetch -q origin
git diff --quiet HEAD -- "$D" || { echo "commit $D first" >&2; exit 1; }
git branch -r --contains HEAD | grep -q "origin/" || { echo "push first" >&2; exit 1; }
ver=$(sed -n 's/^static const int VERSION = \([0-9]*\);.*/\1/p' "$D/src/main.cpp")
"$PIO" run -d "$D" 2>&1 | grep -E "error|SUCCESS|FAILED" | tail -5
[ "${1:-}" = --build ] && exit 0
only=""
[ "${1:-}" = --node ] && only=${2:?node number}
SSH=(ssh -i "$HUB_KEY" -o ConnectTimeout=10 "$HOST")
"${SSH[@]}" 'mkdir -p ~/eva-data/wifi-sense/fw'
for e in heltec tft bare s3; do
    "${SSH[@]}" "cat > ~/eva-data/wifi-sense/fw/$e.bin.new && mv ~/eva-data/wifi-sense/fw/$e.bin.new ~/eva-data/wifi-sense/fw/$e.bin" < "$D/.pio/build/$e/firmware.bin"
done
# the version last: only now do the nodes look for the files
"${SSH[@]}" "python3 - <<'PY'
import json
p = '/home/eva/eva-data/wifi-sense/sense.json'
d = json.load(open(p))
if '$only':
    d.setdefault('fw_try', {})['$only'] = $ver
else:
    d['fw'] = $ver
    d.pop('fw_try', None)
json.dump(d, open(p, 'w'), indent=1)
PY"
echo "firmware v$ver on the hub for heltec, tft, bare, s3${only:+ - only node $only takes it}"

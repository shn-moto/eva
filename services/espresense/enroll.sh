#!/bin/bash
# Keep a node enrolling (ESPresense windows are 120 s) until a phone pairs, at most $3 minutes.
# Run on the hub: nohup services/espresense/enroll.sh kamorka "phone:ivan|Иван" 15 > enroll.log &  - then pair the phone with
# "ESPresense" in its Bluetooth settings. iOS says the pairing failed: the node drops the link once it has the key.
# The phone is recognised after the node restarts (it keeps the old address cached until then; 2026-12-21).
# usage: enroll.sh <room> <id|name> [minutes]
. ~/eva-data/mqtt/eva.env
room=$1; who=$2; id=${who%%|*}; end=$(( $(date +%s) + ${3:-15} * 60 ))
q() { docker exec eva-mqtt mosquitto_pub -h 127.0.0.1 -u "$MQTT_USER" -P "$MQTT_PASS" "$@"; }
while [ "$(date +%s)" -lt "$end" ]; do
  q -t "espresense/rooms/$room/enroll/set" -m "$who"
  echo "$(date +%T) enrolling $id on $room"
  if timeout 115 docker exec eva-mqtt mosquitto_sub -h 127.0.0.1 -u "$MQTT_USER" -P "$MQTT_PASS" -t "espresense/settings/#" -v | grep -m1 -F "\"$id\"" >/dev/null; then
    echo "$(date +%T) ENROLLED $id"; exit 0
  fi
done
q -t "espresense/rooms/$room/cancelEnroll/set" -m PRESS
echo "$(date +%T) gave up"

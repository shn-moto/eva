# BLE presence: the family's phones in rooms (2026-12-21)

Ready-made parts, nothing of ours on the nodes: **ESPresense** (firmware for ESP32 nodes, v5.0.1) reports every BLE
device it hears to MQTT; **ESPresense-companion** puts the tracked ones on the home's plan. Only phones enrolled by their
IRK (paired once with a node) are tracked: an iPhone changes its BLE address every ~15 minutes, the IRK resolves it.

| part | where | deploy |
|---|---|---|
| broker `eva-mqtt` (mosquitto 2, :1883, no anonymous) | hub `~/eva-data/mqtt` (`eva.env` 600: the one user) | `deploy/linux.sh mqtt` |
| `eva-espresense` companion 2.6.8, page :8267 | hub `~/eva-data/espresense/espresense/config.yaml` (600) | `services/espresense/make_config.py` on the hub, then `deploy/linux.sh espresense` |
| nodes (ESP32-S3 / ESP32) | the rooms; settings on the node (`/wifi/main`) | by cable, see below |

`make_config.py` takes the rooms from the Wi-Fi sensing scan (`wifi-sense/flat/home.json`), node places from its plan
markers (`espresense/nodes.json`: ESPresense room name -> plan item or [x, y], z).

## A new node

1. Cable: `esptool --chip esp32s3 -p COMx --before usb_reset erase_flash`, then `write_flash 0x0 esp32s3-cdc.factory.bin`
   (the release asset; check its sha256 against the release). Over the air from the old wifi-sense firmware it did NOT
   take (its HTTPUpdate kept the old app; the node looped on "update").
2. Wi-Fi: the user, by USB with https://web.esphome.io (Improv) - the node's own access point is dropped by an iPhone
   (no internet there). A wrong password stays stored and makes the page hang ("Provisioning") on every connect: erase
   only the settings, `erase_region 0x3F1000 0xF000`.
3. Room and broker by HTTP: `POST http://<node>/wifi/main` form `room`, `mqtt_host`, `mqtt_user`, `mqtt_pass`
   (from `eva.env`, on the hub), then `POST /restart`. Add it to `nodes.json`, make the config, restart the companion.

## A phone

`services/espresense/enroll.sh <room> "phone:<who>|<Name>"` on the hub, the phone pairs with «ESPresense»; then restart
the node (`POST /restart`).

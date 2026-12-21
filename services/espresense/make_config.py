#!/usr/bin/env python3
"""ESPresense-companion's config.yaml from the home's own files, on the hub (stdlib only; JSON is YAML):

    python3 make_config.py            -> ~/eva-data/espresense/espresense/config.yaml (600), then
    docker restart eva-espresense

Reads (none of them in git - the household's plan and addresses):
    ~/eva-data/wifi-sense/flat/home.json   the rooms, metres, y down (wifi-sense: made from a scan)
    ~/eva-data/wifi-sense/plan.json        markers on the plan: "items" [{"id", "x", "y"}] in parts of the plan
    ~/eva-data/espresense/nodes.json       {"<the node's room name in ESPresense>": {"item": "n10" | "at": [x, y], "z": 1.0}}
    ~/eva-data/mqtt/eva.env                MQTT_USER / MQTT_PASS (deploy/linux.sh mqtt)

Only the family's phones are tracked: devices by IRK (paired once with a node), nothing else is named."""
import json
import os

HOME = os.path.expanduser("~/eva-data")
OUT = os.path.join(HOME, "espresense", "espresense", "config.yaml")


def load(p):
    with open(os.path.join(HOME, p), encoding="utf-8") as f:
        return json.load(f)


def env(p):
    out = {}
    with open(os.path.join(HOME, p), encoding="utf-8") as f:
        for s in f:
            if "=" in s:
                k, v = s.strip().split("=", 1)
                out[k] = v
    return out


def main():
    home, plan, nodes, mq = load("wifi-sense/flat/home.json"), load("wifi-sense/plan.json"), load("espresense/nodes.json"), env("mqtt/eva.env")
    w, h = home["size"]
    items = {i["id"]: i for i in plan.get("items", [])}
    rooms = [{"name": r["name"], "points": [[round(x, 3), round(y, 3)] for x, y in r["poly"]]} for r in home["rooms"]]
    out_nodes = []
    for name, n in nodes.items():
        if "at" in n:
            x, y = n["at"]
        else:
            it = items[n["item"]]
            x, y = it["x"] * w, it["y"] * h
        out_nodes.append({"name": name, "point": [round(x, 2), round(y, 2), float(n.get("z", 1.0))], "floors": ["home"]})
    cfg = {
        "mqtt": {"host": "127.0.0.1", "port": 1883, "ssl": False, "username": mq["MQTT_USER"], "password": mq["MQTT_PASS"],
                 "discovery_topic": "homeassistant"},
        # the plan's y grows downwards (an image), as the scan was drawn
        "map": {"flip_x": False, "flip_y": False, "wall_thickness": 0.1},
        "timeout": 30,
        "away_timeout": 120,
        "device_retention": "1d",          # the nodes send only "phone:" and "node:" ids (their "include"), nothing else is kept
        "optimization": {"enabled": False},
        "locators": {"nadaraya_watson": {"enabled": True, "floors": ["home"], "bandwidth": 0.5, "kernel": "gaussian"},
                     "nearest_node": {"enabled": True, "max_distance": 10}},
        "floors": [{"id": "home", "name": "Квартира", "bounds": [[0, 0, 0], [w, h, home.get("height", 2.6)]], "rooms": rooms}],
        "nodes": out_nodes,
        "devices": [{"id": "irk:*"}, {"id": "phone:*"}],          # phone:<who> = an IRK enrolled under that name
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    fd = os.open(OUT + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(OUT + ".tmp", OUT)
    print(f"{OUT}: {len(rooms)} rooms, nodes {', '.join(n['name'] for n in out_nodes)}")


if __name__ == "__main__":
    main()

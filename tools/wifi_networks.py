"""The home's Wi-Fi networks from .env (pairs SSID=..., PSWD=..., one after the other) to the sensors' hub service,
where a sensor's network is chosen on the admin page («Датчики» - «Wi-Fi»). Nothing but the names is printed.

    python tools/wifi_networks.py [--dry] [.env] [http://<hub>:8908]"""
import json
import re
import sys
import urllib.error
import urllib.request

args = [a for a in sys.argv[1:] if a != "--dry"]
env, hub = (args + [".env", ""])[:1][0], args[1] if len(args) > 1 else ""
if not hub and "--dry" not in sys.argv:
    sys.exit("the hub's admin address: http://<hub>:8908")
pairs, ssid = [], None
for line in open(env, encoding="utf-8"):
    m = re.match(r"\s*(?:export )?(SSID|PSWD)\s*[=:]\s*(.*?)\s*$", line)
    if not m:
        continue
    v = m.group(2).strip("\"'")
    if m.group(1) == "SSID":
        ssid = v
    elif ssid:
        pairs.append((ssid, v))
        ssid = None
for s, p in pairs:
    if "--dry" in sys.argv:
        print("found:", s, "- with a password" if p else "- no password")
        continue
    req = urllib.request.Request(hub + "/api/sense/networks", json.dumps({"ssid": s, "pass": p}).encode(), {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
        print("saved:", s)
    except urllib.error.HTTPError as e:
        print("not saved:", s, json.loads(e.read()).get("detail", e.code))

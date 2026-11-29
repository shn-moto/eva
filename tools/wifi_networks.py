"""The home's Wi-Fi networks from .env to the sensors' hub service, where a sensor's network is chosen on the admin
page («Датчики» - «Wi-Fi»). Nothing but the names is printed. Two ways to write them in .env:

    SSID=name / PSWD=password, one after the other
    #<word> wifi  and the password alone on the next line: its networks are named here,  --section <word> <ssid> [<ssid>...]

    python tools/wifi_networks.py [--dry] <.env> <http://<hub>:8908> [--section <word> <ssid>...]"""
import json
import re
import sys
import urllib.error
import urllib.request

args, sections = [], {}
it = [a for a in sys.argv[1:] if a != "--dry"]
while it and it[0] != "--section":
    args.append(it.pop(0))
while it:
    it.pop(0)
    word = it.pop(0).lower()
    while it and it[0] != "--section":
        sections.setdefault(word, []).append(it.pop(0))
if len(args) < 2:
    sys.exit(__doc__)
pairs, ssid, section = [], None, None
for line in open(args[0], encoding="utf-8"):
    s = line.strip()
    m = re.match(r"(?:export )?(SSID|PSWD)\s*[=:]\s*(.*)$", s)
    head = re.match(r"#\s*(\w+)\s+wifi\b", s, re.I)
    if head:
        section = head.group(1).lower()
    elif m:
        v = m.group(2).strip("\"'")
        if m.group(1) == "SSID":
            ssid = v
        elif ssid:
            pairs.append((ssid, v))
            ssid = None
    elif s and section in sections and not s.startswith("#"):
        pairs += [(n, s.strip("\"'")) for n in sections[section]]
        section = None
for s, p in pairs:
    if "--dry" in sys.argv:
        print("found:", s, "- with a password" if p else "- no password")
        continue
    req = urllib.request.Request(args[1] + "/api/sense/networks", json.dumps({"ssid": s, "pass": p}).encode(), {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
        print("saved:", s)
    except urllib.error.HTTPError as e:
        print("not saved:", s, json.loads(e.read()).get("detail", e.code))

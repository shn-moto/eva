"""Whose phone is at home: the family's own phones only, each introduced by its owner (the page /phone opened on it).

A sleeping iPhone answers no ping, but its Wi-Fi chip answers ARP (2026-11-29: one was awake 1 time of 16 and answered
every ARP), so ARP is the question; behind the repeater everybody has the repeater's MAC - there the address alone names
the phone, an awake one also has the port only an Apple phone opens. Gone = nobody answered for GONE seconds: a phone
behind the repeater is silent for minutes at a time.

    DATA/phones.json       {"<name>": {"ips": {ip: last}, "macs": [mac, ...], "last": t, "home": bool, "since": t}}
    DATA/phones-log.jsonl  {"t", "name", "what": "came" | "gone"}"""
import fcntl
import json
import os
import socket
import struct
import threading
import time

DATA = os.environ.get("SENSE_DATA", "/data")
FILE, LOG = os.path.join(DATA, "phones.json"), os.path.join(DATA, "phones-log.jsonl")
EVERY, GONE = 10.0, 900.0
OLD = 14 * 86400                                  # s: an address not answering so long is another one's by now
PORT = 62078
LOCK = threading.Lock()
STATE = {"error": None, "gap": {}}
SHARED = set()                                    # MACs that speak for several addresses: a repeater's


def load():
    try:
        with open(FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


P = load()


def save():
    with open(FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(P, f, ensure_ascii=False, indent=1)
    os.replace(FILE + ".tmp", FILE)


def event(name, what, now):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": round(now), "name": name, "what": what}, ensure_ascii=False) + "\n")
    print(f"phone {name}: {what}", flush=True)


def log_tail(n=40):
    try:
        with open(LOG, encoding="utf-8") as f:
            return [json.loads(x) for x in f.readlines()[-n:]][::-1]
    except (OSError, ValueError):
        return []


def card():
    """-> (name, mac, ip) of the home network's card."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("192.168.1.1", 9))
    ip = s.getsockname()[0]
    for _, n in socket.if_nameindex():
        q = struct.pack("256s", n.encode()[:15])
        try:
            if socket.inet_ntoa(fcntl.ioctl(s, 0x8915, q)[20:24]) == ip:
                return n, fcntl.ioctl(s, 0x8927, q)[18:24], ip
        except OSError:
            pass
    raise OSError("no card with " + ip)


def arp(ips, wait=3.0):
    """-> {ip: mac} of those who answered."""
    name, mac, me = card()
    got, end, sent = {}, time.time() + wait, 0.0
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806)) as s:
        s.bind((name, 0))
        s.settimeout(.2)
        while time.time() < end and len(got) < len(ips):
            if time.time() - sent > 1:
                sent = time.time()
                for ip in ips:
                    if ip not in got:
                        s.send(b"\xff" * 6 + mac + struct.pack(">HHHBBH", 0x0806, 1, 0x0800, 6, 4, 1) + mac +
                               socket.inet_aton(me) + bytes(6) + socket.inet_aton(ip))
            try:
                d = s.recv(128)
            except OSError:
                continue
            if len(d) >= 42 and d[20:22] == bytes([0, 2]):
                ip = socket.inet_ntoa(d[28:32])
                if ip in ips:
                    got[ip] = d[22:28].hex(":")
    return got


def awake(ip):
    try:
        with socket.create_connection((ip, PORT), 1.5):
            return True
    except OSError:
        return False


def near():
    """The neighbours the kernel knows; those MACs of theirs that stand for several addresses go to SHARED."""
    with open("/proc/net/arp", encoding="ascii") as f:
        rows = [x.split() for x in f.readlines()[1:]]
    rows = [(x[0], x[3].lower()) for x in rows if x[0].startswith("192.168.") and x[3] != "00:00:00:00:00:00"]
    count = {}
    for _, m in rows:
        count[m] = count.get(m, 0) + 1
    SHARED.update(m for m, n in count.items() if n >= 2)
    return rows


def seen(name, ip, now):
    """(LOCK held) The phone has shown itself."""
    p = P[name]
    if p["last"] and p["home"]:
        STATE["gap"][name] = max(STATE["gap"].get(name, 0), now - p["last"])
    p["ips"][ip] = p["last"] = round(now)
    if not p["home"]:
        p["home"], p["since"] = True, round(now)
        event(name, "came", now)
        save()


def hello(name, ip):
    """The phone itself said whose it is."""
    now = time.time()
    near()
    try:
        mac = arp([ip], 2).get(ip)
    except OSError:
        mac = None
    mac = None if mac in SHARED else mac
    with LOCK:
        for q in P.values():
            q["ips"].pop(ip, None)
            if mac in q["macs"]:
                q["macs"].remove(mac)
        p = P[name]
        if mac:
            p["macs"] = (p["macs"] + [mac])[-8:]
        seen(name, ip, now)
        save()
    return {"name": name, "direct": bool(mac)}


def look():
    rows = near()
    with LOCK:
        phones = [(n, list(p["ips"]), list(p["macs"])) for n, p in P.items()]
    # a direct phone may have got another address: where its MAC lives now
    mine = {m for _, _, macs in phones for m in macs}
    want = {ip for _, ips, _ in phones for ip in ips} | {ip for ip, m in rows if m in mine}
    got = arp(sorted(want)) if want else {}
    now = time.time()
    for n, ips, macs in phones:
        hit = next((ip for ip, m in got.items() if m in macs), None) or next((ip for ip in ips if got.get(ip) in SHARED), None)
        if not hit:                                # awake, its ARP lost on the way
            hit = next((ip for ip in ips if (ip not in got or got[ip] in SHARED) and awake(ip)), None)
        new = None
        if not hit:                                # introduced behind the repeater, now on the router itself: its own MAC
            hit = next((ip for ip in ips if ip in got and got[ip] not in mine and got[ip] not in SHARED and awake(ip)), None)
            new = got[hit] if hit else None
        with LOCK:
            p = P[n]
            if new:
                p["macs"] = (p["macs"] + [new])[-8:]
            if hit:
                seen(n, hit, now)
            elif p["home"] and now - p["last"] > GONE:
                p["home"], p["since"] = False, p["last"]
                event(n, "gone", p["last"])
                save()
            for ip in [i for i, t in p["ips"].items() if now - t > OLD]:
                del p["ips"][ip]


def watch():
    n = 0
    while True:
        t0 = time.time()
        try:
            look()
            STATE["error"] = None
        except Exception as e:
            STATE["error"] = str(e)[:150]
        n += 1
        if n % 30 == 0 and P:
            with LOCK:
                save()
        time.sleep(max(1, EVERY - (time.time() - t0)))


def view():
    now = time.time()
    with LOCK:
        out = [{"name": n, "home": p["home"], "since": p["since"], "known": bool(p["ips"] or p["macs"]),
                "ago": round(now - p["last"]) if p["last"] else None, "gap": round(STATE["gap"].get(n, 0))} for n, p in P.items()]
    return {"t": now, "phones": out, "log": log_tail(), "error": STATE["error"]}


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ева — чей телефон</title><style>body{font:20px/1.4 -apple-system,sans-serif;margin:0 auto;padding:32px 20px;background:#f4f5f7;color:#222;max-width:520px}
button{display:block;width:100%;font:inherit;padding:18px;margin:12px 0;border:0;border-radius:14px;background:#2f6fd0;color:#fff}
p{color:#666;font-size:16px}#r{font-size:22px;color:#222}</style><h2>Чей это телефон?</h2><div id="b"></div><p id="r"></p>
<p>Ева будет знать, дома ли этот телефон. Запоминаются только время появления и ухода.</p><script>
const names=__NAMES__,b=document.getElementById("b"),r=document.getElementById("r");
for(const n of names){const e=document.createElement("button");e.textContent=n;e.onclick=async()=>{r.textContent="…";
try{const q=await fetch("/phone/hi",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:n})});
r.textContent=q.ok?"Готово: "+n+". Страницу можно закрыть.":"Не получилось: "+q.status}catch(x){r.textContent="Не получилось: "+x}};b.append(e)}
</script></html>"""

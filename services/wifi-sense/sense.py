#!/usr/bin/env python3
"""Wi-Fi sensing on the hub: the nodes' measurements in (UDP :8916 from the ESP32 nodes, esp32/src/main.cpp, stations of
the home Wi-Fi), recordings out; a camera of the eyes as the teacher while a recording asks for it.

    GET  /health                        frames a second, the nodes, the recording going on
    GET/POST /switch {"mode": on | away | off}   sensing on, only while no family phone is at home, off (admin «Датчики»);
                                        off - no pings, no rooms, the nodes stop sending
    GET  /node/hello, /node/firmware/<board>.bin     for the nodes: their number and settings, the new firmware
    GET  /nodes; POST /nodes {"mac", "name"?, "cmd"? wifi | restart | scan, "ssid"?}   the nodes as they are; a name; its
                                        setup page; what it hears of the saved networks; the network it joins
    GET/POST /networks {"ssid", "pass" | "remove": true}   the home's networks; a password goes in, never out
    GET  /links                         every link: rate, level, motion now (the bend against its quiet floor)
    POST /record {"label", "seconds", "delay"?, "teach"?, "camera"?, "place"?, "path"? [[s, x, y], ...]}   -> DATA/<label>-<time>.npz
                                        (+ poses with teach; place: the person stays at that spot of the plan)
    GET  /teach; POST /teach/start {"x", "y", "alone"}, /teach/cancel, /teach/delete {"file"}   a point of the plan taught by
                                        the person standing on it (the tablet page): till he has moved enough
    POST /stop                          ends the recording, what was got is kept
    GET  /recordings                    the files (+ which have poses)
    GET/POST /plan                      the home's plan (position.py; POST with the rev it was read at)
    GET  /home                          the home's clean model (DATA/flat/home.json, metres, made from a scan)
    POST /train                         read the taught points again (where in a room; the rooms are not taught, rooms.py)
    GET  /zero                          every link's zero: the night's or the calmest of the last hour, and how far off it is
    GET  /trail?seconds=600             the last minutes: the links' numbers, the rooms' words, how far off every link was
    GET  /net                           the home network's journal (netwatch.py: the router hangs, the hub writes it down)
    GET  /phones; /phone; POST /phone/hi {"name"}   the family's phones at home (phones.py); the page a phone says whose it is
    GET  /position?truth=1              where the person is now; truth: the camera's word next to it
    GET  /hr; /hr/data?hours=12; /hr/page; POST /hr/conf {"nodes", "mac"?}   a BLE heart-rate strap held by a node
                                        (hr.py): now, the beats of the last hours, the night's page; which nodes look

A recording: "<tx>><rx>/t", "/rssi", "/amp" (as csi_record.py), and with teach "pose/t", "pose/kp" (people x 17 x
(x, y, score), in parts of the frame). Times are this machine's clock. No frame of the camera is ever stored.

DATA/sense.json (not in git: the home's addresses):  {"ping": ["<ip behind a router>" | "<ip>@<rate>", ...], "ping_rate": 25,
    "transmitters": {"6": {"mac": "aa:bb:...", "name": "router"}, ...}, "fw": 5, "fw_try": {"10": 6}}
- a router's frames carry the channel only when it sends something: devices behind it, and every node itself, are
pinged all the time. Numbers 1-5 and 10-31 are the nodes' (nodes.json, by MAC, in the order they came), 6-9 the
home's routers. DATA/fw/<board>.bin + sense.json "fw": the firmware the nodes update themselves to; "fw_try" {node: version}: a new
one tried on that node alone first (deploy/wifi-sense-fw.sh --node N) - the others stay on "fw".
The poses: RTMPose (Apache 2.0) by rtmlib, its weights are fetched once into DATA/models."""
import asyncio
import collections
import glob
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.request

import numpy as np
from fastapi import FastAPI, HTTPException, Request

import hr
import netwatch
import phones
import position
import rooms

DATA = os.environ.get("SENSE_DATA", "/data")
EYES = os.environ.get("EYES_URL", "http://127.0.0.1:8913")
app = FastAPI()
LOCK = threading.Lock()
STATE = {"error": None, "frames": 0, "rate": 0, "since": time.time()}
LINKS = {}                                        # "tx>rx" -> live state
REC = {"on": False}

# Sensing on / off (the user, 2026-12-05: a button on «Датчики»). Off: measurements dropped, no pings of the
# plugs and routers, no rooms; the nodes are told by their hello (firmware v9) to stop their ESP-NOW beacons
# and measurements - the 2.4 GHz air is free again. The phones and the network journal go on (cheap, separate).
# Modes (the user, same evening): "on", "off", "away" - on only while none of the family's phones is at home
# (phones.py): the home empty, motion in it is news. ON["on"] is what the mode means now.
SWITCH = os.path.join(DATA, "switch.json")
MODES = ("on", "away", "off")


def _switch_load():
    try:
        with open(SWITCH, encoding="utf-8") as f:
            d = json.load(f)
        mode = d.get("mode") if d.get("mode") in MODES else ("on" if d.get("on", True) else "off")
    except (OSError, ValueError):
        mode = "on"
    return {"mode": mode, "on": mode != "off", "since": time.time(), "home": []}


ON = _switch_load()


def at_home():
    """The family's phones at home now (names); only phones introduced on /phone count."""
    with phones.LOCK:
        return sorted(n for n, p in phones.P.items() if p.get("home") and (p.get("ips") or p.get("macs")))


def _switch_apply(why=""):
    """Sensing as the mode says now. Never off under a recording or the tablet's teaching (they need it)."""
    home = at_home()
    on = ON["mode"] == "on" or (ON["mode"] == "away" and not home)
    ON["home"] = home
    if on == ON["on"] or (not on and (REC.get("busy") or TEACH["phase"] != "idle")):
        return
    ON.update(on=on, since=time.time())
    if not on:
        with LOCK:
            LINKS.clear()                          # back on, every link finds its floor anew (600 frames)
        POS["room"] = {}
        STATE["rate"] = 0                          # the receiver counts no frames while off: not the last rate for ever
    print(time.strftime("%H:%M:%S"), "sensing", "on" if on else "off", f"({ON['mode']}{why})", flush=True)


def switch_watch():
    """The mode "away" follows the phones; checked every 10 s."""
    while True:
        try:
            _switch_apply(", at home: " + ", ".join(ON["home"]) if ON["home"] else "")
        except Exception as e:
            print(time.strftime("%H:%M:%S"), "switch:", e, flush=True)
        time.sleep(10)


def conf():
    try:
        with open(os.path.join(DATA, "sense.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


NODES = {}                                        # id -> what the node said of itself, "seen"
NFILE = os.path.join(DATA, "nodes.json")          # mac -> {"id", "name", "board"}
HEAD = struct.Struct("<4sBBBBII")
REC_N = 57
RAW = 420                                         # frames of a link kept for its numbers (~10 s at 40/s)


def nodes_file():
    try:
        with open(NFILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def nodes_save(d):
    with open(NFILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(NFILE + ".tmp", NFILE)


class Live:
    """One link now: the bend of its channel's shape against the quietest it has been (the boards' measure)."""

    def __init__(self):
        self.b, self.motion, self.ratios = rooms.Bend(), 0.0, collections.deque(maxlen=60)
        self.seen = 0
        self.times, self.rssi = collections.deque(maxlen=200), -127.0
        # the normalised shapes of the last RAW frames, a ring of numpy arrays: a deque of (t, shape) was made
        # into arrays anew for every link ten times a second - half of the service's CPU (py-spy, 2026-12-05)
        self.rt, self.rv, self.rn = np.zeros(RAW), None, 0

    def add(self, t, rssi, a):
        a = a.astype(np.float32)
        m = a.mean()
        self.times.append(t)
        self.rssi = rssi if self.seen == 0 else self.rssi + .05 * (rssi - self.rssi)
        if m < 1:
            return
        x = a / m
        if self.rv is None:
            self.rv = np.zeros((RAW, len(x)), np.float32)
        k = self.rn % RAW
        self.rt[k], self.rv[k] = t, x
        self.rn += 1
        r = self.b.add(x)
        self.seen += 1
        if self.seen >= 600:                       # the floor is not found yet after a restart: everything looked a burst
            self.ratios.append((t, r))
            self.motion += .15 * (r - self.motion)

    def recent(self, span, now):
        """(times, shapes) of the frames of the last `span` s, in the order they came."""
        n = min(self.rn, RAW)
        if not n:
            return np.zeros(0), np.zeros((0, 0), np.float32)
        idx = np.arange(self.rn - n, self.rn) % RAW
        idx = idx[now - self.rt[idx] < span]
        return self.rt[idx], self.rv[idx]

    def numbers(self, now):
        r = [r for t, r in self.ratios if now - t < rooms.FLASH]
        t, v = self.recent(rooms.W, now)
        if len(t) < 8:
            return [np.nan] * 3
        return rooms.numbers(float(np.mean(r)) if len(r) >= 2 else 0, rooms.move(t, v, now - rooms.FAST, now), rooms.move(t, v, now - rooms.W, now))

    def shape(self, now):
        """The mean shape of the last second, None - too few frames."""
        _, v = self.recent(position.W, now)
        return v.mean(0) if len(v) >= position.MIN_FRAMES else None

    def view(self, now):
        n = sum(1 for t in self.times if now - t < 2)
        return {"rate": round(n / 2, 1), "rssi": round(float(self.rssi)), "bend": round(self.b.bend, 4),
                "motion": round(self.motion, 2), "age": round(now - self.times[-1], 1) if self.times else None}


def receiver():
    """The nodes' datagrams, for ever. The moment of a measurement: the arrival less its age in the packet."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    sock.bind(("0.0.0.0", 8916))
    last, n0 = time.time(), 0
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except OSError as e:
            STATE["error"] = str(e)
            time.sleep(1)
            continue
        if data[:4] == b"EVA?":                   # a node looks for the hub
            sock.sendto(b"EVA!", addr)
            continue
        if data[:4] == b"EVH1":                   # a heart-rate strap: whatever the sensing switch says
            try:
                hr.packet(data)
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "hr:", e, flush=True)
            continue
        if len(data) < HEAD.size or data[:4] != b"EVS5" or not ON["on"]:
            continue
        _, nid, ver, count, _, seq, us = HEAD.unpack_from(data)
        if len(data) < HEAD.size + count * REC_N:
            continue
        now = time.time()
        a = np.frombuffer(data, np.uint8, count * REC_N, HEAD.size).reshape(count, REC_N)
        age = (us - a[:, 2:6].copy().view("<u4")[:, 0].astype(np.int64)) % (1 << 32)
        with LOCK:
            n = NODES.setdefault(nid, {})
            if n.get("seq") is not None and seq > n["seq"]:
                n["lost"] = n.get("lost", 0) + (seq - n["seq"] - 1)
            n.update(seq=seq, seen=now, ver=ver, ip=addr[0])
            for k in range(count):
                t, key = now - float(age[k]) / 1e6, f"{int(a[k, 0])}>{nid}"
                rssi, amp = int(a[k, 1].view(np.int8)), a[k, 6:].copy()
                LINKS.setdefault(key, Live()).add(t, rssi, amp)
                if REC["on"]:
                    for lst, v in zip(REC["data"].setdefault(key, ([], [], [])), (t, rssi, amp)):
                        lst.append(v)
        STATE["frames"] += count
        if now - last >= 2:
            STATE.update(rate=round((STATE["frames"] - n0) / (now - last)), error=None)
            last, n0 = now, STATE["frames"]


def pinger():
    """Keeps the devices behind the routers answering: the routers' frames are what is measured."""
    procs, what = [], None
    while True:
        c = conf()
        with LOCK:
            mine = sorted(n["ip"] for n in NODES.values() if time.time() - n.get("seen", 0) < 60 and n.get("ip"))
        want = (tuple(c.get("ping", []) + mine) if ON["on"] else (), float(c.get("ping_rate", 25)))
        dead = any(p.poll() is not None for p in procs)
        if want != what or dead:
            for p in procs:
                p.terminate()
            procs = [subprocess.Popen(["ping", "-q", "-i", str(round(1 / max(float((ip + "@").split("@")[1] or want[1]), 1), 3)), ip.split("@")[0]],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for ip in want[0]]
            what = want
            if dead:
                time.sleep(10)
        time.sleep(5)


# ---- the teacher ----
_body = None


def body():
    global _body
    if _body is None:
        os.environ["TORCH_HOME"] = os.path.join(DATA, "models")
        from rtmlib import Body
        _body = Body(mode="lightweight", backend="onnxruntime", device="cpu")
    return _body


def teach(camera, stop):
    import cv2
    model = body()
    out, last = [], b""
    while not stop.is_set():
        t0 = time.time()
        try:
            with urllib.request.urlopen(f"{EYES}/frame/{camera}.jpg?boxes=0", timeout=3) as r:
                jpg = r.read()
            if jpg != last:
                last = jpg
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                h, w = img.shape[:2]
                kp, sc = model(img)
                out.append((t0, np.concatenate([kp / np.array([w, h]), sc[..., None]], -1).astype(np.float32)))
                with LOCK:
                    REC["poses"] = len(out)
                    REC["people"] = len(kp)
        except Exception as e:
            with LOCK:
                REC["teach_error"] = str(e)[:200]
        stop.wait(max(0, .15 - (time.time() - t0)))
    return out


def run(label, seconds, delay, do_teach, camera, place=None, path=None, lead=0):
    stop, res = threading.Event(), []
    if do_teach:
        body()                                   # the model is loaded before the clock starts
    time.sleep(delay)
    with LOCK:
        now, data, quiet = time.time(), {}, {}
        for k, v in LINKS.items() if lead else ():     # the seconds before: the windows and the floor need no warming up
            ts, ss = v.recent(lead, now)
            if len(ts) and v.b.seen >= 600:
                data[k] = (list(ts), [round(v.rssi)] * len(ts), [s * 60 for s in ss])
                quiet[k] = v.b.quiet
        REC.update(on=True, label=label, start=now, seconds=seconds, data=data, quiet=quiet, poses=0, people=0, teach_error=None, cancel=False)
    th = threading.Thread(target=lambda: res.extend(teach(camera, stop)), daemon=True) if do_teach else None
    if th:
        th.start()
    while time.time() - REC["start"] < seconds and not REC.get("cancel"):
        time.sleep(.2)
    stop.set()
    if th:
        th.join(10)
    with LOCK:
        d = REC["data"]
        REC.update(on=False, data={}, cancel=False)
    out = {}
    out["v"] = np.array(5)
    for k, v in REC.get("quiet", {}).items():
        out[k + "/quiet"] = np.array(v)
    for k, (t, r, a) in d.items():
        out.update({f"{k}/t": np.array(t), f"{k}/rssi": np.array(r), f"{k}/amp": np.array(a)})
    if place:
        out["place"] = np.array(place)
    if path:
        out["path"] = np.array([[REC["start"] + s, x, y] for s, x, y in path])
    if REC.get("got"):
        out["got"] = np.array(REC.pop("got"))
    if REC.pop("drop", False):
        REC.update(busy=False)
        return
    if res:
        n = max(1, max(len(p) for _, p in res))
        kp = np.full((len(res), n, 17, 3), np.nan, np.float32)
        for i, (_, p) in enumerate(res):
            kp[i, :len(p)] = p[:, :17]
        out["pose/t"], out["pose/kp"] = np.array([t for t, _ in res]), kp
    p = os.path.join(DATA, f"{label}-{time.strftime('%m%d-%H%M%S')}.npz")
    np.savez_compressed(p + ".tmp.npz", **out)
    os.replace(p + ".tmp.npz", p)
    REC.update(busy=False, last={"file": os.path.basename(p), "measurements": sum(len(v[0]) for v in d.values()),
                                 "links": len(d), "poses": len(res),
                                 "frames_with_a_person": sum(1 for _, x in res if len(x))})


@app.get("/health")
def health():
    with LOCK:
        rec = {k: v for k, v in REC.items() if k not in ("data", "quiet")}
    return {"ok": True, **STATE, "on": ON["on"], "nodes": len(NODES), "ping": conf().get("ping", []), "recording": rec}


@app.get("/switch")
def switch_get():
    ON["home"] = at_home()
    return ON


@app.post("/switch")
async def switch_post(request: Request):
    b = await request.json()
    mode = b.get("mode") if b.get("mode") in MODES else ("on" if b.get("on") else "off") if "on" in b else None
    if not mode:
        raise HTTPException(400, "mode: on | away | off")
    if mode != "on" and (REC.get("busy") or TEACH["phase"] != "idle"):
        raise HTTPException(409, "идёт запись или обучение — сначала закончи их")
    ON["mode"] = mode
    tmp = SWITCH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"mode": mode}, f)
    os.replace(tmp, SWITCH)
    _switch_apply(" - set on the page")
    return ON


@app.get("/links")
def links():
    now = time.time()
    with LOCK:
        return {k: LINKS[k].view(now) for k in sorted(LINKS)}


# ---- the nodes ----
FREE = list(range(1, 6)) + list(range(10, 20)) + [30, 31]      # 20-29: the smart plugs
CMDS = {}                                         # mac -> what the node is told at its next word
NETF = os.path.join(DATA, "networks.json")        # ssid -> pass; 0600, typed on the admin page by the owner
SCANS, JOINS = {}, {}                             # mac -> {ssid: level}, the network asked for and when


def networks():
    try:
        with open(NETF, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


@app.get("/node/hello")
def node_hello(request: Request):
    """A node's word of itself every 30 s -> its number, name, what to measure, the newest firmware."""
    q = request.query_params
    mac = q.get("mac", "").lower()
    if not re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise HTTPException(400, "mac")
    c = conf()
    with LOCK:
        d = nodes_file()
        if mac not in d:
            used = {v["id"] for v in d.values()}
            d[mac] = {"id": next(i for i in FREE if i not in used), "name": "", "board": q.get("board", "")}
            nodes_save(d)
        me = d[mac]
        n = NODES.setdefault(me["id"], {})
        n.update({k: q.get(k) for k in ("board", "ip", "bssid", "ch", "rssi", "up", "heard", "lost_tx", "drop", "ssid", "join", "rst")}, hello=time.time())
    tx = [[v["id"], m] for m, v in d.items() if v["id"] != me["id"]]
    tx += [[int(i), t["mac"].lower()] for i, t in c.get("transmitters", {}).items()]
    fw = int(c.get("fw_try", {}).get(str(me["id"]), c.get("fw", 0)))
    out = {"id": me["id"], "name": me["name"], "tx": tx, "fw": fw, "off": not ON["on"]}
    strap = hr.want(me["id"])
    if strap is not None:
        out["hr"] = strap
    if "hr" in q:
        hr.hello(me["id"], q)
    cmd, at = CMDS.pop(mac, (None, 0))
    if cmd and time.time() - at < 300:
        out["cmd"] = cmd
        if cmd == "join":
            # told once, within five minutes of the owner's click
            ssid = JOINS.get(mac, {}).get("ssid", "")
            out.update(ssid=ssid, **{"pass": networks().get(ssid, "")})
    return out


@app.post("/node/scan")
async def node_scan(request: Request):
    """What a node hears - of the home's saved networks only: the neighbours' names are not kept."""
    mac = request.query_params.get("mac", "").lower()
    known, got = networks(), {}
    for ssid, level, ch in (await request.json()).get("nets", [])[:60]:
        if ssid in known:
            got[ssid] = max(int(level), got.get(ssid, -200))
    SCANS[mac] = {"t": time.time(), "nets": got}
    return {"ok": True}


@app.get("/networks")
def networks_get():
    return [{"ssid": k, "pass": bool(v)} for k, v in sorted(networks().items())]


@app.post("/networks")
async def networks_post(request: Request):
    b = await request.json()
    ssid = str(b.get("ssid", "")).strip()
    if not 1 <= len(ssid.encode()) <= 32:
        raise HTTPException(400, "имя сети: 1-32 символа")
    d = networks()
    if b.get("remove"):
        d.pop(ssid, None)
    else:
        pw = str(b.get("pass", ""))
        if pw and not 8 <= len(pw) <= 63:
            raise HTTPException(400, "пароль Wi-Fi: 8-63 символа")
        d[ssid] = pw
    fd = os.open(NETF + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(NETF + ".tmp", NETF)
    return networks_get()


@app.get("/node/firmware/{board}.bin")
def node_firmware(board: str):
    from fastapi.responses import FileResponse
    p = os.path.join(DATA, "fw", f"{board}.bin")
    # digits too: "s3" was refused (404) and the S3 nodes never updated by air (2026-12-05, v9)
    if not re.fullmatch(r"[a-z0-9]{2,12}", board) or not os.path.exists(p):
        raise HTTPException(404, "no firmware")
    return FileResponse(p, media_type="application/octet-stream")


@app.get("/hr")
def hr_get():
    return hr.status()


@app.get("/hr/data")
def hr_data(hours: float = 12, low: float = 40, pause: int = 2000):
    t1 = time.time()
    return hr.data(t1 - min(hours, 72) * 3600, t1, low, pause)


@app.get("/hr/page")
def hr_page():
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hr_page.html"), media_type="text/html")


@app.post("/hr/conf")
async def hr_conf(request: Request):
    b = await request.json()
    with hr.LOCK:
        c = hr.conf()
        if "nodes" in b:
            c["nodes"] = [int(x) for x in b["nodes"]]
        if "mac" in b:
            c["mac"] = str(b["mac"]).lower()
        hr.conf_save(c)
    return c


@app.get("/nodes")
def nodes_get():
    d, now = nodes_file(), time.time()
    names = {t["mac"].lower(): t.get("name", i) for i, t in conf().get("transmitters", {}).items()}
    with LOCK:
        out = []
        for mac, v in d.items():
            n = NODES.get(v["id"], {})
            lk = {k: x for k, x in LINKS.items() if k.endswith(f">{v['id']}") and x.times and now - x.times[-1] < 3}
            out.append({"mac": mac, **v, "ver": n.get("ver"), "ip": n.get("ip"), "wifi": names.get((n.get("bssid") or "").lower(), n.get("bssid")),
                        "ssid": n.get("ssid"), "rssi": n.get("rssi"), "up": n.get("up"), "rst": n.get("rst"),
                        "join": JOINS.get(mac), "scan": SCANS.get(mac, {}).get("nets"), "scan_at": SCANS.get(mac, {}).get("t"), "joined": n.get("join"), "lost": n.get("lost", 0), "age": round(now - n["seen"], 1) if n.get("seen") else None,
                        "links": {k.split(">")[0]: round(x.rssi) for k, x in sorted(lk.items())}})
    return sorted(out, key=lambda x: x["id"])


@app.post("/nodes")
async def nodes_post(request: Request):
    b = await request.json()
    with LOCK:
        d = nodes_file()
        if b.get("mac") not in d:
            raise HTTPException(404, "no such node")
        if "name" in b:
            d[b["mac"]]["name"] = str(b["name"])[:16]
            nodes_save(d)
        if b.get("moved"):                         # put elsewhere: its links of the recordings before are of another place
            d[b["mac"]]["moved"] = min(time.time(), float(b["moved"])) if b["moved"] is not True else time.time()
            nodes_save(d)
    if b.get("ssid"):
        if b["ssid"] not in networks():
            raise HTTPException(400, "такой сети нет в списке")
        JOINS[b["mac"]] = {"ssid": b["ssid"], "t": time.time()}
        CMDS[b["mac"]] = ("join", time.time())
    elif b.get("cmd") in ("wifi", "restart", "scan"):
        CMDS[b["mac"]] = (b["cmd"], time.time())
    return {"ok": True}


@app.post("/record")
async def record(request: Request):
    b = await request.json()
    label = str(b.get("label", ""))
    if not re.fullmatch(r"[a-z0-9_]{1,30}", label):
        raise HTTPException(400, "label: a-z 0-9 _")
    if REC.get("busy") and not label.startswith("probe") and str(REC.get("label", "")).startswith("probe"):
        REC["cancel"] = True                       # a probe of ours gives way: it lost the user his recording (2026-11-29)
        for _ in range(50):
            if not REC.get("busy"):
                break
            await asyncio.sleep(.1)
    if not ON["on"]:
        raise HTTPException(409, "датчики выключены")
    if REC.get("busy"):
        raise HTTPException(409, "уже идёт другая запись, подожди")
    REC["busy"] = True
    threading.Thread(target=run, daemon=True, args=(label, min(3600, float(b.get("seconds", 60))), min(600, float(b.get("delay", 0))),
                                                    bool(b.get("teach")), str(b.get("camera", "cam2")), str(b["place"])[:30] if b.get("place") else None,
                                                    [[float(v) for v in q][:3] for q in b.get("path") or []][:200])).start()
    return {"started": True}


@app.post("/stop")
def stop_rec():
    REC["cancel"] = True
    return {"ok": True}


# ---- a point taught from the tablet ----
NEED, LIMIT, READY = 12.0, 60.0, 4.0              # s of motion a point takes; at most so long; to get ready
TEACH = {"phase": "idle", "cancel": False}


def place_of(x, y):
    """The place of a point of the plan: the room it is in, a spot of the plan by its name (kitchen in the hall: nearest)."""
    h, p = home_get(), plan()
    at = np.array([[x * h["size"][0], y * h["size"][1]]])
    room = next((r for r in h["rooms"] if rooms.inside(np.array(r["poly"], float), at)[0]), None)
    if not room:
        return None
    here = [s for s in p["spots"] if rooms.inside(np.array(room["poly"], float), np.array([[s["x"] * h["size"][0], s["y"] * h["size"][1]]]))[0]]
    if here:
        return min(here, key=lambda s: ((s["x"] - x) * h["size"][0]) ** 2 + ((s["y"] - y) * h["size"][1]) ** 2)["name"]
    p.pop("rev", None)                             # a room never taught: its spot is made
    p["spots"].append({"name": room["name"], "x": room["c"][0] / h["size"][0], "y": room["c"][1] / h["size"][1], "f": None})
    with open(PLAN + ".tmp", "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, indent=1)
    os.replace(PLAN + ".tmp", PLAN)
    return room["name"]


def links_by(x, y, reach=3.0):
    """The links that pass within reach metres of a point of the plan: the ones a person there can bend."""
    p = plan()
    size = np.array(home_get()["size"])
    at = {i["id"][1:]: np.array([i["x"], i["y"]]) * size for i in p["items"] if i["kind"] in ("node", "router")}
    q, out = np.array([x, y]) * size, set()
    for k in list(LINKS):
        a, b = (at.get(n) for n in k.split(">"))
        if a is not None and b is not None:
            t = np.clip((q - a) @ (b - a) / max((b - a) @ (b - a), 1e-6), 0, 1)
            if np.linalg.norm(q - a - t * (b - a)) < reach:
                out.add(k)
    return out


def lively(now, by):
    """The links by the point that move now, weak ones too: a corridor far from every node never filled its ring
    (2026-11-29). The model's links off their quiet, and the ones it does not know bent against their floor."""
    m, out = POS["rooms"], set()
    with LOCK:
        for k, v in LINKS.items():
            x = [q for t, q in v.ratios if now - t < rooms.FLASH]
            if len(x) >= 2 and np.mean(x) > 2.2:
                out.add(k)
    if m:
        out |= {k for k, v in m.off.items() if v > rooms.WEAK}
    return sorted(out & by if by else out)


def others(by):
    """Somebody walks elsewhere: a link far from the point is off its zero, and more than any link by it. Thirteen of the
    36 points of 2026-11-30 had it half of the time, three all of it: their moments were somebody else's."""
    m = POS["rooms"]
    off = m.off if m else {}
    far = max([v for k, v in off.items() if k not in by], default=0)
    return far > 5 and far > max([v for k, v in off.items() if k in by], default=0)


def room_name(place, path):
    """What a recording is taught as: the room of the home its point stands in, not the spot's name. A kitchen spot
    inside the hall and three names within 1.5 m at a doorway taught the network things that cannot all be true; the
    point in the room tells the kitchen from the hall (2026-11-30)."""
    try:
        h = home_get()
    except HTTPException:
        return place
    size = np.array(h["size"])
    if path is not None and len(path) == 1:
        at = np.array([[path[0][1], path[0][2]]]) * size
    else:
        sp = next((s for s in plan()["spots"] if s["name"] == place), None)
        if not sp:
            return place
        at = np.array([[sp["x"], sp["y"]]]) * size
    return next((r["name"] for r in h["rooms"] if rooms.inside(np.array(r["poly"], float), at)[0]), place)


def needed(x, y, far=6.5):
    """The nodes that matter at a point of the plan, {id: name}: the near ones (a bedroom's node off across the home
    is no harm to a point of the study, 2026-11-29)."""
    size = np.array(home_get()["size"])
    at = {i["id"][1:]: np.array([i["x"], i["y"]]) * size for i in plan()["items"] if i["kind"] == "node"}
    q = np.array([x, y]) * size
    return {str(v["id"]): v["name"] or str(v["id"]) for v in nodes_file().values()
            if time.time() - NODES.get(v["id"], {}).get("seen", 0) < 300      # taken off: two lay in a box and forbade the study (2026-12-01)
            and (str(v["id"]) not in at or np.linalg.norm(at[str(v["id"])] - q) < far)}


def silent(now=None, of=None):
    """The nodes not heard for seconds: a point taught without them knows half of the lines."""
    now = now or time.time()
    return [v["name"] or str(v["id"]) for v in nodes_file().values()
            if (of is None or str(v["id"]) in of) and 4 < now - NODES.get(v["id"], {}).get("seen", 0) < 300]


def frames_of(z):
    """-> {node: frames of all its links} of a recording."""
    out = {}
    for k in z.files:
        if k.endswith("/t") and ">" in k:
            n = k.split("/")[0].split(">")[1]
            out[n] = out.get(n, 0) + len(z[k])
    return out


def teach_point(x, y, place, alone):
    end, by, of, near = time.time() + READY, links_by(x, y), needed(x, y), links_by(x, y, 3.5)
    while time.time() < end and not TEACH["cancel"]:
        TEACH.update(phase="ready", left=round(end - time.time(), 1))
        time.sleep(.1)
    if not TEACH["cancel"]:
        label = ("pt_" if alone else "pm_") + format(int(time.time() * 1000), "x")
        REC["cancel"] = False
        th = threading.Thread(target=run, daemon=True, args=(label, LIMIT, 0, False, "", place, [[0, x, y]], 12))
        th.start()
        t0 = last = time.time()
        got, gone, other = 0.0, [], 0.0
        while got < NEED and time.time() - t0 < LIMIT and not TEACH["cancel"]:
            time.sleep(.1)
            now = time.time()
            on = lively(now, by)
            got += (now - last) if on else 0
            TEACH["lines"] = on
            other += (now - last) if alone and others(near) else 0
            TEACH["others"] = other > 2
            gone = silent(now, of)
            if gone:
                break
            last = now
            TEACH.update(phase="rec", got=round(min(1, got / NEED), 3), moving=bool(on), left=round(LIMIT - (now - t0), 1))
        REC["got"] = got
        REC["drop"] = TEACH["cancel"] or bool(gone) or got < 3 or other > .3 * (time.time() - t0)       # hardly moved: nothing to learn from
        TEACH["result"] = "cancel" if TEACH["cancel"] else "silent" if gone else "weak" if got < 3 else "others" if REC["drop"] else "ok"
        REC["cancel"] = True
        th.join(20)
    else:
        TEACH["result"] = "cancel"
        REC["busy"] = False
    TEACH.update(phase="idle", cancel=False, n=TEACH.get("n", 0) + 1)


POINTS = {}                                       # file -> its point, read once


@app.get("/teach")
def teach_get():
    names = [f for f in sorted(os.listdir(DATA)) if f.endswith(".npz") and not f.endswith(".tmp.npz") and f.startswith(("pt_", "pm_", "at_", "mix_"))]
    for f in names:
        if f not in POINTS:
            try:
                with np.load(os.path.join(DATA, f)) as z:
                    one = "path" in z.files and len(z["path"]) == 1
                    got = frames_of(z)
                    POINTS[f] = {"file": f, "without": [n for i, n in needed(z["path"][0][1], z["path"][0][2]).items() if got.get(i, 0) < 400] if one else [], "place": str(z["place"]), "x": float(z["path"][0][1]), "y": float(z["path"][0][2]),
                                 "got": round(float(z["got"]), 1) if "got" in z.files else 0, "t": float(z["path"][0][0])} if one else None
            except Exception:
                continue                           # being written: two points vanished by this (2026-11-29)
    return {**{k: v for k, v in TEACH.items() if k != "cancel"}, "need": NEED, "silent": silent(), "points": [POINTS[f] for f in names if POINTS.get(f)],
            "busy": POS["busy"], "error": POS["error"], "made": POS["made"]}


@app.post("/teach/start")
async def teach_start(request: Request):
    b = await request.json()
    x, y = min(1.0, max(0.0, float(b["x"]))), min(1.0, max(0.0, float(b["y"])))
    if REC.get("busy") and str(REC.get("label", "")).startswith("probe"):
        REC["cancel"] = True
        for _ in range(50):
            if not REC.get("busy"):
                break
            await asyncio.sleep(.1)
    if not ON["on"]:
        raise HTTPException(409, "датчики выключены — включи их на странице «Датчики» (режим «всегда»)")
    if REC.get("busy") or TEACH["phase"] != "idle":
        raise HTTPException(409, "уже идёт запись")
    place = place_of(x, y)
    if not place:
        raise HTTPException(400, "эта точка не в комнате")
    gone = silent(of=needed(x, y))
    if gone:
        raise HTTPException(409, "молчит датчик: " + ", ".join(gone) + " — подожди или переткни")
    REC["busy"] = True
    TEACH.update(phase="ready", cancel=False, x=x, y=y, place=place, got=0, left=READY, moving=False, others=False, result=None)
    threading.Thread(target=teach_point, args=(x, y, place, bool(b.get("alone", True))), daemon=True).start()
    return {"place": place}


@app.post("/teach/cancel")
def teach_cancel():
    if TEACH["phase"] != "idle":
        TEACH["cancel"] = True
    return {"ok": True}


@app.post("/teach/delete")
async def teach_delete(request: Request):
    """Out of the teaching; the file is kept in DATA/old."""
    f = str((await request.json()).get("file", ""))
    if not re.fullmatch(r"p[tm]_[0-9a-f]+-[0-9-]+\.npz", f) or not os.path.exists(os.path.join(DATA, f)):
        raise HTTPException(404, "нет такой точки")
    os.makedirs(os.path.join(DATA, "old"), exist_ok=True)
    os.replace(os.path.join(DATA, f), os.path.join(DATA, "old", f))
    return {"ok": True}


@app.get("/recordings")
def recordings():
    poses = set(position.recordings_with_pose(DATA))
    return [{"file": f, "poses": f in poses} for f in sorted(os.path.basename(p) for p in glob.glob(os.path.join(DATA, "*.npz"))) if f != "model.npz"]


# ---- the position (position.py) ----
PLAN = os.path.join(DATA, "plan.json")
POS = {"model": None, "report": None, "error": None, "busy": False, "rooms": None, "room": None, "counts": {}, "made": None}
QUIET = rooms.Quiet(os.path.join(DATA, "quiet.json"))
TRUTH = {"asked": 0.0, "at": 0.0, "f": None, "running": False}


def plan():
    try:
        with open(PLAN, encoding="utf-8") as f:
            p = json.load(f)
        return dict(p, rev=str(os.stat(PLAN).st_mtime_ns))
    except (OSError, ValueError):
        return {"room": [], "items": [], "spots": [], "aspect": 2.0, "rev": "0"}


def truth_worker():
    """The camera's word while the page asks for it: poses of the newest frames, nothing stored."""
    import cv2
    model = body()
    last = b""
    while time.time() - TRUTH["asked"] < 10:
        t0 = time.time()
        try:
            with urllib.request.urlopen(f"{EYES}/frame/{plan().get('camera', 'cam2')}.jpg?boxes=0", timeout=3) as r:
                jpg = r.read()
            if jpg != last:
                last = jpg
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                h, w = img.shape[:2]
                kp, sc = model(img)
                f = position.pose_features(np.concatenate([kp / np.array([w, h]), sc[..., None]], -1)) if len(kp) else None
                TRUTH.update(at=time.time(), f=f, error=None)
        except Exception as e:
            TRUTH["error"] = str(e)[:150]
        time.sleep(max(0, .25 - (time.time() - t0)))
    TRUTH.update(running=False, f=None)


@app.get("/plan")
def plan_get():
    return plan()


@app.post("/plan")
async def plan_post(request: Request):
    b = await request.json()
    cur = plan()
    if b.get("rev") != cur["rev"]:
        raise HTTPException(409, "план изменился после открытия страницы")
    try:
        num = lambda v: min(1.3, max(-.3, float(v)))
        out = {"bg": cur.get("bg"), "aspect": min(6, max(.3, float(b.get("aspect", 2)))), "camera": str(b.get("camera") or "cam2"),
               "room": [[num(x), num(y)] for x, y in b.get("room", [])][:20],
               "items": [{"id": str(i["id"])[:20], "name": str(i["name"])[:30], "kind": str(i["kind"])[:10],
                          "x": num(i["x"]), "y": num(i["y"])} for i in b["items"]][:80],
               "spots": [{"name": str(s["name"])[:30], "x": num(s["x"]), "y": num(s["y"]),
                          "f": [float(v) for v in s["f"]][:3] if s.get("f") else None} for s in b["spots"]][:40]}
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(400, f"план: {e}")
    with open(PLAN + ".tmp", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(PLAN + ".tmp", PLAN)
    return plan()


@app.get("/net")
def net_get():
    return netwatch.view()


@app.get("/phones")
def phones_get():
    return phones.view()


@app.get("/phone")
def phone_page():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(phones.PAGE.replace("__NAMES__", json.dumps(list(phones.P), ensure_ascii=False).replace("<", "")))


@app.post("/phone/hi")
async def phone_hi(request: Request):
    """The caller's own address is the phone's: nobody names another one's. Only the names already in phones.json."""
    ip, name = request.client.host, str((await request.json()).get("name", ""))
    if name not in phones.P:
        raise HTTPException(404, "нет такого имени")
    if not ip.startswith("192.168."):
        raise HTTPException(403, "не из домашней сети")
    return await asyncio.to_thread(phones.hello, name, ip)


@app.get("/home")
def home_get():
    """rooms [{name, poly, area, c}], walls / lintels / windows [{o: outline, h: holes}], doors [{a, b, leaf}], metres."""
    try:
        with open(os.path.join(DATA, "flat", "home.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        raise HTTPException(404, "no model")


def moved():
    """{node or transmitter: when it was carried elsewhere}: nothing older of its links counts."""
    out = {str(v["id"]): v["moved"] for v in nodes_file().values() if v.get("moved")}
    out.update({str(i): t["moved"] for i, t in conf().get("transmitters", {}).items() if t.get("moved")})
    return out


def read_points(m):
    """The points taught from the tablet -> the model."""
    gone, recs = m.moved, []
    for f in sorted(os.listdir(DATA)):
        if not f.startswith(("pt_", "pm_")) or not f.endswith(".npz") or f.endswith(".tmp.npz"):
            continue
        try:
            L, _, _, place = position.load_recording(os.path.join(DATA, f))
            with np.load(os.path.join(DATA, f)) as z:
                at = z["path"][0]
            if f.startswith("pm_"):                # others walked elsewhere: only the place's own node is clean
                own = [str(v["id"]) for v in nodes_file().values() if v["name"] == place]
                L = {k: v for k, v in L.items() if k.split(">")[1] in own} if own else L
            L = {k: v for k, v in L.items() if all(v[0][0] > gone.get(n, 0) for n in k.split(">"))}
            recs.append((room_name(place, [at]), L, at))
        except Exception as e:
            POS["error"] = f"{f}: {e}"[:200]
    POS.update(counts=m.points(recs), made=time.strftime("%Y-%m-%d %H:%M"))


@app.post("/train")
def train_post():
    if POS["busy"]:
        raise HTTPException(409, "обучение уже идёт")
    if POS["rooms"]:
        POS.update(busy=True, error=None)

        def work():
            try:
                read_points(POS["rooms"])
            except Exception as e:
                POS["error"] = str(e)[:200]
            POS["busy"] = False
        threading.Thread(target=work, daemon=True).start()
    return {"started": bool(POS["rooms"])}


TRAIL = collections.deque(maxlen=3000)            # the last ten minutes as the rooms saw them: «I move here, it shows there»


@app.get("/trail")
def trail_get(seconds: float = 600):
    return [x for x in list(TRAIL) if x[0] > time.time() - seconds]


@app.get("/zero")
def zero_get():
    m, out = POS["rooms"], {}
    for k in sorted(set(QUIET.night) | set(QUIET.day)):
        z = QUIET.zero(k)
        s = m.sees(k) if m else None
        out[k] = {"night": k in QUIET.night, "top": round(z["top"], 1), "spread": [round(v, 2) for v in z["spread"]],
                  "off": round(m.off[k], 1) if m and k in m.off else None,
                  "sees": {p: round(float(v), 2) for p, v in zip(m.places, s) if v >= rooms.OWN} if s is not None else None}
    return out


def report(links):
    m = POS["rooms"]
    live = [k for k, v in links.items() if v["rate"] >= 4]
    n = [QUIET.night[k]["t"] for k in live if k in QUIET.night]
    return {"made": POS["made"], "points": POS["counts"], "blind": m.blind(live), "night": len(n), "of": len(live),
            "night_at": time.strftime("%Y-%m-%d", time.localtime(max(n))) if n else None}


@app.get("/position")
def position_get(truth: int = 0):
    now = time.time()
    with LOCK:
        shapes = {k: v.shape(now) for k, v in LINKS.items()}
        links = {k: {"motion": round(v.motion, 1), "rate": v.view(now)["rate"]} for k, v in LINKS.items() if v.times and now - v.times[-1] < 3}
    out = {"t": now, "off": not ON["on"], "mode": ON["mode"], "home": ON["home"], "room": POS["room"], "rooms": report(links) if POS["rooms"] else None, "links": links, "model": POS["report"], "busy": POS["busy"], "error": POS["error"] or STATE["error"]}
    if POS["model"]:
        g = POS["model"].guess({k: v for k, v in shapes.items() if v is not None})
        out["guess"] = g
    good = [v["motion"] for v in links.values() if v["rate"] >= 8]
    out["moving"] = round(float(np.mean(sorted(good)[-5:])), 1) if good else None
    if truth:
        TRUTH["asked"] = now
        if not TRUTH["running"]:
            TRUTH["running"] = True
            threading.Thread(target=truth_worker, daemon=True).start()
        if TRUTH["f"] is not None and now - TRUTH["at"] < 2:
            p = position.to_plan(TRUTH["f"], plan()["spots"])
            out["truth"] = None if p is None else {"x": round(float(p[0]), 3), "y": round(float(p[1]), 3)}
        else:
            out["truth"] = None
        out["truth_error"] = TRUTH.get("error")
    return out


def room_watch():
    """The belief of where somebody is, kept all the time, not only while the page is open."""
    rev, gone = None, None
    n = 0
    while True:
        time.sleep(.1)
        if not ON["on"]:
            time.sleep(1)
            continue
        try:
            n += 1
            if n % 20 == 1:                        # the plan or a node was moved: the rooms are made anew
                p, now_gone = plan(), moved()
                if gone is not None and now_gone != gone:
                    QUIET.forget({k for k, v in now_gone.items() if gone.get(k) != v})
                if p["rev"] != rev or now_gone != gone:
                    m = rooms.Rooms(home_get(), p, QUIET, now_gone).like(POS["rooms"])
                    rev, gone, POS["rooms"] = p["rev"], now_gone, m
                    if not POS["busy"]:
                        train_post()
            m, now = POS["rooms"], time.time()
            if not m:
                continue
            with LOCK:                             # a link heard now and then is no measurement: a plug at 4/s lit the bedroom
                f = {k: v.numbers(now) for k, v in LINKS.items() if v.times and now - v.times[-1] < 1.5
                     and sum(1 for t in v.times if now - t < 3) >= 18 and v.seen >= 600}
            QUIET.add(f, now)
            POS["room"] = m.step(f, now)
            if n % 2 == 0:
                TRAIL.append((round(now, 2), {k: [None if not np.isfinite(q) else round(float(q), 3) for q in v] for k, v in f.items()},
                              {p: v["act"] for p, v in POS["room"].items() if v["act"] > .05}, dict((k, round(v, 1)) for k, v in m.off.items())))
        except HTTPException:
            time.sleep(5)                          # no model of the home yet
        except Exception as e:
            POS["error"] = str(e)[:150]


threading.Thread(target=room_watch, daemon=True).start()

threading.Thread(target=phones.watch, daemon=True).start()
threading.Thread(target=switch_watch, daemon=True).start()
threading.Thread(target=netwatch.watch, args=(conf, lambda: [dict(NODES.get(v["id"], {}), id=v["id"], name=v["name"]) for v in nodes_file().values()]), daemon=True).start()
threading.Thread(target=receiver, daemon=True).start()
threading.Thread(target=pinger, daemon=True).start()

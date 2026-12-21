"""A BLE heart-rate strap held by a node (firmware v10): the strap's notifications -> a day file on the hub, the
night's picture.

What a strap gives over BLE (the standard Heart Rate service 0x180D): the bpm it computed itself (smoothed) and the
RR intervals - the time between two beats, 1/1024 s - when it sends them. No waveform: this is a rhythm, not an ECG.
A beat the strap missed (a dry contact) shows as one interval ~twice its neighbours - marked as such, not as a pause.

    DATA/hr/conf.json      {"nodes": [10], "mac": ""}  which nodes look for a strap; mac "" = the first one found
                           is kept (nobody else's strap is held after that)
    DATA/hr/<day>.jsonl    one line a notification: {"t", "bpm", "rr": [ms...], "c": contact, "n": node, "seq", "f": flags,
                           "gap": notifications lost before it}. The day is the hub's local date.

Packets (UDP :8916, little-endian): "EVH1", u8 node, u8 version, u8 flags, i8 battery, u32 seq, u32 us now,
u32 us of the notification, u16 bpm, u8 n, i8 rssi, n x u16 RR (1/1024 s)."""
import datetime
import json
import os
import struct
import threading
import time

DATA = os.path.join(os.environ.get("SENSE_DATA", "/data"), "hr")
CONF = os.path.join(DATA, "conf.json")
HEAD = struct.Struct("<4sBBBbIIIHBb")
LOCK = threading.Lock()
NOW = {}                                          # the strap now: node, bpm, t, battery, contact, rssi
SEQ = {}                                          # node -> last seq
SEEN = {}                                         # node -> {"dev", "name", "held", "t"} from its hello
ACTIVE = {"node": None, "t": 0.0}                 # several nodes may hold it (a strap takes 2-3): one is written
os.makedirs(DATA, exist_ok=True)


def conf():
    try:
        with open(CONF, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    return {"nodes": [int(x) for x in d.get("nodes", [])], "mac": str(d.get("mac", "")).lower()}


def conf_save(d):
    with open(CONF + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(CONF + ".tmp", CONF)


def want(node):
    """What the node's hello carries: None (no BLE at all), True (any strap), "aa:bb:.." (only that one)."""
    c = conf()
    if node not in c["nodes"]:
        return None
    return c["mac"] or True


def hello(node, q):
    """The node's word of its strap; the first strap held is kept as the only one from then on."""
    dev = (q.get("hrdev") or "").lower()
    SEEN[node] = {"dev": dev, "name": q.get("hrname"), "held": q.get("hr") == "1", "battery": q.get("hrbat"),
                  "t": time.time()}
    if dev and q.get("hr") == "1":
        with LOCK:
            c = conf()
            if not c["mac"]:
                c["mac"] = dev
                conf_save(c)
                print(time.strftime("%H:%M:%S"), f"strap {dev} {q.get('hrname')} kept (node {node})", flush=True)


def packet(data):
    if len(data) < HEAD.size:
        return
    _, node, ver, flags, batt, seq, us, at, bpm, n, rssi = HEAD.unpack_from(data)
    if len(data) < HEAD.size + 2 * n:
        return
    now = time.time()
    with LOCK:
        if ACTIVE["node"] != node and now - ACTIVE["t"] < 10:
            return                                # another node writes it now
        ACTIVE.update(node=node, t=now)
        last = SEQ.get(node)
        gap = seq - last - 1 if last is not None and 0 < seq - last < 1000 else 0
        SEQ[node] = seq
        rr = [round(x * 1000 / 1024) for x in struct.unpack_from(f"<{n}H", data, HEAD.size)]
        t = now - ((us - at) % (1 << 32)) / 1e6
        contact = (flags >> 1) & 3                # 3 = touching, 2 = not touching, 0/1 = the strap does not say
        NOW.update(node=node, bpm=bpm, t=t, battery=batt, contact=contact, rssi=rssi, rr=rr)
        line = {"t": round(t, 3), "bpm": bpm, "rr": rr, "c": contact, "n": node, "seq": seq, "f": flags}
        if gap:
            line["gap"] = gap
        day = datetime.date.fromtimestamp(t).isoformat()
        with open(os.path.join(DATA, f"{day}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")


def status():
    now = time.time()
    return {"now": {**NOW, "age": round(now - NOW["t"], 1)} if NOW else None, "conf": conf(),
            "nodes": {k: {**v, "age": round(now - v["t"])} for k, v in SEEN.items()}}


def lines(t0, t1):
    out = []
    d = datetime.date.fromtimestamp(t0)
    while d <= datetime.date.fromtimestamp(t1):
        try:
            with open(os.path.join(DATA, f"{d.isoformat()}.jsonl"), encoding="utf-8") as f:
                for s in f:
                    try:
                        x = json.loads(s)
                    except ValueError:
                        continue                  # a line being written
                    if t0 <= x["t"] <= t1:
                        out.append(x)
        except OSError:
            pass
        d += datetime.timedelta(days=1)
    return sorted(out, key=lambda x: x["t"])


def beats(ls):
    """The beats' moments: RR chained one after another, anchored to the notification's time. A notification's
    last interval ends at or a little before it was sent; the chain is put back on the clock when it drifts over
    1.5 s or after a loss (a lost notification's intervals are gone: the chain is cut there, never bridged)."""
    out, end = [], None
    for x in ls:
        rr = x.get("rr") or []
        if not rr:
            continue
        span = sum(rr) / 1000
        if end is None or x.get("gap") or abs((end + span) - x["t"]) > 1.5:
            end = x["t"] - span                   # a new chain
            if out:
                out.append(None)                  # the cut
        for r in rr:
            end += r / 1000
            out.append([round(end, 3), r])
    return out


def marks(bs, low=40, pause=2000, bpm=()):
    """What stands out in the beats: long intervals (each with the neighbours' median: ~2x = a beat the strap missed,
    more likely than a pause), minutes whose median rate is under `low`. A strap that sends no RR (Garmin HRM-Pro Plus
    over BLE: flags 0, bpm only - 2026-12-21): the low minutes by its own bpm."""
    out, run = [], [b for b in bs if b]
    if not run:
        minute = {}
        for t, v in bpm:
            if v:
                minute.setdefault(int(t // 60), []).append(v)
        for m, vs in sorted(minute.items()):
            vs.sort()
            if vs[len(vs) // 2] < low and len(vs) >= 10:
                out.append({"t": m * 60, "kind": "low", "bpm": vs[len(vs) // 2]})
        return out
    for i, (t, r) in enumerate(run):
        if r < pause:
            continue
        near = sorted(x[1] for x in run[max(0, i - 5):i] + run[i + 1:i + 6]) or [r]
        med = near[len(near) // 2]
        kind = "missed" if 1.7 < r / med < 2.3 else "pause"
        out.append({"t": t, "kind": kind, "rr": r, "near": med})
    minute = {}
    for t, r in run:
        minute.setdefault(int(t // 60), []).append(r)
    for m, rs in sorted(minute.items()):
        rs.sort()
        bpm = 60000 / rs[len(rs) // 2]
        if bpm < low and len(rs) >= 10:
            out.append({"t": m * 60, "kind": "low", "bpm": round(bpm, 1)})
    return sorted(out, key=lambda x: x["t"])


def data(t0, t1, low=40, pause=2000):
    ls = lines(t0, t1)
    bs = beats(ls)
    cuts = [{"t": x["t"], "lost": x["gap"]} for x in ls if x.get("gap")]
    off = [x["t"] for x in ls if x.get("c") == 2]
    bpm = [[round(x["t"], 1), x["bpm"]] for x in ls]
    return {"from": t0, "to": t1, "bpm": bpm, "beats": bs, "marks": marks(bs, low, pause, bpm), "lost": cuts,
            "no_contact": len(off), "notes": len(ls)}

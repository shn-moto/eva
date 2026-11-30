"""The home network's own journal: the provider's router keeps no log and hangs, taking every device with it
(2026-11-30, twice in an evening, power-cycled by hand). The hub, wired to it, writes down what it sees.

Every STEP s: the router's answer time over the cable (a choking router answered in 500 ms instead of 0.6), the
internet (an address and a name), and every device of `sense.json` "watch" (or the routers, nodes and plugs it
knows). A target is down after two missed steps, up again on its first answer.

    DATA/netlog.jsonl   {"t", "what": "down" | "up" | "slow" | "ok" | "start", "who", "ms"?, "for"?}
    GET /net            the state now, the last hour's router times, the journal's tail"""
import collections
import json
import os
import socket
import subprocess
import threading
import time

DATA = os.environ.get("SENSE_DATA", "/data")
LOG = os.path.join(DATA, "netlog.jsonl")
STEP, SLOW, MISS = 5.0, 150.0, 2           # s; ms of the router over the cable that is «choking»; misses that are «down»
STATE = {"targets": {}, "router": collections.deque(maxlen=720), "error": None}
LOCK = threading.Lock()


def write(**e):
    e["t"] = round(time.time())
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")
    print("net:", e, flush=True)


def ping(ip, wait=1.0):
    """-> ms or None."""
    try:
        r = subprocess.run(["ping", "-c1", "-n", "-W", str(max(1, int(wait))), ip], capture_output=True, text=True, timeout=wait + 2)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode:
        return None
    for w in r.stdout.split():
        if w.startswith("time="):
            return float(w[5:])
    return None


def name_ok():
    try:
        socket.getaddrinfo("api.telegram.org", 443)
        return 1.0
    except OSError:
        return None


def targets(conf, nodes):
    """{name: ip}: sense.json "watch" ({"name": "ip"}), else the ones it pings, and the nodes."""
    out = {"роутер": "192.168.1.1", "интернет": "9.9.9.9"}    # 1.1.1.1 the router answers itself (0.5 ms)
    if conf.get("watch"):
        out.update(conf["watch"])
        return out
    for q in conf.get("ping", []):
        out.setdefault(q.split("@")[0], q.split("@")[0])
    for n in nodes:
        if n.get("ip"):
            out["датчик " + (n.get("name") or str(n["id"]))] = n["ip"]
    return out


def watch(conf, nodes):
    """conf(), nodes(): callables of sense.py."""
    write(what="start", who="хаб")
    slow = False
    while True:
        t0 = time.time()
        try:
            want = targets(conf(), nodes())
            res = {}
            th = [threading.Thread(target=lambda n=n, ip=ip: res.__setitem__(n, ping(ip))) for n, ip in want.items()]
            th.append(threading.Thread(target=lambda: res.__setitem__("имена (DNS)", name_ok())))
            [x.start() for x in th]
            [x.join() for x in th]
            now = time.time()
            with LOCK:
                STATE["router"].append((round(now), res.get("роутер")))
                for n, ms in res.items():
                    s = STATE["targets"].setdefault(n, {"up": True, "miss": 0, "since": now, "ms": None})
                    s["ms"] = None if ms is None else round(ms, 1)
                    if ms is None:
                        s["miss"] += 1
                        if s["up"] and s["miss"] >= MISS:
                            s.update(up=False, since=now - STEP * (MISS - 1))
                            write(what="down", who=n)
                    else:
                        if not s["up"]:
                            write(what="up", who=n, **{"for": round(now - s["since"])})
                            s.update(up=True, since=now)
                        s["miss"] = 0
            r = res.get("роутер")
            if r is not None and (r > SLOW) != slow:
                slow = r > SLOW
                write(what="slow" if slow else "ok", who="роутер", ms=round(r))
            STATE["error"] = None
        except Exception as e:
            STATE["error"] = str(e)[:150]
        time.sleep(max(.5, STEP - (time.time() - t0)))


def tail(n=60):
    try:
        with open(LOG, encoding="utf-8") as f:
            return [json.loads(x) for x in f.readlines()[-n:]][::-1]
    except (OSError, ValueError):
        return []


def view():
    with LOCK:
        t = {k: dict(v) for k, v in STATE["targets"].items()}
        r = list(STATE["router"])
    return {"t": time.time(), "targets": t, "router": r, "log": tail(), "error": STATE["error"]}

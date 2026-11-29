#!/usr/bin/env python3
"""Wi-Fi sensing on the hub: the net's measurements in (a node on USB, esp32/src/main.cpp), recordings out; a
camera of the eyes as the teacher (where the person is) while a recording asks for it.

    GET  /health                        port, frames a second, the links alive, the recording going on
    GET  /links                         every link: rate, level, motion now (the bend against its quiet floor)
    POST /record {"label", "seconds", "delay"?, "teach"?, "camera"?}   -> DATA/<label>-<time>.npz (+ pose)
    POST /stop                          ends the recording, what was got is kept
    GET  /recordings                    the files

A recording: "<tx>><rx>/t", "/rssi", "/amp" (as csi_record.py), and with teach "pose/t", "pose/kp" (people x 17 x
(x, y, score), in parts of the frame). Times are this machine's clock. No frame of the camera is ever stored.

DATA/sense.json (not in git: the home's addresses):  {"ping": ["<ip behind a router>", ...], "ping_rate": 25}
- a router's frames carry the channel only when it sends something: devices behind it are pinged all the time.
The poses: RTMPose (Apache 2.0) by rtmlib, its weights are fetched once into DATA/models."""
import asyncio
import collections
import glob
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

import numpy as np
from fastapi import FastAPI, HTTPException, Request

import csi_record as csi

DATA = os.environ.get("SENSE_DATA", "/data")
EYES = os.environ.get("EYES_URL", "http://127.0.0.1:8913")
app = FastAPI()
LOCK = threading.Lock()
STATE = {"port": None, "error": None, "frames": 0, "rate": 0, "since": time.time()}
LINKS = {}                                        # "tx>rx" -> live state
REC = {"on": False}


def conf():
    try:
        with open(os.path.join(DATA, "sense.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def find_port():
    p = os.environ.get("SENSE_PORT")
    if p:
        return p
    got = sorted(glob.glob("/dev/serial/by-id/*1a86*") + glob.glob("/dev/serial/by-id/*Silicon_Labs*"))
    return got[0] if got else None


class Live:
    """One link now: the bend of its channel's shape against the quietest it has been (the boards' measure)."""

    def __init__(self):
        self.fast = self.slow = None
        self.seen, self.quiet, self.bend, self.motion = 0, 0.0, 0.0, 0.0
        self.times, self.rssi = collections.deque(maxlen=200), -127.0

    def add(self, t, rssi, a):
        a = a.astype(np.float32)
        m = a.mean()
        self.times.append(t)
        self.rssi = rssi if self.seen == 0 else self.rssi + .05 * (rssi - self.rssi)
        if m < 1:
            return
        x = a / m
        if self.fast is None:
            self.fast, self.slow = x.copy(), x.copy()
        self.fast += .3 * (x - self.fast)
        self.slow += .02 * (x - self.slow)
        d = float(np.abs(self.fast - self.slow).mean())
        self.bend = d
        self.seen += 1
        if self.seen < 150:
            self.quiet = d
            return
        self.quiet = self.quiet + .03 * (d - self.quiet) if d < self.quiet else self.quiet * 1.0001
        self.motion += .15 * (d / max(self.quiet, 1e-4) - self.motion)

    def view(self, now):
        n = sum(1 for t in self.times if now - t < 2)
        return {"rate": round(n / 2, 1), "rssi": round(float(self.rssi)), "bend": round(self.bend, 4),
                "motion": round(self.motion, 2), "age": round(now - self.times[-1], 1) if self.times else None}


def reader():
    """The node on USB, for ever: the port found again whenever it goes."""
    last, n0 = time.time(), 0
    while True:
        port = find_port()
        STATE["port"] = port
        if not port:
            STATE["error"] = "no node on USB"
            time.sleep(3)
            continue
        try:
            for _, k, rssi, a in csi.lines(port, 3600):
                t = time.time()
                STATE["error"] = None
                STATE["frames"] += 1
                with LOCK:
                    LINKS.setdefault(k, Live()).add(t, rssi, a)
                    if REC["on"]:
                        for lst, v in zip(REC["data"].setdefault(k, ([], [], [])), (t, rssi, a)):
                            lst.append(v)
                if t - last >= 2:
                    STATE["rate"] = round((STATE["frames"] - n0) / (t - last))
                    last, n0 = t, STATE["frames"]
        except Exception as e:
            STATE["error"] = str(e)[:200]
            time.sleep(2)


def pinger():
    """Keeps the devices behind the routers answering: the routers' frames are what is measured."""
    procs, what = [], None
    while True:
        c = conf()
        want = (tuple(c.get("ping", [])), float(c.get("ping_rate", 25)))
        dead = any(p.poll() is not None for p in procs)
        if want != what or dead:
            for p in procs:
                p.terminate()
            procs = [subprocess.Popen(["ping", "-q", "-i", str(round(1 / max(want[1], 1), 3)), ip],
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


def run(label, seconds, delay, do_teach, camera):
    stop, res = threading.Event(), []
    if do_teach:
        body()                                   # the model is loaded before the clock starts
    time.sleep(delay)
    with LOCK:
        REC.update(on=True, label=label, start=time.time(), seconds=seconds, data={}, poses=0, people=0, teach_error=None)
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
    for k, (t, r, a) in d.items():
        out.update({f"{k}/t": np.array(t), f"{k}/rssi": np.array(r), f"{k}/amp": np.array(a)})
    if res:
        n = max(1, max(len(p) for _, p in res))
        kp = np.full((len(res), n, 17, 3), np.nan, np.float32)
        for i, (_, p) in enumerate(res):
            kp[i, :len(p)] = p[:, :17]
        out["pose/t"], out["pose/kp"] = np.array([t for t, _ in res]), kp
    p = os.path.join(DATA, f"{label}-{time.strftime('%m%d-%H%M%S')}.npz")
    np.savez_compressed(p, **out)
    REC.update(busy=False, last={"file": os.path.basename(p), "measurements": sum(len(v[0]) for v in d.values()),
                                 "links": len(d), "poses": len(res),
                                 "frames_with_a_person": sum(1 for _, x in res if len(x))})


@app.get("/health")
def health():
    with LOCK:
        rec = {k: v for k, v in REC.items() if k not in ("data",)}
    return {"ok": STATE["error"] is None and STATE["rate"] > 0, **STATE, "ping": conf().get("ping", []), "recording": rec}


@app.get("/links")
def links():
    now = time.time()
    with LOCK:
        return {k: LINKS[k].view(now) for k in sorted(LINKS)}


@app.post("/record")
async def record(request: Request):
    b = await request.json()
    label = str(b.get("label", ""))
    if not re.fullmatch(r"[a-z0-9_]{1,30}", label):
        raise HTTPException(400, "label: a-z 0-9 _")
    if REC.get("busy"):
        raise HTTPException(409, "a recording is going on")
    REC["busy"] = True
    threading.Thread(target=run, daemon=True, args=(label, min(3600, float(b.get("seconds", 60))), min(600, float(b.get("delay", 0))),
                                                    bool(b.get("teach")), str(b.get("camera", "cam2")))).start()
    return {"started": True}


@app.post("/stop")
def stop_rec():
    REC["cancel"] = True
    return {"ok": True}


@app.get("/recordings")
def recordings():
    return sorted(os.path.basename(p) for p in glob.glob(os.path.join(DATA, "*.npz")))


threading.Thread(target=reader, daemon=True).start()
threading.Thread(target=pinger, daemon=True).start()

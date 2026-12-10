"""Control of Xiaomi (chuangmi) cameras over the local miIO protocol: turn, sleep, night mode, light.

The video comes through go2rtc; this is only the camera's own controls, in the LAN, no cloud.
Each camera needs its miIO token, kept in EYES_DIR/xiaomi-devices.json (private, not in git):

    {"<did>": {"model": "chuangmi.camera.ipc009", "ip": "<camera ip>", "token": "<32 hex>", "name": "...",
               "camera": "<the camera's id in eyes.json>"}}

A camera of eyes.json is matched by that "camera" field or, failing that, by the device's ip in its URL.
The tokens come from the Mi cloud's device list (the account go2rtc signs in with).
The commands are python-miio's ChuangmiCamera (0.5.12, models ipc009 / ipc019 / 038a2); the package itself
is not used - it pulls netifaces, zeroconf and more for a dozen lines of protocol (2026-12-10).

Protocol: UDP 54321; a 32-byte header (0x2131, length, 0, did, stamp, md5 checksum) + AES-128-CBC JSON,
key = md5(token), iv = md5(key + token). A hello packet first tells the device's did and its clock.
"""
import hashlib
import json
import os
import socket
import struct
import threading
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PORT = 54321
HELLO = bytes.fromhex("21310020" + "ff" * 28)

# python-miio ChuangmiCamera: what the page may ask for, as (method, params)
DIRECTIONS = {"left": 1, "right": 2, "up": 3, "down": 4}
STATUS_PROPS = ["power", "light", "night_mode", "flip", "motion_record", "full_color", "wdr", "mini_level"]
NIGHT = {"auto": 0, "off": 1, "on": 2}
# the models whose command set this is; «xiaobai» (Mijia 360 gen1) answers get_prop with other things
# (its serial for "power", 2026-12-10) - no controls for it until its own set is known
MODELS = ("chuangmi.camera.ipc009", "chuangmi.camera.ipc019", "chuangmi.camera.ipc013", "chuangmi.camera.038a2")


class MiioError(Exception):
    pass


class Device:
    """One device; calls are serialised (the camera answers one at a time)."""

    def __init__(self, ip, token, timeout=3.0):
        self.ip, self.token, self.timeout = ip, bytes.fromhex(token), timeout
        self.key = hashlib.md5(self.token).digest()
        self.iv = hashlib.md5(self.key + self.token).digest()
        self.did = None
        self.stamp = 0
        self.stamp_at = 0.0
        self.msg_id = int(time.time()) % 10000
        self.lock = threading.Lock()

    def _crypt(self, data, enc):
        c = Cipher(algorithms.AES(self.key), modes.CBC(self.iv))
        if enc:
            p = padding.PKCS7(128).padder()
            e = c.encryptor()
            return e.update(p.update(data) + p.finalize()) + e.finalize()
        d = c.decryptor()
        u = padding.PKCS7(128).unpadder()
        return u.update(d.update(data) + d.finalize()) + u.finalize()

    def _udp(self, packet):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(self.timeout)
            s.sendto(packet, (self.ip, PORT))
            return s.recvfrom(4096)[0]

    def _hello(self):
        r = self._udp(HELLO)
        _, _, _, self.did, self.stamp = struct.unpack(">HHIII", r[:16])
        self.stamp_at = time.time()

    def send(self, method, params=None):
        with self.lock:
            last = None
            for attempt in range(2):          # a stale stamp or a lost datagram: hello again, once
                try:
                    if self.did is None or attempt or time.time() - self.stamp_at > 60:
                        self._hello()
                    self.msg_id = self.msg_id % 9999 + 1
                    body = self._crypt(json.dumps({"id": self.msg_id, "method": method,
                                                   "params": params if params is not None else []}).encode(), True)
                    stamp = self.stamp + int(time.time() - self.stamp_at)
                    head = struct.pack(">HHIII", 0x2131, 32 + len(body), 0, self.did, stamp)
                    packet = head + hashlib.md5(head + self.token + body).digest() + body
                    r = self._udp(packet)
                    if len(r) <= 32:
                        raise MiioError("empty answer")
                    out = json.loads(self._crypt(r[32:], False).rstrip(b"\x00").decode("utf-8", "replace"))
                    if "error" in out:
                        raise MiioError(f"{method}: {out['error']}")
                    return out.get("result")
                except (socket.timeout, OSError, ValueError) as e:
                    last = e
                    self.did = None
            raise MiioError(f"{method}: no answer from {self.ip} ({last})")


_devices = {}


def devices(eyes_dir):
    """The tokens' file, re-read on each call (small; edited by hand)."""
    try:
        with open(os.path.join(eyes_dir, "xiaomi-devices.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def for_camera(eyes_dir, cam):
    """The miIO device of an eyes.json camera, or None if it is not a known Xiaomi camera."""
    # a camera through go2rtc has the hub's address in its URL, so the link is the device's "camera"
    # (the eyes' id); a camera read directly is found by its ip
    known, url = devices(eyes_dir).values(), cam.get("url", "")
    d = next((x for x in known if x.get("camera") == cam.get("id")), None) \
        or next((x for x in known if x.get("ip") and f"//{x['ip']}" in url.replace("@", "//")), None)
    if not d or not d.get("token") or d.get("model") not in MODELS:
        return None
    k = (d["ip"], d["token"])
    if k not in _devices:
        _devices[k] = Device(d["ip"], d["token"])
    return _devices[k]


def status(dev):
    vals = dev.send("get_prop", STATUS_PROPS)
    s = dict(zip(STATUS_PROPS, vals or []))
    return {"sleep": s.get("power") == "off", "light": s.get("light") == "on",
            "night": {"0": "auto", "1": "off", "2": "on"}.get(str(s.get("night_mode")), "auto"),
            "flip": s.get("flip") == "on", "raw": s}


def act(dev, what, value=None):
    """One control: move <direction> | sleep on/off | light on/off | night auto/off/on | flip on/off."""
    onoff = "on" if value in (True, "on", 1, "1", "true") else "off"
    if what == "move":
        if value not in DIRECTIONS:
            raise MiioError(f"direction: {value}")
        return dev.send("set_motor", {"operation": DIRECTIONS[value]})
    if what == "sleep":                       # sleep = the camera's own power off: no picture, lens hidden
        return dev.send("set_power", ["off" if onoff == "on" else "on"])
    if what == "light":
        return dev.send("set_light", [onoff])
    if what == "night":
        if value not in NIGHT:
            raise MiioError(f"night: {value}")
        return dev.send("set_night_mode", [NIGHT[value]])
    if what == "flip":
        return dev.send("set_flip", [onoff])
    raise MiioError(f"unknown control: {what}")

#!/usr/bin/env python3
"""An extra speaker of Eva's (a Raspberry Pi, any Linux with aplay): plays what the brain sends, nothing
else - no mic, no screen, no state. The brain's side: app/core/speakers.py; installed by deploy/speaker.sh.

    POST /speech {"gen", "id", "wav" (base64), "at"?, "gain"?}   queued; `at` = this device's clock
    POST /speech/stop {"gen"}    cut now; sentences of older replies go
    POST /test {"gain"?}         two tones
    GET  /time                   {"now"}: the clock offset is measured on it
    GET  /health                 {"now", "speaking", "error", "power": null | "low"}

`gain` 0..1 is applied to the samples here: the Pi's amixer crashed on every call (2026-11-28), and the
level then lives in one place, the admin page. Standard library only, Python 3.7+."""
import array
import base64
import http.server
import io
import ipaddress
import json
import math
import os
import queue
import subprocess
import tempfile
import threading
import time
import wave

PORT = int(os.environ.get("SPEAKER_PORT", "8086"))
DEV = os.environ.get("SPEAKER_DEV", "default")
MAX_WAIT = 30.0               # s: a start time further away is a clock mistake, not a plan
MAX_BODY = 30 * 1024 * 1024


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def scaled(wav, gain):
    """The wav with its level changed (16-bit), and its length in seconds."""
    with wave.open(io.BytesIO(wav)) as w:
        ch, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        data = w.readframes(w.getnframes())
    if width == 2 and gain < 0.999:
        s = array.array("h", data[:len(data) // 2 * 2])
        data = array.array("h", [int(v * gain) for v in s]).tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(data)
    return out.getvalue(), len(data) / float(ch * width * rate)


def tones():
    rate, s = 24000, array.array("h")
    for hz in (660, 880):
        n = int(rate * 0.35)
        for i in range(n):
            edge = min(1.0, i / 400.0, (n - i) / 400.0)
            s.append(int(14000 * edge * math.sin(2 * math.pi * hz * i / rate)))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(s.tobytes())
    return out.getvalue()


class Player:
    def __init__(self):
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.min_gen, self.proc, self.busy_now, self.last_error = 0, None, False, None
        threading.Thread(target=self._run, daemon=True).start()

    def put(self, gen, wav, at, gain):
        if gen < self.min_gen:
            return False
        data, dur = scaled(wav, gain)
        self.q.put((gen, data, dur, at))
        return True

    def stop(self, gen):
        with self.lock:
            self.min_gen = max(self.min_gen, gen)
            if self.proc:
                self.proc.kill()

    def busy(self):
        return self.busy_now or not self.q.empty()

    def _run(self):
        while True:
            gen, data, dur, at = self.q.get()
            self.busy_now, path = True, None
            try:
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                    f.write(data)
                    path = f.name
                if at and at - time.time() < MAX_WAIT:
                    while time.time() < at and gen >= self.min_gen:
                        time.sleep(min(0.02, max(0.001, at - time.time())))
                with self.lock:
                    if gen < self.min_gen:
                        continue
                    proc = self.proc = subprocess.Popen(["aplay", "-q", "-D", DEV, "--buffer-time=120000", path],
                                                        stderr=subprocess.PIPE)
                try:
                    err = proc.communicate(timeout=dur + 10)[1]
                except subprocess.TimeoutExpired:        # a stuck device must not block the queue for good
                    proc.kill()
                    proc.communicate()
                    raise RuntimeError("aplay hung")
                # -9: cut by stop()
                self.last_error = None if proc.returncode in (0, -9) else err.decode("utf-8", "replace").strip()[:200]
                if self.last_error:
                    log("play:", self.last_error)
            except Exception as e:
                self.last_error = str(e)[:200]
                log("play:", e)
            finally:
                self.proc, self.busy_now = None, False
                if path:
                    try:
                        os.remove(path)
                    except OSError:
                        pass


PLAYER = Player()


def power():
    """A Raspberry Pi short of power now (its sound ticks and SD cards suffer): "low"; None elsewhere."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2).stdout
        return "low" if int(out.decode().strip().split("=")[1], 16) & 1 else None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _home(self):
        ip = ipaddress.ip_address(self.client_address[0])
        return ip.is_private or ip.is_loopback

    def do_GET(self):
        if not self._home():
            return self._json(403, {"error": "home network only"})
        if self.path == "/time":
            return self._json(200, {"now": time.time()})
        if self.path == "/health":
            return self._json(200, {"ok": True, "now": time.time(), "speaking": PLAYER.busy(),
                                    "error": PLAYER.last_error, "power": power()})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._home():
            return self._json(403, {"error": "home network only"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._json(413, {"error": "too big"})
            b = json.loads(self.rfile.read(n) or b"{}")
            gain = min(1.0, max(0.0, float(b.get("gain", 1.0))))
            if self.path == "/speech":
                return self._json(200, {"queued": PLAYER.put(int(b["gen"]), base64.b64decode(b["wav"]), b.get("at"), gain)})
            if self.path == "/speech/stop":
                PLAYER.stop(int(b["gen"]))
                return self._json(200, {"ok": True})
            if self.path == "/test":
                return self._json(200, {"queued": PLAYER.put(PLAYER.min_gen, tones(), None, gain)})
        except (KeyError, ValueError, TypeError, EOFError, wave.Error) as e:
            return self._json(400, {"error": str(e)})
        self._json(404, {"error": "not found"})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    log("speaker on :%d, %s" % (PORT, DEV))
    Server(("0.0.0.0", PORT), Handler).serve_forever()

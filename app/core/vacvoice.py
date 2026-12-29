"""The robot vacuum as one of Eva's speakers, in its own voice (user, 2026-12-07).

A speaker of kind "vacuum" in speakers.json (core/speakers.py), its url the robot's Valetudo:

    {"id": "vacuum", "name": "Пылесос", "kind": "vacuum", "url": "http://192.168.0.40", "on": true,
     "volume": 90, "lead_ms": 0, "delay_ms": 0}

The robot has an ALSA card but no player a shell can run, and no Python: each sentence is made in the
vacuum's voice (the private profile's vacuum.voice, a say.tts spec; Eva's own voice without it), turned into
22050 Hz mono like its stock sounds, put on the robot over ssh as /mnt/data/voice/say/eva_live.wav, findme.wav
pointed at it (/mnt/data/voice/say.sh) and played by Valetudo's Locate - the robot starts the sound within
~1 ms of the call (its event log, 2026-12-07). A sentence cannot be cut once it plays; stop() drops the rest.
The ssh connection is kept open between sentences (ControlMaster): a new one costs ~0.4 s on the robot.

    "vacuum": {..., "voice": {"engine": "elevenlabs", "voice": "<voice id>", "model": "eleven_v4"}}
"""
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import wave

import numpy as np

from core.util import log

KEY = "/var/lib/eva/vacuum_key"
RATE = 22050                      # its stock sounds and voice pack
SAY_DIR = "/mnt/data/voice/say"
LOCK = threading.Lock()           # one sound at a time on the robot: Eva's sentences and the rescue phrases (core/vacrescue.py)
MUTE = "/var/lib/eva/vacuum-mute.json"   # {"on", "volume": what it had before}
VOLUME = "/capabilities/SpeakerVolumeControlCapability"
_mute_lock = threading.Lock()
_q = queue.Queue()
_state = {"min_gen": 0, "thread": None, "error": None, "speaking": False}


def _vac():
    from core import vacuum
    return vacuum


def ssh_cmd(cmd):
    """The ssh command line for `cmd` on the robot, or None. Host keys are new after each of its boots: none pinned."""
    host = _vac().conf().get("ssh")
    if not host or not os.path.exists(KEY):
        return None
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa", "-o", "HostKeyAlgorithms=+ssh-rsa",
            "-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/eva-vac-%C", "-o", "ControlPersist=600",
            "-i", KEY, host, cmd]


def ssh(cmd, data=None, timeout=15):
    """-> the command's output on the robot, or None."""
    c = ssh_cmd(cmd)
    if not c:
        return None
    try:
        r = subprocess.run(c, input=data, capture_output=True, timeout=timeout)
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"vacuum voice: ssh: {e}")
        return None


def to_robot(path, gain=1.0):
    """A wav -> bytes of a 16-bit mono 22050 Hz wav at `gain` (its stock sounds' format), and its length in s."""
    with wave.open(path) as w:
        rate, ch, width, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        raise ValueError(f"{width * 8}-bit wav")
    x = np.frombuffer(raw, "<i2").astype(np.float32)
    if ch > 1:
        x = x.reshape(-1, ch).mean(1)
    if rate != RATE:
        if rate > RATE:                                   # a short moving average first: no aliasing hiss
            k = int(round(rate / RATE))
            x = np.convolve(x, np.ones(k) / k, "same")
        t = np.arange(int(len(x) * RATE / rate)) * (rate / RATE)
        x = np.interp(t, np.arange(len(x)), x)
    y = np.clip(x * gain, -32768, 32767).astype("<i2")
    with tempfile.SpooledTemporaryFile() as f:
        with wave.open(f, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(y.tobytes())
        f.seek(0)
        return f.read(), len(y) / RATE


def muted():
    return bool(_vac()._jread(MUTE, {}).get("on"))


def mute(on):
    """The robot's whole sound off / back to what it was (user, 2026-12-29: «общий mute для него»): its own phrases,
    Eva's words through it, «где ты?». The robot first: when it does not answer, nothing is noted."""
    with _mute_lock:
        old = _vac()._jread(MUTE, {})
        now = int((_vac()._call(VOLUME) or {}).get("volume") or 0)
        vol = now or int(old.get("volume") or 90)
        _vac()._call(VOLUME, {"action": "set_volume", "value": 0 if on else vol})
        with open(MUTE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"on": bool(on), "volume": vol}, f)
        os.replace(MUTE + ".tmp", MUTE)
    log(f"vacuum: sound {'off' if on else 'on'} (volume {vol})")


def keep_mute():
    """Muted stays muted: a sound that came back by itself (a reset, Valetudo's own page) goes off again."""
    if not muted():
        return
    with _mute_lock:
        if muted() and (_vac()._call(VOLUME) or {}).get("volume"):
            _vac()._call(VOLUME, {"action": "set_volume", "value": 0})
            log("vacuum: its sound had come back while muted - off again")


def voice():
    v = _vac().conf().get("voice")
    return dict(v) if isinstance(v, dict) and v.get("engine") else None


def put(gen, text, wav, gain=1.0, at=None):
    """Queue a sentence of reply `gen`: `wav` is Eva's own, used when the vacuum has no voice of its own.
    `at`: when to start (our clock), None - as soon as it is ready."""
    _q.put((gen, text, wav, gain, at))
    if not (_state["thread"] and _state["thread"].is_alive()):
        _state["thread"] = threading.Thread(target=_run, daemon=True)
        _state["thread"].start()


def stop(gen):
    """Sentences of replies older than `gen` are dropped (the one playing finishes: Locate cannot be cut)."""
    _state["min_gen"] = max(_state["min_gen"], gen)


def _run():
    import say
    while True:
        gen, text, wav, gain, at = _q.get()
        if gen < _state["min_gen"]:
            continue
        try:
            spec = voice()
            if spec:
                wav = say.tts(text, spec)
            data, dur = to_robot(wav, gain)
        except Exception as e:
            _state["error"] = f"tts: {e}"[:200]
            log(f"vacuum voice: {e}")
            continue
        with LOCK:
            if gen < _state["min_gen"]:
                continue
            if ssh(f"cat > {SAY_DIR}/eva_live.wav && /mnt/data/voice/say.sh eva_live", data) is None:
                _state["error"] = "ssh: the robot did not take the sound"
                log("vacuum voice: the robot did not take the sound")
                continue
            if at:
                while time.time() < at and gen >= _state["min_gen"]:
                    time.sleep(min(0.02, max(0.001, at - time.time())))
            if gen < _state["min_gen"]:
                continue
            try:
                _vac()._call("/capabilities/LocateCapability", {"action": "locate"})
                _state["error"] = None
            except Exception as e:
                _state["error"] = f"locate: {e}"[:200]
                log(f"vacuum voice: locate: {e}")
                continue
            _state["speaking"] = True
            time.sleep(dur + 0.25)                         # its player has no queue: the next sentence after this one
            _state["speaking"] = False


def health():
    """{"ok", "speaking", "error"} for core/speakers.py and the admin page."""
    try:
        st = next((a.get("value") for a in _vac()._call("/state/attributes", timeout=3)
                   if a.get("__class") == "StatusStateAttribute"), None)
    except Exception as e:
        return {"ok": False, "error": f"Valetudo: {e}"[:200]}
    if not _vac().conf().get("ssh") or not os.path.exists(KEY):
        return {"ok": False, "error": "no ssh to the robot (profile vacuum.ssh, the key)"}
    if muted():                                           # Eva's words go to another speaker, not into silence
        return {"ok": False, "status": st, "error": "звук пылесоса выключен"}
    return {"ok": True, "status": st, "speaking": _state["speaking"], "error": _state["error"]}

"""The ear's utterances straight from the hub (services/stt/hear.py), where the
brain runs too (docs/BRAIN-PLAN.md): no trip to the Station and back. Also
"someone is talking now" (hearing on/off), which the brain waits on before it
sends a request away, and the hearing states for the screen.
"""
import json
import queue
import re
import threading
import time
import urllib.request

from core import body, profile
from core.util import log

URL = profile.service("stt").rsplit("/", 1)[0] + "/hear/events"
STATE = {"on": False, "at": 0.0, "active": False}
_phrases = queue.Queue()


OPEN_VERB = re.compile(r"\b(включи|включай|открой|открывай|запусти|запускай|поставь|играй|покажи)\s*$", re.I)


def _rest_of(item):
    """The ear cut one request in two («ева включи» | «четыре», by a wobble of the direction): a piece that ends
    in a bare verb waits for the next piece of the same clip and goes on as one phrase. Apart, the first was taken
    for «включай» - all 230 tracks of the band instead of the album number 4 (2026-12-31 08:52).
    -> the phrases to deliver, in order."""
    span = item.get("audio_span") or [0, None]
    if not (item.get("split") and span[1] is not None and OPEN_VERB.search(item.get("text") or "")):
        return [item]
    try:
        nxt = _phrases.get(timeout=1.0)          # the pieces are sent one right after another
    except queue.Empty:
        return [item]
    if nxt.get("audio") != item.get("audio") or nxt.get("split") != item["split"] + 1 or nxt.get("muted") \
            or not 1 <= len((nxt.get("text") or "").split()) <= 3:
        return [item] + _rest_of(nxt)
    log(f"one phrase again: {item['text']!r} + {nxt['text']!r}")
    return [dict(item, text=f"{item['text']} {nxt['text']}", end=nxt.get("end"),
                 dur=round((item.get("dur") or 0) + (nxt.get("dur") or 0), 2),
                 audio_span=[span[0], (nxt.get("audio_span") or [0, None])[1]])]


def _worker(on_phrase):
    """The utterances one after another, in the order the ear made them: a thread
    each let the second part of a split phrase into the memory before the first
    (a book read aloud, 2026-11-25)."""
    while True:
        for item in _rest_of(_phrases.get()):
            try:
                on_phrase(item)
            except Exception as e:
                log(f"phrase failed: {e!r}")


def mark_echo(item, flag="echo"):
    """Her own voice in this clip (the dialog's verdict): the hub marks the clip, the
    admin page shows it as «Ева (эхо)» at once. In a thread: the dialog never waits."""
    audio = item.get("audio")
    if not audio or not STATE["active"]:
        return

    def post():
        try:
            req = urllib.request.Request(URL.rsplit("/", 1)[0] + "/echo", data=json.dumps({"audio": audio, "flag": flag}).encode(),
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:
            log(f"mark echo {audio}: {e}")
    threading.Thread(target=post, daemon=True).start()


def hearing():
    """A phrase is being heard right now (a stale "on" expires: a lost "off")."""
    return STATE["on"] and time.time() - STATE["at"] < 30


def listen(on_phrase):
    STATE["active"] = True
    while True:
        try:
            with urllib.request.urlopen(URL, timeout=40) as r:
                log("hub ear: connected")
                for line in r:
                    line = line.decode("utf-8", "replace").strip()
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    kind = ev.get("type")
                    if kind == "utterance":
                        _phrases.put(ev["item"])
                    elif kind == "emotion":
                        # a phrase's speech emotion, 1-2 s after it: the emotion listeners
                        from core import listeners
                        listeners.emotion(ev)
                    elif kind == "name":
                        if ev.get("call"):
                            # her name alone and a pause (ear_stream CALL_PAUSE): she was called - the ring now
                            import dialog
                            dialog.called_by_ear(ev)
                        if ev.get("tv", True):
                            # her name over a video on the TV, whoever said it: the TV's sound down first
                            import library
                            library.tv_duck()
                    elif kind == "hearing":
                        STATE.update(on=bool(ev.get("on")), at=time.time())
                    elif kind == "ui":
                        # from the ear: what it hears, for the screen only - never the LED ring
                        # (the hub's "held" is any phrase with an open end, the TV's too)
                        e = {"type": "hear", "state": ev["state"], "source": "ear"}
                        if ev.get("text"):
                            e["text"] = ev["text"]
                        body.ui(e)
        except Exception as e:
            log("hub ear:", e)
            time.sleep(2)


def start(on_phrase):
    threading.Thread(target=_worker, args=(on_phrase,), daemon=True).start()
    threading.Thread(target=listen, args=(on_phrase,), daemon=True).start()

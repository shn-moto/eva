"""Eva's extra speakers (services/speaker on a Raspberry Pi and the like): a sentence goes to the Station
(the main one), to one room, or to all of them at once.

/var/lib/eva/speakers.json, edited on the admin page «Динамики»:
    {"main": "Станция",
     "speakers": [{"id": "kitchen", "name": "Кухня", "url": "http://<host>:8086", "on": true,
                   "volume": 80, "delay_ms": 0, "lead_ms": 700}]}
lead_ms: «knock-knock» before the words, the wake-up of a speaker that mutes itself when quiet (the first syllable was cut, 2026-11-28).
delay_ms: how much later this speaker sounds than the Station (its own latency) - it starts that much earlier.

Together: every device gets the same start moment in its own clock; the offsets are measured here over
HTTP (the shortest of a few round trips). Speech only: music on several speakers drifts over minutes and
needs a player that corrects it (Snapcast), it is not done here.

kind "vacuum": the robot vacuum, its url its Valetudo, speaking in its own voice (core/vacvoice.py, 2026-12-07)."""
import base64
import json
import os
import threading
import time
import urllib.request
import wave

from core import body, vacvoice
from core.util import log

FILE = os.environ.get("EVA_SPEAKERS", "/var/lib/eva/speakers.json")
ALL = {"all", "все", "всё", "всех", "везде", "всюду", "весь дом", "все динамики", "на всех"}
LEAD = 1.0                    # s before a start together: the sound must reach every device (Wi-Fi) first
OFFSET_TTL = 120
_offsets = {}                 # url -> (its clock - ours, s; measured at)
_used = set()                 # urls given a sentence: stop() reaches only these
_next_at = [0.0]
_lock = threading.Lock()


def conf():
    try:
        with open(FILE, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    return c.get("main") or "Станция", [s for s in c.get("speakers", []) if s.get("on", True) and s.get("url")]


def names():
    main, sp = conf()
    return [main] + [s["name"] for s in sp]


def _said(name, w):
    """«на кухне», «кухню», «в детской»: the name in another case (its ending dropped)."""
    n = name.lower()
    return len(n) >= 4 and n[:-2 if len(n) >= 6 else -1] in w


def resolve(where):
    """A room as said -> (the Station too?, [speakers]); None - no such speaker."""
    w = (where or "").strip().lower()
    main, sp = conf()
    if not w or w in ("main", main.lower()):
        return True, []
    if w in ALL:
        return True, sp
    for s in sp:
        if w in (s["id"], s["name"].lower()) or _said(s["name"], w):
            return False, [s]
    if _said(main, w):
        return True, []
    return None


def lead_ms(s):
    if is_vacuum(s):
        return 0.0                  # no knock-knock: its own player, awake
    v = s.get("lead_ms")
    return float(700 if v is None else v)


def _call(url, obj=None, timeout=4):
    data = None if obj is None else json.dumps(obj).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def is_vacuum(s):
    return s.get("kind") == "vacuum"


def own_voice(s):
    """Says the words in a voice of its own: Eva's sentence is not needed for it."""
    return is_vacuum(s) and bool(vacvoice.voice())


def online(s):
    if is_vacuum(s):
        return bool(vacvoice.health().get("ok"))
    try:
        return bool(_call(s["url"] + "/health", timeout=3).get("ok"))
    except (OSError, ValueError):
        return False


def _offset(url):
    """Its clock - ours, s; None - it does not tell its time (away, or an old body)."""
    o = _offsets.get(url)
    if o and time.time() - o[1] < OFFSET_TTL:
        return o[0]
    best = None
    for _ in range(4):
        t0 = time.time()
        try:
            now = _call(url + "/time", timeout=2)["now"]
        except (OSError, ValueError, KeyError):
            break
        t1 = time.time()
        if best is None or t1 - t0 < best[0]:
            best = (t1 - t0, now - (t0 + t1) / 2)
    if best:
        _offsets[url] = (best[1], time.time())
    return best[1] if best else None


def plan(wav, targets):
    """The moment a sentence starts everywhere: {url: start in that device's clock}. The next sentence
    is planned after this one: with each device's own queue they would drift apart."""
    with wave.open(wav) as w:
        dur = w.getnframes() / float(w.getframerate())
    urls = [body.URL] + [s["url"] for s in targets]
    ours = {s["url"] for s in targets if is_vacuum(s)}          # the brain itself starts its sound: our clock
    off = {u: 0.0 if u in ours else _offset(u) for u in urls}
    with _lock:
        at = max(time.time() + LEAD + max(lead_ms(s) for s in targets) / 1000, _next_at[0])
        _next_at[0] = at + dur + 0.15
    lag = {s["url"]: float(s.get("delay_ms") or 0) / 1000 for s in targets}
    return {u: at + o - lag.get(u, 0.0) for u, o in off.items() if o is not None}


def speech(gen, sid, wav, targets, at=None, text=""):
    """To the extra speakers, a thread each: a room that is away never holds the others.
    `wav` may be None when every target speaks in its own voice (made from `text`)."""
    for s in [s for s in targets if is_vacuum(s)]:
        vacvoice.put(gen, text, wav, min(1.0, max(0.0, float(s.get("volume", 90)) / 100)), (at or {}).get(s["url"]))
    targets = [s for s in targets if not is_vacuum(s)]
    if not targets:
        return
    with open(wav, "rb") as f:
        data = base64.b64encode(f.read()).decode()

    def send(s):
        try:
            r = _call(s["url"] + "/speech", {"gen": gen, "id": sid, "wav": data, "at": (at or {}).get(s["url"]),
                                             "lead_ms": lead_ms(s),
                                             "gain": min(1.0, max(0.0, float(s.get("volume", 80)) / 100))}, 10)
            log(f"speaker {s['id']}: " + ("queued" if r.get("queued") else f"not taken: {r}"))
        except (OSError, ValueError) as e:
            log(f"speaker {s['id']}: {e}")
    _used.update(s["url"] for s in targets)
    if len(targets) == 1 and not at:
        send(targets[0])                     # one room: in order, a sentence after a sentence
        return
    for s in targets:
        threading.Thread(target=send, args=(s,), daemon=True).start()


def stop(gen):
    _next_at[0] = 0.0
    vacvoice.stop(gen)

    def cut(u):
        try:
            _call(u + "/speech/stop", {"gen": gen}, 2)
        except (OSError, ValueError):
            pass
    for u in list(_used):
        _used.discard(u)
        threading.Thread(target=cut, args=(u,), daemon=True).start()

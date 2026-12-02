"""When a listener or a camera scenario last fired: per rule, or per person of it.

    "per_person": true   each person has their own pause: Иван greeted today does not keep Маша from being
                         greeted (the user, 2026-12-02). Whose voice or face it was; unknown ones share one turn.
    "daily": true        at most once a calendar day (on top of the pause in seconds)

Kept on disk: a greeting once a day must not come again after a deploy of the brain.

    /var/lib/eva/fired.json   {"listener:<id>": ts, "watcher:<id>|<person>": ts, ...}
"""
import json
import os
import threading
import time

FILE = os.environ.get("EVA_FIRED", "/var/lib/eva/fired.json")
_lock = threading.Lock()
_d = None


def _load():
    global _d
    if _d is None:
        try:
            with open(FILE, encoding="utf-8") as f:
                _d = {k: float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, AttributeError):
            _d = {}
    return _d


def key(kind, x, who=None):
    base = f"{kind}:{x['id']}"
    if not x.get("per_person"):
        return base
    w = (who or "").strip().lower()
    return f"{base}|{w or '?'}"


def last(kind, x, who=None):
    """The last firing for this person (or the rule), 0 - never."""
    with _lock:
        return _load().get(key(kind, x, who), 0.0)


def ready(kind, x, who=None, now=None):
    now = now or time.time()
    t = last(kind, x, who)
    if not t:
        return True
    if x.get("daily") and time.localtime(t)[:3] == time.localtime(now)[:3]:
        return False
    return now - t >= float(x.get("cooldown") or 0)


def mark(kind, x, who=None, now=None):
    now = now or time.time()
    with _lock:
        d = _load()
        d[key(kind, x, who)] = now
        for k in [k for k, v in d.items() if now - v > 8 * 86400]:     # a week of persons is plenty
            del d[k]
        try:
            with open(FILE + ".tmp", "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(FILE + ".tmp", FILE)
        except OSError:
            pass                                    # the pause still holds in memory

"""Sets of ready phrases: {name} in the text of a listener or a camera scenario becomes a random phrase
of that set (user, 2026-12-13: the vacuum grumbles at whoever walks to the kitchen at night). No Claude.

    /var/lib/eva/phrases.json        {"sets": [{"id": "night_kitchen", "name": "...", "phrases": ["...", ...]}]}
                                     edited on the admin page «Фразы», re-read when it changes
    /var/lib/eva/phrases-used.json   {"night_kitchen": ["the oldest said", ..., "the last one"]}

A phrase may hold the rule's own placeholders ({who}, {time}, ...) and, for an ElevenLabs voice, its
emotion tags ([sighs]). Random, but not one of the last said: a plain random choice repeats itself within
a few firings. What was said is on disk, a deploy of the brain does not start the set anew.
"""
import json
import os
import random
import re
import threading

from core.util import log

FILE = os.environ.get("EVA_PHRASES", "/var/lib/eva/phrases.json")
USED = os.environ.get("EVA_PHRASES_USED", "/var/lib/eva/phrases-used.json")
REST = 0.7                    # this share of a set, the last said, waits: the rest is what the choice is made from
TOKEN = re.compile(r"\{([\w-]+)\}")
_lock = threading.Lock()
_state = {"mtime": -1, "sets": {}}


def sets():
    """id -> its phrases."""
    try:
        m = os.stat(FILE).st_mtime_ns
    except OSError:
        m = None
    if m != _state["mtime"]:
        _state["mtime"] = m
        if m is None:
            _state["sets"] = {}
            return _state["sets"]
        try:
            with open(FILE, encoding="utf-8") as f:
                _state["sets"] = {s["id"]: [p for p in s.get("phrases", []) if p.strip()] for s in json.load(f)["sets"]}
            log("phrases: " + (", ".join(f"{k} {len(v)}" for k, v in _state["sets"].items()) or "no sets"))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log(f"phrases: bad file, kept the old ones: {e!r}")
    return _state["sets"]


def pick(name):
    """A random phrase of the set, not one of the last said; None - no such set, or an empty one."""
    with _lock:
        all_ = list(dict.fromkeys(sets().get(name) or []))
        if not all_:
            return None
        try:
            with open(USED, encoding="utf-8") as f:
                used = json.load(f)
        except (OSError, ValueError):
            used = {}
        said = [p for p in used.get(name, []) if p in all_]          # an edited phrase is a new one
        rest = min(len(all_) - 1, round(len(all_) * REST))
        waits = set(said[-rest:]) if rest else set()
        p = random.choice([p for p in all_ if p not in waits])
        used[name] = [s for s in said if s != p] + [p]
        try:
            with open(USED + ".tmp", "w", encoding="utf-8") as f:
                json.dump(used, f, ensure_ascii=False)
            os.replace(USED + ".tmp", USED)
        except OSError as e:
            log(f"phrases: not saved: {e}")
        return p


def fill(text, known=()):
    """-> (the text with a phrase in place of each {set}, [names that are no set and not in `known`, the
    rule's own placeholders]). An unknown one must not be read aloud as it is written: the caller reports it."""
    missing = []

    def one(m):
        if m.group(1) in known:
            return m.group(0)
        p = pick(m.group(1))
        if p is None:
            missing.append(m.group(1))
            return m.group(0)
        return p
    return TOKEN.sub(one, text or ""), missing

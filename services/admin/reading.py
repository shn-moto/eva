"""Reading a list of phrases aloud in front of the Station: a training / test set with known texts.

The page (/read, on a phone) shows one phrase; the ear keeps what it hears as a test set and Eva stays
out of it (services/stt/ear_stream.py TESTSET, renewed by the page's polls). What was heard comes back
to the page at once, with the sound: next, or the same phrase again (2026-12-13: the family's pet names,
which the recogniser had hardly any recordings of).

    KEEP_DIR/read/<list>.json           {"title", "note", "readers": [{"name", "order": [place, ...]}], "places": [...],
                                         "block": phrases per place, "phrases": [...]}
    KEEP_DIR/read/<list>.results.jsonl  {"at", "reader", "place", "k", "text", "heard", "clips": [...], "raw": [...], "forced"}
                                        or {"at", "reader", "k", "drop": true} - the take was not liked
    KEEP_DIR/read/<list>/               the clips: mono as the recogniser got it, -raw7 = the Station's mics
The last line of a reader's phrase counts. The lists are the household's, not in git.
"""
import difflib
import glob
import json
import os
import re
import shutil
import threading
import time
import urllib.request

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

LOG_DIR = os.environ.get("STT_LOG_DIR", "/log")
READ_DIR = os.path.join(os.environ.get("KEEP_DIR", "/keep"), "read")
EAR_URL = os.environ.get("EAR_URL", "http://host.docker.internal:8901")
HERE = os.path.dirname(os.path.abspath(__file__))
TTL = 15                # s: the ear keeps the reading mode so long without a poll
MORE = 1.2              # s after a piece: a pause inside the phrase may have cut it, the rest is still coming
SURE = 0.85             # so much alike: the whole phrase is there, nothing to wait for
ALIKE = 0.5             # letters in common of the text heard and the phrase: lower = something else was said
EARLY = 0.3             # s: a voice that began a little before the page's "now" is still this phrase's
router = APIRouter()
_lock = threading.Lock()


def _ear(seconds):
    req = urllib.request.Request(EAR_URL + "/hear/testset", data=json.dumps({"seconds": seconds}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    except (OSError, ValueError) as e:
        raise HTTPException(502, f"ухо не отвечает: {e}")


def _file(lid, ext=""):
    if not re.fullmatch(r"[\w-]+", str(lid or "")):
        raise HTTPException(400, "нет такого списка")
    return os.path.join(READ_DIR, lid + ext)


def _list(lid):
    try:
        with open(_file(lid, ".json"), encoding="utf-8") as f:
            return json.load(f)
    except OSError:
        raise HTTPException(404, "нет такого списка")


def _phrase(lid, k):
    ph = _list(lid)["phrases"]
    if not 0 <= int(k) < len(ph):
        raise HTTPException(400, "нет такой фразы")
    return ph[int(k)]


def _takes(lid):
    """{reader: {k: the take that counts}}"""
    out = {}
    try:
        with open(_file(lid, ".results.jsonl"), encoding="utf-8") as f:
            for x in f:
                if x.strip():
                    r = json.loads(x)
                    mine = out.setdefault(r["reader"], {})
                    if r.get("drop"):
                        mine.pop(r["k"], None)
                    else:
                        mine[r["k"]] = {k: r.get(k) for k in ("heard", "clips", "place", "forced")}
    except OSError:
        pass
    return out


def _write(lid, line):
    with _lock, open(_file(lid, ".results.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def _when(name):
    """A clip's file name -> when its text was ready, epoch s."""
    day, t = name.split("/")
    return time.mktime(time.strptime(day + t[:6], "%Y-%m-%d%H%M%S")) + int(t[7:10]) / 1000


def _clips(since):
    """The test set's clips whose voice began after `since`: the end of the phrase before is not this one's."""
    out = []
    for day in sorted({time.strftime("%Y-%m-%d", time.localtime(x)) for x in (since, time.time())}):
        for p in glob.glob(os.path.join(LOG_DIR, day, "*.json")):
            name = f"{day}/{os.path.basename(p)[:-5]}"
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}/\d{6}-\d{3}", name) or _when(name) < since:
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue                      # being written
            if d.get("record") and float(d.get("t0") or 0) > since - EARLY:
                out.append({"name": name, "at": _when(name), "text": d.get("text") or ""})
    return sorted(out, key=lambda c: c["at"])


def _heard(clips):
    return " ".join(c["text"] for c in clips if c["text"])


def _letters(t):
    return re.sub(r"[^а-яa-z0-9]", "", t.lower().replace("ё", "е"))


def alike(a, b):
    return difflib.SequenceMatcher(None, _letters(a), _letters(b), False).ratio()


def _best(clips, text):
    """The pieces in a row that are most like the phrase -> (pieces, likeness): somebody else's words before it,
    or a stumble read again after a pause, are left out; of equals the later and the longer."""
    best = ([], 0.0)
    key = (-1.0, 0, 0)
    for i in range(len(clips)):
        for j in range(i + 1, len(clips) + 1):
            near = alike(_heard(clips[i:j]), text)
            if (k := (round(near, 2), j, j - i)) > key:
                key, best = k, (clips[i:j], near)
    return best


@router.get("/read")
def page():
    return FileResponse(os.path.join(HERE, "read.html"), media_type="text/html", headers={"Cache-Control": "no-store"})


@router.get("/api/read/lists")
def lists():
    out = []
    for p in sorted(glob.glob(os.path.join(READ_DIR, "*.json"))):
        lid = os.path.basename(p)[:-5]
        out.append(dict(_list(lid), id=lid, takes=_takes(lid)))
    return {"lists": out}


@router.post("/api/read/stop")
def stop():
    _ear(0)
    return {"ok": True}


@router.post("/api/read/poll")
async def poll(request: Request):
    """{"list", "k", "since"} -> keeps the reading mode on; with `since` also what was heard from then on.
    ready: the phrase is whole, no more pieces are expected; ok: it is the phrase asked for."""
    b = await request.json()

    def work():
        st = _ear(TTL)
        out = {"now": time.time(), "connected": st.get("connected"), "speaking": st.get("speaking")}
        if b.get("since"):
            cl = _clips(float(b["since"]))
            mine, near = _best(cl, _phrase(b["list"], b["k"]))
            out.update(heard=_heard(mine) if cl else None, ok=near >= ALIKE,
                       ready=bool(cl) and (near >= SURE or (not st.get("speaking") and time.time() - cl[-1]["at"] > MORE)))
        return out
    return await run_in_threadpool(work)


@router.post("/api/read/take")
async def take(request: Request):
    """{"list", "k", "reader", "place", "since", "forced"}: the clips heard since are this phrase."""
    b = await request.json()

    def work():
        text = _phrase(b["list"], b["k"])
        cl, _ = _best(_clips(float(b["since"])), text)
        if not cl:
            raise HTTPException(409, "записи ещё нет")
        to = _file(b["list"])
        os.makedirs(to, exist_ok=True)
        clips, raws = [], []
        for c in cl:
            day, n = c["name"].split("/")
            flat = f"{day}_{n}"
            shutil.copy2(os.path.join(LOG_DIR, day, n + ".wav"), os.path.join(to, flat + ".wav"))
            clips.append(flat)
            # the raw mics are written right after the mono, under their own time
            raw = [p for p in glob.glob(os.path.join(LOG_DIR, day, "*-raw7.wav"))
                   if -0.05 <= _when(f"{day}/{os.path.basename(p)[:10]}") - c["at"] < 1.0]
            if raw:
                shutil.copy2(min(raw), os.path.join(to, flat + "-raw7.wav"))
                raws.append(flat + "-raw7")
        line = {"at": round(time.time(), 1), "reader": str(b.get("reader") or ""), "place": str(b.get("place") or ""), "k": int(b["k"]),
                "text": text, "heard": _heard(cl), "clips": clips, "raw": raws, "forced": bool(b.get("forced"))}
        _write(b["list"], line)
        return {"take": {k: line[k] for k in ("heard", "clips", "place", "forced")}}
    return await run_in_threadpool(work)


@router.post("/api/read/drop")
async def drop(request: Request):
    """{"list", "k", "reader"}: the take was not liked; its sound stays in the folder, it counts no more."""
    b = await request.json()
    _phrase(b["list"], b["k"])
    _write(b["list"], {"at": round(time.time(), 1), "reader": str(b.get("reader") or ""), "k": int(b["k"]), "drop": True})
    return {"ok": True}


@router.get("/api/read/audio/{lid}/{name}.wav")
def audio(lid: str, name: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{6}-\d{3}", name):
        raise HTTPException(404)
    p = os.path.join(_file(lid), name + ".wav")
    if not os.path.exists(p):
        raise HTTPException(404)
    return FileResponse(p, media_type="audio/wav")

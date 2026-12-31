"""The media library for Eva: the hub's folders of video and music as tiles, posters cut from the files, and playback on a
DLNA renderer (a TV's own player: it decodes, the Station does nothing - tools/dlna_poc.py, 2026-11-27).

Settings: SETTINGS (json, written by the admin page «Ресурсы»):
    {"video_roots": ["/home/<user>/Videos", ...], "music_roots": ["/media"],
     "renderer": {"name": "...", "url": "http://<tv>:<port>/<desc>.xml"}}

    GET /library/list?kind=video|music[&dir=<path>] -> {"dir","parent","items":[{"name","path","folder","poster","count"}]}
    GET /library/find?kind=..&q=<words>  -> the same items: folders and files whose name holds the words
    GET /library/files?kind=..&dir=<p>  -> [path]: every file under the folder, in order (a whole album / series);
                                           &names=1 (music) -> [{"path","name"}], the name as on the tiles
    GET /library/poster?kind=..&path=<p> -> image: a film's frame / a track's embedded cover; a folder: its
                                            cover.jpg (poster.jpg, folder.jpg) or its first file's
    GET /video/f/<token>.<ext>       -> the file itself with Range (what the renderer fetches)
    GET /video/t/<token>.ts          -> the film remuxed live: video as it is, the sound made MP2 (MPEG-TS),
                                        a start time by DLNA TimeSeekRange (npt=) or by a byte Range
    GET /dlna/renderers              -> [{"name","url"}]: MediaRenderers answering SSDP
    GET /dlna/play?path=<p>[&all=1][&renderer=<url>][&from=ask|resume|start]
                                     -> a film, or the folder from it on, as a series. from=ask: a film (or a
                                        series' episode) stopped midway is not started - {"ask": true, "title",
                                        "pos", "dur"} comes back and the caller asks «продолжить или сначала»;
                                        from=resume: from that place; start / absent: from the beginning
    GET /dlna/control?action=pause|resume|stop|next|previous|seek[&to=hh:mm:ss]
    GET /dlna/state                  -> {"state","title","index","count","pos","dur","renderer"}
    GET /dlna/profile[?renderer=<u>] -> the renderer's profile (renderers/*.json) and what it says about itself
    GET /dlna/power                  -> {"on": true|false|null, "name"}: the chosen TV answers on the network
    GET /dlna/key?name=back          -> a key of the TV's own remote, by its profile
    GET /dlna/duck?on=1&s=6          -> the TV's sound down while she is called over a video (on=0: back)
"""
import base64
import hashlib
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

import lounge

SETTINGS = os.environ.get("MEDIA_SETTINGS", "/settings/media.json")
CACHE = os.environ.get("CACHE_DIR", "/cache")
POSTERS = os.path.join(CACHE, "posters")
SELF = os.environ.get("SELF_URL", "")          # how the renderer reaches this service: http://<hub>:8904
VIDEO_EXT = (".mkv", ".mp4", ".avi", ".mpg", ".mpeg", ".ts", ".m4v", ".mov", ".wmv", ".webm")
AUDIO_EXT = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac")
EXT = {"video": VIDEO_EXT, "music": AUDIO_EXT}
MIME = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4", ".avi": "video/avi",
        ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".ts": "video/vnd.dlna.mpeg-tts", ".mov": "video/quicktime",
        ".wmv": "video/x-ms-wmv", ".webm": "video/webm"}
COVERS = ("poster.jpg", "cover.jpg", "folder.jpg", "poster.png", "cover.png")


def err(msg):
    print(time.strftime("%H:%M:%S"), "video:", msg, file=sys.stderr, flush=True)


RESUME = os.path.join(os.path.dirname(SETTINGS), "resume.json")
RESUME_MIN = 120          # stopped in the first minutes: nothing to continue
RESUME_TAIL = 300         # in the last minutes (the credits): watched
RESUME_BACK = 5           # resumed a few seconds before the place: the sentence cut by the stop is heard again
RESUME_DAYS = 90
_rlock = threading.Lock()


def _resume_all():
    try:
        return json.load(open(RESUME, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember(path, pos, dur):
    """Where a film stopped, kept on disk (it outlives a restart and a TV switched off mid-film): opened
    again it is asked «продолжить или сначала», as players do (user, 2026-12-10: after a stop Clayface and
    Toy Story 5 started from 0 and were wound on by hand). Saved while it plays, not only on «стоп»."""
    if not path:
        return
    with _rlock:
        r = _resume_all()
        if pos < RESUME_MIN:
            # started again from the beginning: the old place stays until this run passes it - a stray
            # «сначала» must not lose it
            return
        if not (dur and pos > dur - RESUME_TAIL):
            r[path] = {"pos": round(pos), "dur": round(dur or 0), "at": round(time.time())}
        elif r.pop(path, None) is None:
            return
        cut = time.time() - RESUME_DAYS * 86400
        r = dict(sorted(((k, v) for k, v in r.items() if v.get("at", 0) > cut), key=lambda kv: kv[1]["at"])[-300:])
        try:
            tmp = RESUME + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(r, f, ensure_ascii=False, indent=1)
            os.replace(tmp, RESUME)
        except OSError as e:
            err(f"resume not saved: {e}")


def resume_point(q):
    """-> (index in the queue, {"pos","dur"}) of the film to continue: the newest stop among them."""
    r = _resume_all()
    best = max(((i, r[f]) for i, f in enumerate(q) if f in r), key=lambda x: x[1]["at"], default=None)
    return best if best else (None, None)


def settings():
    try:
        return json.load(open(SETTINGS, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def roots(kind="video"):
    s = settings()
    r = s.get(f"{kind}_roots") or ([] if kind == "video" else ["/media"])
    return [os.path.realpath(x) for x in r if os.path.isdir(x)]


def inside(path, kind="video"):
    """The path, real, if it lies under one of the roots - else None (nothing outside is served)."""
    if not path:
        return None
    p = os.path.realpath(path)
    return p if any(p == r or p.startswith(r + os.sep) for r in roots(kind)) else None


def _natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _films(d, kind="video"):
    try:
        names = os.listdir(d)
    except OSError:
        return []
    return sorted((n for n in names if n.lower().endswith(EXT[kind]) and not n.startswith(".")), key=_natural)


def _count(d, kind="video", depth=3):
    n = len(_films(d, kind))
    if depth:
        try:
            for x in os.scandir(d):
                if x.is_dir() and not x.name.startswith("."):
                    n += _count(x.path, kind, depth - 1)
        except OSError:
            pass
    return n


TAGS = os.path.join(CACHE, "tags.json")
_tags, _tlock = {}, threading.Lock()


def _tag_titles(paths):
    """path -> the title in its tags ("" - none), read once and kept on disk while the file is the same."""
    with _tlock:
        if not _tags:
            try:
                _tags.update(json.load(open(TAGS, encoding="utf-8")))
            except (OSError, ValueError):
                pass
    key, need = {}, []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            continue
        key[p] = f"{int(st.st_mtime)}:{st.st_size}"
        if (_tags.get(p) or [None])[0] != key[p]:
            need.append(p)

    def read(p):
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=title:stream_tags=title", "-of", "json", p],
                               capture_output=True, text=True, timeout=15)
            j = json.loads(r.stdout or "{}")
        except (OSError, ValueError, subprocess.SubprocessError):
            return p, None
        for t in [j.get("format") or {}] + (j.get("streams") or []):
            for k, v in (t.get("tags") or {}).items():
                if k.lower() == "title" and v.strip():
                    return p, " ".join(v.split())
        return p, ""
    if need:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(6) as pool:
            got = list(pool.map(read, need))
        with _tlock:
            _tags.update({p: [key[p], t] for p, t in got if t is not None})
            try:
                tmp = TAGS + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(_tags, f, ensure_ascii=False)
                os.replace(tmp, TAGS)
            except OSError as e:
                err(f"tags not saved: {e}")
    return {p: (_tags.get(p) or [None, ""])[1] for p in paths}


def _short(stems):
    """File names of one folder without what they all share: «02_artist_-_album_-_song» x15 looked alike on the
    tiles (user, 2026-12-31). The song - the last part - first, a differing middle after it."""
    def most(flags):
        return len(flags) >= 3 and sum(flags) * 2 > len(flags)
    names = [" ".join(s.replace("_", " ").split()) for s in stems]
    sep = r"\s+-+\s+" if sum(" - " in n for n in names) * 2 > len(names) else r"\s*-+\s*"
    parts = [[x for x in re.split(sep, n) if x.strip()] or [n] for n in names]
    lead = re.compile(r"^\d{1,3}(?:[.)\s]+|$)")
    for _ in range(6):
        if most([len(p) > 1 and bool(re.fullmatch(r"\d{1,3}\.?", p[0])) for p in parts]):
            parts = [p[1:] if len(p) > 1 and re.fullmatch(r"\d{1,3}\.?", p[0]) else p for p in parts]
            continue
        if most([bool(lead.match(p[0])) and lead.sub("", p[0]) != "" for p in parts]):
            parts = [[lead.sub("", p[0]) or p[0]] + p[1:] for p in parts]
            continue
        firsts = [p[0].lower() for p in parts if len(p) > 1]
        top = max(set(firsts), key=firsts.count) if firsts else None
        if top is None or not most([len(p) > 1 and p[0].lower() == top for p in parts]):
            break
        parts = [p[1:] if len(p) > 1 and p[0].lower() == top else p for p in parts]
    return [p[-1] + (" · " + " - ".join(p[:-1]) if len(p) > 1 else "") if sep.startswith(r"\s+") else "-".join(p)
            for p in parts]


def names(paths):
    """Music files -> what to call them on the screen: the tag's title, else the file name made short. Titles that
    repeat in a folder («Track 1», the album's name in each) tell nothing: the file names there."""
    tags, out, dirs = _tag_titles(paths), {}, {}
    for p in paths:
        dirs.setdefault(os.path.dirname(p), []).append(p)
    for ps in dirs.values():
        short = dict(zip(ps, _short([os.path.splitext(os.path.basename(p))[0] for p in ps])))
        if len({s.lower() for s in short.values()}) < len(ps):
            short = {p: " ".join(os.path.splitext(os.path.basename(p))[0].replace("_", " ").split()) for p in ps}
        said = [tags[p].lower() for p in ps if tags.get(p)]
        for p in ps:
            t = tags.get(p)
            out[p] = t if t and said.count(t.lower()) == 1 else short[p]
            if not re.search(r"[^\W\d_]", out[p]):              # «01_04»: nothing but numbers left - the file name
                out[p] = os.path.splitext(os.path.basename(p))[0]
    return out


def _named(items, kind):
    if kind == "music":
        got = names([i["path"] for i in items if not i["folder"]])
        for i in items:
            i["name"] = got.get(i["path"]) or i["name"]
    return items


def _item(path, folder, kind):
    name = os.path.basename(path)
    it = {"name": name if folder else os.path.splitext(name)[0], "path": path, "folder": folder,
          "poster": f"/library/poster?kind={kind}&path=" + urllib.parse.quote(path)}
    if folder:
        it["count"] = _count(path, kind)
    return it


def listing(d=None, kind="video"):
    if not d:
        # the roots that hold something; just one - straight into it (two tiles, one of them an empty
        # torrents folder, made «открой первую» a needless step, 2026-11-27)
        full = [r for r in roots(kind) if _count(r, kind)]
        if len(full) == 1:
            return listing(full[0], kind)
        return {"kind": kind, "dir": "", "parent": None, "items": [_item(r, True, kind) for r in full]}
    p = inside(d, kind)
    if not p or not os.path.isdir(p):
        return {"error": "нет такой папки"}
    dirs = sorted((x.path for x in os.scandir(p) if x.is_dir() and not x.name.startswith(".")
                   and _count(x.path, kind)), key=lambda s: _natural(os.path.basename(s)))
    items = [_item(x, True, kind) for x in dirs] + [_item(os.path.join(p, f), False, kind) for f in _films(p, kind)]
    parent = "" if p in roots(kind) else os.path.dirname(p)
    # warm the tiles' posters in the background (a film's frame takes ~1 s to cut)
    threading.Thread(target=lambda: [poster(i["path"], kind) for i in items[:40]], daemon=True).start()
    return {"kind": kind, "dir": p, "parent": parent, "items": _named(items, kind)}


def files(d, kind="video"):
    p = inside(d, kind)
    if not p or not os.path.isdir(p):
        raise ValueError("нет такой папки")
    return [os.path.join(r, f) for r, ds, fs in sorted(os.walk(p), key=lambda t: _natural(t[0]))
            for f in sorted((f for f in fs if f.lower().endswith(EXT[kind]) and not f.startswith(".")), key=_natural)]


def find(q, kind="video"):
    words = [w for w in q.lower().split() if w]
    out = []
    for r in roots(kind):
        for root, dirs, files in os.walk(r):
            dirs[:] = sorted((x for x in dirs if not x.startswith(".")), key=_natural)
            for x in dirs + sorted((f for f in files if f.lower().endswith(EXT[kind])), key=_natural):
                if all(w in x.lower() for w in words):
                    p = os.path.join(root, x)
                    if os.path.isdir(p) and not _count(p, kind):
                        continue
                    out.append(_item(p, os.path.isdir(p), kind))
            if len(out) > 40:
                break
    return {"kind": kind, "dir": None, "parent": None, "query": q, "items": _named(out[:40], kind)}


def duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       capture_output=True, text=True, timeout=30)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


_vcache = {}


def vinfo(path):
    """(codec, width) of the film's video, cached."""
    if path not in _vcache:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name,width", "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
        c, _, w = r.stdout.strip().partition(",")
        _vcache[path] = (c, int(w) if w.strip().isdigit() else 0)
    return _vcache[path]


_kcache = {}


def keyframe_before(path, t):
    """The last keyframe at or before t, s: a copied video can start only there."""
    key = (path, round(t, 1))
    if key not in _kcache:
        r = subprocess.run(["ffprobe", "-v", "error", "-fflags", "+genpts", "-select_streams", "v:0",
                            "-show_entries", "packet=dts_time,pts_time,flags", "-of", "csv=p=0",
                            "-read_intervals", f"{max(0.0, t - 20):.2f}%{t + 0.05:.2f}", path],
                           capture_output=True, text=True, timeout=30)
        ks = []
        for line in r.stdout.splitlines():
            f = line.split(",")
            if len(f) >= 3 and f[-1].startswith("K"):
                v = next((x for x in f[:-1] if re.fullmatch(r"[\d.]+", x)), None)
                if v and float(v) <= t + 0.05:
                    ks.append(float(v))
        _kcache[key] = max(ks) if ks else t
    return _kcache[key]


# a resumed / sought stream re-encoded so it starts on the very frame (a copy starts only on a keyframe: 1-8 s
# earlier in an XviD film - the remote's pause at 0:30 came back at ~0:20, 2026-12-04). Only light video
# (SD/HD-ready MPEG-4, H.264 up to 1280); anything heavier is copied from the keyframe before the point.
# MPEG-4 (XviD / DivX) goes out as H.264, from the film's start too: re-encoded to mpeg4 the stream was clean,
# yet the Vestel TV ran it fast, picture and sound apart (2026-12-10; 2026-12-24: 136 s of film in 83 s).
H264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-g", "50"]
EXACT = {"mpeg4": H264, "h264": H264}
EXACT_MAX_W = 1280


_plock = threading.Lock()
_pbusy = {}


def poster(path, kind="video"):
    """A jpg for the tile: the folder's own cover, else a frame ~10% into the film (titles skipped,
    at most 10 min in) or a track's embedded cover; a folder without a cover shows its first file's.
    -> file or None."""
    p = inside(path, kind)
    if not p:
        return None
    if os.path.isdir(p):
        names = {n.lower(): n for n in os.listdir(p)}
        for c in COVERS:
            if c in names:
                return os.path.join(p, names[c])
        for f in _films(p, kind)[:3]:
            got = poster(os.path.join(p, f), kind)
            if got:
                return got
        # the first album may have no cover while the next ones do (2026-12-30: five artists stood bare);
        # not all of them: each bare one costs a few ffmpeg runs
        subs = [x.path for x in sorted(os.scandir(p), key=lambda e: _natural(e.name))
                if x.is_dir() and not x.name.startswith(".") and _count(x.path, kind)]
        return next((got for got in (poster(x, kind) for x in subs[:6]) if got), None)
    base = os.path.splitext(p)[0]
    for c in (base + ".jpg", base + ".png", base + "-poster.jpg"):
        if os.path.isfile(c):
            return c
    if kind == "music":
        d = os.path.dirname(p)
        names = {n.lower(): n for n in os.listdir(d)}
        for c in COVERS:
            if c in names:
                return os.path.join(d, names[c])
    out = os.path.join(POSTERS, hashlib.sha1(p.encode()).hexdigest() + ".jpg")
    if os.path.isfile(out):
        return out
    with _plock:
        ev = _pbusy.get(out)
        mine = ev is None
        if mine:
            ev = _pbusy[out] = threading.Event()
    if not mine:
        ev.wait(60)
        return out if os.path.isfile(out) else None
    try:
        os.makedirs(POSTERS, exist_ok=True)
        tmp = out + ".tmp.jpg"
        if kind == "music":       # the cover embedded in the track, if it has one
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", p, "-map", "0:v:0", "-frames:v", "1",
                            "-vf", "scale=480:-2", "-q:v", "4", tmp], capture_output=True, timeout=30)
        else:
            at = min(600.0, max(5.0, duration(p) * 0.1))
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.0f}", "-i", p, "-frames:v", "1",
                            "-vf", "scale=480:-2", "-q:v", "4", tmp], capture_output=True, timeout=60)
        if os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
            os.replace(tmp, out)
        return out if os.path.isfile(out) else None
    except (OSError, subprocess.SubprocessError) as e:
        err(f"poster {p}: {e}")
        return None
    finally:
        with _plock:
            _pbusy.pop(out, None)
        ev.set()


def token(path):
    return base64.urlsafe_b64encode(path.encode()).decode().rstrip("=")


def untoken(t):
    t = t.split(".")[0]
    return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4)).decode()


def _self(renderer):
    """This service as the renderer reaches it: SELF_URL, else the hub's own address on the way to it."""
    if SELF:
        return SELF
    host = urllib.parse.urlparse(renderer).hostname
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return f"http://{s.getsockname()[0]}:{os.environ.get('PORT', '8904')}"
    finally:
        s.close()


# The TV's DLNA player plays no AC3 / E-AC3 / DTS - a film had picture and silence; MP2 sounded
# (2026-11-27, TP Vision). Such films go through ffmpeg: the video copied, the sound -> MP2 stereo.
PLAYABLE_AUDIO = tuple(x for x in os.environ.get("DLNA_AUDIO", "mp2,mp3").split(",") if x)
TS_MIME = "video/vnd.dlna.mpeg-tts"


_tracks = {}
CHOSEN = {}    # path -> the audio stream picked on the remote (it plays remuxed: the TV picks no track itself)


def audio_tracks(path):
    """[{"index", "codec", "lang", "title"}] of the file's sound tracks (kept: ffprobe per call is slow)."""
    if path not in _tracks:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                            "stream=index,codec_name,channels:stream_tags=language,title", "-of", "json", path],
                           capture_output=True, text=True, timeout=30)
        try:
            st = json.loads(r.stdout).get("streams") or []
        except ValueError:
            st = []
        _tracks[path] = [{"index": x["index"], "codec": x.get("codec_name"), "channels": x.get("channels"),
                          "lang": (x.get("tags") or {}).get("language", ""), "title": (x.get("tags") or {}).get("title", "")}
                         for x in st]
    return _tracks[path]


def audio_track(path):
    """(stream index, codec) of the sound to play: the one picked on the remote, else the first Russian
    track, else the first one."""
    st = audio_tracks(path)
    if not st:
        return None, None
    pick = (next((x for x in st if x["index"] == CHOSEN.get(path)), None)
            or next((x for x in st if x["lang"].lower() in ("rus", "ru")), st[0]))
    return pick["index"], pick["codec"]


def needs_remux(path):
    if path in CHOSEN:
        return True
    _, codec = audio_track(path)
    return bool(codec) and codec not in PLAYABLE_AUDIO


def file_url(path, renderer):
    if needs_remux(path):
        return f"{_self(renderer)}/video/t/{token(path)}.ts"
    return f"{_self(renderer)}/video/f/{token(path)}{os.path.splitext(path)[1].lower()}"


def serve_remux(h, tok):
    """The film through ffmpeg (video copied, sound -> MP2) as MPEG-TS. A seek comes as a start
    time (TimeSeekRange.dlna.org: npt=<s>-) or as a byte offset, mapped onto time by the file's size."""
    try:
        p = inside(untoken(tok))
    except (ValueError, UnicodeDecodeError):
        p = None
    if not p or not os.path.isfile(p):
        return h._json(404, {"error": "нет такого файла"})
    dur = duration(p)
    start, ts_hdr = 0.0, None
    # ?t=<s>: a film resumed after our own pause starts there (control: the TV pauses no live stream)
    t0 = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query).get("t", ["0"])[0]
    start = float(t0) if re.fullmatch(r"\d+(\.\d+)?", t0) else 0.0
    # how the TV will count this stream's time (S["base"], watch): from 0 when we started it at ?t=
    # ("add" - always our offset on top), the real time when it asked for npt itself, a guess for bytes
    base, mode = (start, "add") if start else (0.0, None)
    m = re.search(r"npt=([\d.:]+)-", h.headers.get("TimeSeekRange.dlna.org", ""))
    if m:
        v = m.group(1)
        npt = _secs(v) if ":" in v else float(v)
        if start:
            # npt on our ?t= stream is counted from its start, not the film's: npt=0- is "from here"
            ts_hdr = f"npt={npt:.3f}-{max(0.0, dur - start):.3f}/{max(0.0, dur - start):.3f}" if dur else None
            start += npt
        else:
            start, base, mode = npt, 0.0, None
            ts_hdr = f"npt={start:.3f}-{dur:.3f}/{dur:.3f}" if dur else None
    else:
        b = re.match(r"bytes=(\d+)-", h.headers.get("Range", ""))
        if b and int(b.group(1)) > 0 and dur and not start:
            start = dur * int(b.group(1)) / max(1, os.path.getsize(p))
            base, mode = start, "guess"
    start = max(0.0, min(start, max(0.0, dur - 5))) if dur else start
    vcodec = ["-c:v", "copy"]
    codec, width = vinfo(p)
    if codec == "mpeg4" and width <= EXACT_MAX_W:
        vcodec = EXACT[codec]
    elif start > 0:
        if codec in EXACT and width <= EXACT_MAX_W:
            vcodec = EXACT[codec]
        else:
            k = keyframe_before(p, start)
            if mode == "add":
                base = k                  # the TV's 0 is that keyframe: the place stays exact
            start = k
    if S["queue"] and S["queue"][S["index"]] == p:
        S.update(base=base, base_mode=mode)
    h.send_response(200)
    h.send_header("Content-Type", TS_MIME)
    h.send_header("transferMode.dlna.org", "Streaming")
    h.send_header("contentFeatures.dlna.org", "DLNA.ORG_PN=MPEG_TS_HD_NA_ISO;DLNA.ORG_OP=10;DLNA.ORG_CI=1;"
                                              "DLNA.ORG_FLAGS=01700000000000000000000000000000")
    if ts_hdr:
        h.send_header("TimeSeekRange.dlna.org", ts_hdr)
    h.end_headers()
    if h.command == "HEAD":
        return
    aidx, _ = audio_track(p)
    # A copied video starts at the keyframe the demuxer lands on, and ffmpeg lands earlier than the one
    # we found (it moves the target ~0.13 s back for B-frames: before 2325.668 s -> 2319.46 s); the sound,
    # decoded, was cut exactly at -ss - the stream began with 6 s of picture and no sound and the TV kept
    # it silent to the end (2026-12-10, Toy Story 5 after a seek). -noaccurate_seek starts both together.
    # At the film's start no -ss at all: "-ss 0.00" on an AVI "could not seek", the copied picture then began
    # at the second keyframe, 8 s after the sound (2026-12-24).
    seek = []
    if start > 0:
        seek = (["-noaccurate_seek"] if vcodec[1] == "copy" else []) + ["-ss", f"{start:.2f}"]
    # +genpts: an AVI has no timestamps - "first pts and dts value must be set", ffmpeg died at once
    # and the TV hung waiting for the stream (2026-12-02, an XviD + AC3 film)
    ff = subprocess.Popen(["ffmpeg", "-v", "error", "-fflags", "+genpts", *seek, "-i", p, "-map", "0:v:0",
                           "-map", f"0:{aidx}", *vcodec, "-c:a", "mp2", "-b:a", "256k", "-ac", "2",
                           "-ar", "48000", "-f", "mpegts", "pipe:1"], stdout=subprocess.PIPE, stderr=sys.stderr)
    err(f"remux from {start:.1f} s ({vcodec[1]}): {os.path.basename(p)}")
    sent, t0 = 0, time.time()
    split = _stream_limit()          # the renderer's own limit of one stream (its profile), None: none
    try:
        while chunk := ff.stdout.read(188 * 1400):
            h.wfile.write(chunk)
            sent += len(chunk)
            if split and sent >= split:
                split = None
                _split(p, start, sent)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        if ff.poll() is None:
            ff.kill()
        if sent > 100e6:            # the TV's probes of a few MB at every start are not worth a line
            err(f"remux end: {sent / 1e9:.2f} GB in {time.time() - t0:.0f} s from {start:.0f} s")


# A renderer may stop one HTTP stream after so many bytes: the Vestel TV's player at 4 GiB, a 32-bit
# count (2026-12-05: Toy Story 3 stopped at 4516 s with 4 291 965 740 bytes sent = 2^32 less its buffer,
# status OK, no key, no network loss). Its profile says "max_stream_bytes"; a heavy film is cut before
# that and starts again from where the TV is (?t=), a new stream.
def _stream_limit():
    try:
        p, _ = profile_of(S["renderer"]) if S["renderer"] else (None, {})
        return int((p or {}).get("max_stream_bytes") or 0) or None
    except (OSError, ValueError, TypeError):
        return None


def _split(p, start, sent):
    with _slock:
        if not S["queue"] or S["queue"][S["index"]] != p or _restart["timer"] is not None:
            return
        err(f"remux: {sent / 1e9:.2f} GB in one stream (from {start:.0f} s), the renderer's limit:"
            f" a new stream at {S['pos']:.0f} s")
        _schedule_restart(S["pos"], 0.1)


def serve_file(h, tok):
    """The film with Range: the TV seeks and resumes by byte ranges."""
    try:
        p = inside(untoken(tok))
    except (ValueError, UnicodeDecodeError):
        p = None
    if not p or not os.path.isfile(p):
        return h._json(404, {"error": "нет такого файла"})
    size = os.path.getsize(p)
    start, end = 0, size - 1
    m = re.match(r"bytes=(\d*)-(\d*)", h.headers.get("Range", ""))
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start = size - int(m.group(2))
        h.send_response(206)
        h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    else:
        h.send_response(200)
    mime = MIME.get(os.path.splitext(p)[1].lower(), "application/octet-stream")
    h.send_header("Content-Type", mime)
    h.send_header("Accept-Ranges", "bytes")
    h.send_header("Content-Length", str(end - start + 1))
    h.send_header("transferMode.dlna.org", "Streaming")
    h.send_header("contentFeatures.dlna.org", "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000")
    h.end_headers()
    if h.command == "HEAD":
        return
    left = end - start + 1
    try:
        with open(p, "rb") as f:
            f.seek(start)
            while left > 0:
                b = f.read(min(262144, left))
                if not b:
                    break
                h.wfile.write(b)
                left -= len(b)
    except (BrokenPipeError, ConnectionResetError):
        pass


# ---- DLNA: discovery and AVTransport ----
def renderers(wait=3.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.5)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\n"
           "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n").encode()
    for _ in range(2):
        s.sendto(msg, ("239.255.255.250", 1900))
    locs, end = set(), time.time() + wait
    while time.time() < end:
        try:
            d, _ = s.recvfrom(4096)
        except socket.timeout:
            continue
        m = re.search(r"(?im)^location:\s*(\S+)", d.decode(errors="ignore"))
        if m:
            locs.add(m.group(1))
    out = []
    for loc in sorted(locs):
        try:
            x = urllib.request.urlopen(loc, timeout=4).read().decode(errors="replace")
        except OSError:
            continue
        name = (re.search(r"<friendlyName>(.*?)</friendlyName>", x) or [None, loc])[1]
        out.append({"name": html.unescape(name), "url": loc})
        SEEN[html.unescape(name)] = loc
    return out


SEEN = {}    # name -> the description url it last answered from: the TV answers SSDP only now and then


# ---- what the renderer is and how else it is driven: device profiles (2026-12-04) ----
# DLNA plays a file and stops it; it has no "leave your player". A TV that stays on its black player
# screen after Stop (ours did; CEC input switch / keys and an emptied URI were all ignored) needs its own
# remote, and that is per platform. Nothing about a model is in this code: a profile (renderers/*.json
# here, or the same name in <settings dir>/renderers/ which wins) says how to recognise a device from
# what it publishes itself - its DLNA description and its DIAL description - and how to press its keys.
# A renderer no profile matches gets plain DLNA, nothing else. Profile format: renderers/README.md.
PROFILE_DIRS = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "renderers"),
                os.path.join(os.path.dirname(SETTINGS), "renderers")]
_facts = {}      # renderer description url -> (time, facts)
FACTS_TTL = 600  # a TV changes its DIAL port across reboots
FACTS_MISS_TTL = 30  # no DIAL answer: asked again this soon
_away = set()        # renderers that did not answer last time (logged once)


def profiles():
    """name -> profile; a file in the settings dir replaces the shipped one of the same file name."""
    out = {}
    for d in PROFILE_DIRS:
        try:
            names = sorted(f for f in os.listdir(d) if f.endswith(".json"))
        except OSError:
            continue
        for f in names:
            try:
                p = json.load(open(os.path.join(d, f), encoding="utf-8"))
            except (OSError, ValueError) as e:
                err(f"profile {f}: {e}")
                continue
            p.setdefault("name", f[:-5])
            out[f] = p
    return out


def _ssdp(st, host, wait=3.0):
    """The LOCATION urls a host answers an SSDP search for st with."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.5)
    msg = (f'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 2\r\n'
           f'ST: {st}\r\n\r\n').encode()
    for _ in range(2):
        s.sendto(msg, ("239.255.255.250", 1900))
    locs, end = [], time.time() + wait
    while time.time() < end:
        try:
            d, a = s.recvfrom(4096)
        except socket.timeout:
            continue
        m = re.search(r"(?im)^location:\s*(\S+)", d.decode(errors="ignore"))
        if a[0] == host and m and m.group(1) not in locs:
            locs.append(m.group(1))
    s.close()
    return locs


def facts(desc_url):
    """What the renderer says about itself: host, its DLNA description (dmr: the whole text, and its
    friendlyName / manufacturer / modelName / modelNumber / modelDescription), and its DIAL server if it
    has one (dial_dd: the description, dial_apps: the Application-URL, dial_model)."""
    hit = _facts.get(desc_url)
    # no DIAL answer is kept briefly only: an SSDP reply lost once left the TV without its profile
    # (no Back after Stop) for the whole TTL (2026-12-04, right after a restart of the service)
    if hit and time.time() - hit[0] < (FACTS_TTL if "dial_dd" in hit[1] else FACTS_MISS_TTL):
        return hit[1]
    host = urllib.parse.urlparse(desc_url).hostname or ""
    f = {"host": host, "renderer": desc_url}
    try:
        x = urllib.request.urlopen(desc_url, timeout=5).read().decode(errors="replace")
        f["dmr"] = x
        for k in ("friendlyName", "manufacturer", "modelName", "modelNumber", "modelDescription"):
            m = re.search(rf"<{k}>(.*?)</{k}>", x, re.S)
            if m:
                f[k] = html.unescape(m.group(1).strip())
        _away.discard(desc_url)
    except OSError as e:
        # the TV is off: said once, not searched by SSDP (6 s) and not kept - asked again it may be on.
        # 2338 such lines in one night (2026-12-12)
        if desc_url not in _away:
            _away.add(desc_url)
            err(f"facts {desc_url}: {e} (said once until it answers)")
        return f
    locs = _ssdp("urn:dial-multiscreen-org:service:dial:1", host)
    if not locs:
        locs = _ssdp("urn:dial-multiscreen-org:service:dial:1", host)     # UDP: once more before giving up
    for loc in locs:
        # just switched on the TV names itself 127.0.0.1 (each start, 2026-12-11/12): it is the host that answered
        loc = re.sub(r"//127\.0\.0\.1\b", f"//{host}", loc)
        try:
            with urllib.request.urlopen(loc, timeout=4) as r:
                f["dial_dd"] = r.read().decode(errors="replace")
                f["dial_apps"] = re.sub(r"//127\.0\.0\.1\b", f"//{host}", r.headers.get("Application-URL") or "")
            m = re.search(r"<modelName>(.*?)</modelName>", f["dial_dd"], re.S)
            f["dial_model"] = m.group(1).strip() if m else ""
            break
        except OSError as e:
            err(f"dial {loc}: {e}")
    _facts[desc_url] = (time.time(), f)
    return f


_power = {"ssdp": 0.0}


def power():
    """Is the chosen TV on: its renderer answers on the network. The brain's slideshow runs only for
    a TV that is on. HDMI says "connected" while it sleeps, and its CEC went silent - no answer to
    anything, on or off, after it answered "on" a few days before (2026-12-09); asleep it is not
    on the network at all. A TV moved to another address is looked for by SSDP under its name,
    at most once a minute. -> True / False / None (no TV chosen)."""
    saved = settings().get("renderer") or {}
    if not saved.get("url"):
        return None
    try:
        urllib.request.urlopen(saved["url"], timeout=3).read()
        return True
    except OSError:
        pass
    if time.time() - _power["ssdp"] < 60:
        return False
    _power["ssdp"] = time.time()
    return any(x["name"] == saved.get("name") for x in renderers(2.0))


def profile_of(desc_url):
    """(the profile that matches this renderer, its facts) - (None, facts) when none does."""
    f = facts(desc_url) if desc_url else {}
    for name, p in profiles().items():
        m = p.get("match") or {}
        if m and all(re.search(rx, f.get(k) or "", re.I | re.S) for k, rx in m.items()):
            return p, f
    return None, f


def tv_key(key, renderer=None):
    """Press a key of the renderer's own remote, by its profile ("back", "home"...). -> True if taken."""
    # no film playing: the TV chosen on the admin page (Exit after YouTube found no renderer, 2026-12-05)
    r = renderer or S.get("renderer") or (settings().get("renderer") or {}).get("url")
    p, f = profile_of(r)
    rc = (p or {}).get("remote") or {}
    code = ((p or {}).get("keys") or {}).get(key)
    if not rc or code is None:
        err(f"tv key {key}: no profile for {f.get('friendlyName') or r} knows it")
        return False
    if rc.get("base") == "dial":
        base = f.get("dial_apps") or ""
        if not base:
            _facts.pop(r, None)          # the DIAL port may have changed: looked up again next time
            err(f"tv key {key}: {p['name']}: the device has no DIAL apps url now")
            return False
        url = base.rstrip("/") + "/" + rc.get("path", "").lstrip("/")
    else:
        url = rc.get("url", "").format(host=f.get("host", ""))
    body = rc.get("body", "").format(code=code, key=key).encode() or None
    req = urllib.request.Request(url, data=body, method=rc.get("method", "POST"),
                                 headers={"Content-Type": rc.get("content_type", "text/plain")})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            ok = 200 <= resp.status < 300
    except OSError as e:
        _facts.pop(r, None)
        err(f"tv key {key}: {p['name']}: {e}")
        return False
    err(f"tv key {key} ({code}): {p['name']}: {'pressed' if ok else 'refused'}")
    return ok


def volume_nudge(renderer):
    """The TV's volume one step up and back (DLNA RenderingControl, any renderer): a TV that starts a
    stream silent until its volume is touched (2026-12-04, every film: «как будто mute, нажмёшь
    громкость - играет») gets the touch. Mute is cleared too."""
    try:
        soap(renderer, "SetMute", "<Channel>Master</Channel><DesiredMute>0</DesiredMute>", "RenderingControl")
    except OSError:
        pass
    v = _set_volume(renderer, "+1")
    time.sleep(0.4)
    _set_volume(renderer, str(max(0, v - 1)))
    err(f"volume nudge: {v - 1} -> {v} -> {v - 1}")


def unmute(renderer):
    """DLNA SetMute 0: harmless when not muted."""
    soap(renderer, "SetMute", "<Channel>Master</Channel><DesiredMute>0</DesiredMute>", "RenderingControl", timeout=3)


DLNA_ACTIONS = {"dlna:volume_nudge": volume_nudge, "dlna:unmute": unmute}


def profile_actions(renderer, which, wait=1.0):
    """Run the renderer profile's list `which` (after_stop, after_play): key names of its own remote,
    or generic DLNA actions ("dlna:volume_nudge"). A moment later, in a thread: the caller holds the
    lock. No profile: nothing."""
    def go():
        time.sleep(wait)
        p, _ = profile_of(renderer)
        for a in (p or {}).get(which) or []:
            try:
                DLNA_ACTIONS[a](renderer) if a in DLNA_ACTIONS else tv_key(a, renderer)
            except (OSError, ValueError, KeyError) as e:
                err(f"{which} {a}: {e}")
        if which == "after_play" and p:
            # what the TV says after it: the silent start is still being learned (2026-12-05)
            try:
                time.sleep(1.0)
                x = soap(renderer, "GetMute", "<Channel>Master</Channel>", "RenderingControl", timeout=3)
                err(f"after_play: TV mute={_tag(x, 'CurrentMute')}")
            except OSError as e:
                err(f"after_play: TV mute unknown ({e})")
    threading.Thread(target=go, daemon=True).start()


WAKE_MOVED = 2     # s of the film played before after_play
WAKE_AFTER = 10    # s after Play: after_play anyway (the TV's control hung, no position seen)


def _wake():
    """The profile's after_play, once per start (caller holds _slock)."""
    S["woke"] = True
    profile_actions(S["renderer"], "after_play", 0.0)


def leave_player(renderer, wait=1.0):
    """After a Stop: the profile's after_stop (a TV that stays on its black player screen: back)."""
    profile_actions(renderer, "after_stop", wait)


# ---- a film started again from a place (a sound track, a seek on a remuxed stream): coalesced ----
# Each restart is heavy (the TV stops, asks for the stream five times, starts): four clicks on the
# track button were four restarts and the place walked back 22 -> 12 s (2026-12-04). Requests within
# RESTART_DELAY of each other become one restart, never sooner than RESTART_GAP after the last one.
RESTART_DELAY = 1.5
RESTART_GAP = 4.0
_restart = {"timer": None, "at": None, "last": 0.0}


def _schedule_restart(at, wait=RESTART_DELAY):
    """The film again from `at` (s), `wait` after the last such request. Caller holds _slock.
    A track picked from the remote's list comes with a short wait: the page has waited 2 s itself."""
    _restart["at"] = at
    if _restart["timer"]:
        _restart["timer"].cancel()
    delay = max(wait, _restart["last"] + RESTART_GAP - time.time())
    _restart["timer"] = threading.Timer(delay, _do_restart)
    _restart["timer"].daemon = True
    _restart["timer"].start()


def _do_restart():
    with _slock:
        at, _restart["timer"], _restart["at"] = _restart["at"], None, None
        if at is None or not S["queue"]:
            return
        _restart["last"] = time.time()
        try:
            _start(S["index"], at=at)
        except OSError as e:
            err(f"restart at {at:.0f} s: {e}")


_desc = {}


def _control(desc_url, svc="AVTransport"):
    """The renderer's control url of a service (AVTransport, RenderingControl), from its description."""
    if (desc_url, svc) not in _desc:
        x = urllib.request.urlopen(desc_url, timeout=5).read().decode(errors="replace")
        for block in re.findall(r"<service>(.*?)</service>", x, re.S):
            m = re.search(r"<serviceType>urn:schemas-upnp-org:service:(\w+):", block)
            c = re.search(r"<controlURL>(.*?)</controlURL>", block)
            if m and c:
                _desc[(desc_url, m.group(1))] = urllib.parse.urljoin(desc_url, c.group(1).strip())
    return _desc[(desc_url, svc)]


class DlnaError(OSError):
    """A renderer's refusal: its UPnP code and words, not a bare "HTTP Error 500" (2026-12-11: the code
    was in the body nobody read, and the TV's 501 had to be dug out by hand)."""
    def __init__(self, action, code, text):
        super().__init__(f"{action}: UPnP {code} {text}".strip())
        self.code = code


def soap(desc_url, action, args="", svc="AVTransport", timeout=10):
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:{svc}:1"><InstanceID>0</InstanceID>{args}'
            f'</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(_control(desc_url, svc), data=body.encode(), headers={
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"urn:schemas-upnp-org:service:{svc}:1#{action}"'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        x = e.read().decode(errors="replace")
        raise DlnaError(action, _tag(x, "errorCode") or f"HTTP {e.code}", _tag(x, "errorDescription") or "") from None


def volume(desc_url, to):
    """The TV's own volume (RenderingControl): "+5" / "-5" a step, "30" a level. -> the level now.
    A film's sound is the TV's: the Station's ring and «громче» moved only her speakers (2026-12-02).
    While the sound is ducked a change goes to the level it comes back to: «громче» then the duck's
    end would undo it."""
    with _duck_lock:
        if _duck["saved"] is not None:
            to = str(to).strip()
            cur = _duck["saved"]
            _duck["saved"] = max(0, min(100, cur + int(float(to)) if to[:1] in "+-" else int(float(to))))
            return _duck["saved"]
    return _set_volume(desc_url, to)


def _set_volume(desc_url, to):
    cur = int(_tag(soap(desc_url, "GetVolume", "<Channel>Master</Channel>", "RenderingControl"),
                   "CurrentVolume") or 0)
    to = str(to).strip()
    new = cur + int(float(to)) if to[:1] in "+-" else int(float(to))
    new = max(0, min(100, new))
    if new != cur:
        soap(desc_url, "SetVolume", f"<Channel>Master</Channel><DesiredVolume>{new}</DesiredVolume>",
             "RenderingControl")
    _vol.update(v=new, at=time.time())
    return new


# Her name over a video (todo, 2026-12-05): the TV's sound under his voice made one phrase of both, the
# ear could not hear «Ева, пауза» and did not know his voice. The ear spots her name while a video plays
# and the brain asks for the duck: the TV's own volume to DUCK_LEVEL of itself, back when the brain
# says so or when its last ask runs out (s seconds: a brain gone away never leaves the TV quiet).
DUCK_LEVEL = float(os.environ.get("DUCK_LEVEL", "0.3"))
DUCK_MAX = 60.0
_duck = {"saved": None, "until": 0.0, "r": None}
_duck_lock = threading.Lock()


def duck(on, secs=6.0):
    with _duck_lock:
        if not on:
            return _unduck("asked")
        if _duck["saved"] is None:
            if S["renderer"] and S["queue"] and S["state"] == "playing":
                r = S["renderer"]
            elif lounge.active() and lounge.ST["state"] == "playing":
                r = _renderer()
            else:
                return {"ducked": False, "why": "no video plays"}
            cur = _set_volume(r, "+0")
            low = max(1, round(cur * DUCK_LEVEL))
            if low >= cur:
                return {"ducked": False, "why": f"volume {cur}"}
            _set_volume(r, str(low))
            _duck.update(saved=cur, r=r)
            err(f"duck: {cur} -> {low}")
            threading.Thread(target=_duck_watch, daemon=True).start()
        _duck["until"] = time.time() + max(1.0, min(float(secs), DUCK_MAX))
        return {"ducked": True, "volume": _duck["saved"]}


def _unduck(why):
    if _duck["saved"] is None:
        return {"ducked": False}
    v, r = _duck["saved"], _duck["r"]
    _duck.update(saved=None, r=None)
    try:
        _set_volume(r, str(v))
        err(f"duck over ({why}): back to {v}")
    except OSError as e:
        err(f"duck over ({why}): the volume not set back to {v}: {e}")
    return {"ducked": False, "volume": v}


def _duck_watch():
    while True:
        time.sleep(0.5)
        with _duck_lock:
            if _duck["saved"] is None:
                return
            if time.time() > _duck["until"]:
                _unduck("time")
                return


# The TV's volume for the remote's view, asked in the background: the TV's DLNA control hangs after a
# film starts until a key is pressed (2026-12-04), and every poll of the remote waited 10 s on it -
# the remote said nothing was playing while the film went on.
_vol = {"v": None, "at": 0.0, "asking": False}


def _volume_now(renderer):
    if _vol["asking"] or time.time() - _vol["at"] < 3:
        return _vol["v"]
    _vol["asking"] = True

    def ask():
        try:
            _vol["v"] = int(_tag(soap(renderer, "GetVolume", "<Channel>Master</Channel>", "RenderingControl",
                                      timeout=3), "CurrentVolume") or 0)
        except (OSError, ValueError):
            _vol["v"] = None
        _vol.update(at=time.time(), asking=False)
    threading.Thread(target=ask, daemon=True).start()
    return _vol["v"]


def _tag(x, n):
    m = re.search(f"<{n}>(.*?)</{n}>", x, re.S)
    return m.group(1) if m else None


def _secs(t):
    try:
        h, m, s = (t or "0:0:0").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except ValueError:
        return 0.0


S = {"renderer": None, "queue": [], "index": 0, "state": "idle", "pos": 0.0, "dur": 0.0, "seen_play": False,
     "stopped_by_us": False, "at": 0.0, "base": 0.0}
_slock = threading.Lock()


def _renderer(url=None):
    """The renderer to play on, reachable now. The TV's address is not fixed: the router keeps only
    16 static leases over a reboot and the TV came back elsewhere - every film was a 400 "Host is
    unreachable" (2026-12-02). An unreachable saved address is looked up again by SSDP under the
    same name (or the only renderer answering) and the settings are corrected."""
    saved = settings().get("renderer") or {}
    r = url or saved.get("url")
    if not r:
        raise ValueError("не выбран DLNA-плеер (админка, «Ресурсы»)")
    try:
        for k in [k for k in _desc if k[0] == r]:
            _desc.pop(k)              # the description is read anew: a reachable TV answers it
        _control(r)
        return r
    except (OSError, AttributeError, KeyError) as e:
        err(f"renderer {r}: {e}; looking for it again")
    found = renderers() or renderers(5.0)
    if not found and saved.get("name") in SEEN and SEEN[saved["name"]] != r:
        # SSDP missed it (one answer of two, 2026-12-02): where it was seen last, if it answers there
        try:
            _control(SEEN[saved["name"]])
            found = [{"name": saved["name"], "url": SEEN[saved["name"]]}]
        except (OSError, AttributeError, KeyError):
            pass
    named = [x for x in found if saved.get("name") and x["name"] == saved["name"]]
    pick = named[0] if named else (found[0] if len(found) == 1 else None)
    if not pick:
        raise ValueError(f"телевизор ({saved.get('name') or r}) не отвечает в сети - он включён?"
                         + (f" Отвечают: {', '.join(x['name'] for x in found)}" if found else ""))
    err(f"renderer moved: {r} -> {pick['url']}")
    if not url:
        try:
            s = settings()
            s["renderer"] = {"name": pick["name"], "url": pick["url"]}
            tmp = SETTINGS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fo:
                json.dump(s, fo, ensure_ascii=False)
            os.replace(tmp, SETTINGS)
        except OSError as e:
            err(f"settings: {e}")
    return pick["url"]


def _start(i, at=0.0):
    p = S["queue"][i]
    url = file_url(p, S["renderer"])
    if at and "/video/t/" in url:
        url += f"?t={at:.0f}"
    title = os.path.splitext(os.path.basename(p))[0]
    remux = "/video/t/" in url
    mime = TS_MIME if remux else MIME.get(os.path.splitext(p)[1].lower(), "video/x-matroska")
    # time seek declared for the remuxed stream (DLNA.ORG_OP=10): «перемотай» comes as npt=
    # the flags too (streaming, background, connection stalling, DLNA 1.5): without them in the
    # metadata the TV refused Pause (501) on the live stream and its remote paused nothing (2026-12-03)
    # (no DLNA.ORG_PN here: the TV answers 714 "Illegal mime type" to MPEG_TS_HD_NA_ISO and plays nothing)
    pinfo = f"http-get:*:{mime}:" + ("DLNA.ORG_OP=10;DLNA.ORG_CI=1;DLNA.ORG_FLAGS=01700000000000000000000000000000"
                                     if remux else "*")
    didl = (f'<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            f'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="1" parentID="0" restricted="1">'
            f'<dc:title>{escape(title)}</dc:title><upnp:class>object.item.videoItem.movie</upnp:class>'
            f'<res protocolInfo="{pinfo}">{escape(url)}</res></item></DIDL-Lite>')
    try:
        # the TV answers 500 to a new file while one plays (2026-11-27): stop it first
        S["stopped_by_us"] = True
        soap(S["renderer"], "Stop")
    except OSError:
        pass
    try:
        soap(S["renderer"], "SetAVTransportURI", f"<CurrentURI>{escape(url)}</CurrentURI><CurrentURIMetaData>{escape(didl)}</CurrentURIMetaData>")
        soap(S["renderer"], "Play", "<Speed>1</Speed>")
    except OSError as e:
        err(f"start {p}: {e!r}")
        # the TV's player hung after a cold start (2026-12-11 23:32): the first film timed out, then every
        # file got 501 at once, also one that had played that day; Exit did not wake it. Nothing here can
        # (off by the network is easy, on is not) - so she says what to do, not «HTTP Error 500»
        if isinstance(e, TimeoutError) or getattr(e, "code", None) == "501":
            raise OSError("плеер телевизора завис и не принимает видео. Выключи телевизор, включи снова и повтори") from None
        raise
    S.update(index=i, state="starting", pos=float(at or 0), dur=duration(p), seen_play=False, stopped_by_us=False,
             at=time.time(), base=float(at or 0), base_mode="add" if at else None, held=None, woke=False)
    err(f"play {i + 1}/{len(S['queue'])}: {p}")


def play(path, all_=False, renderer=None, from_=None):
    p = inside(path)
    if not p:
        raise ValueError("нет такого файла или папки")
    with _slock:
        if os.path.isdir(p):
            q = files(p)            # a series by seasons too: everything under it, in order
            i = 0
        elif all_:
            d = os.path.dirname(p)
            q = [os.path.join(d, f) for f in _films(d)]
            i = q.index(p)
        else:
            q, i = [p], 0
        if not q:
            raise ValueError("в папке нет видео")
        at = 0.0
        if from_ in ("ask", "resume"):
            # a series opened as a folder continues its last episode; a film from its list - that film
            ri, rp = resume_point(q if os.path.isdir(p) else [q[i]])
            if ri is not None and os.path.isdir(p):
                i = ri
            if rp and from_ == "ask":
                f = q[i]
                return {"ask": True, "title": os.path.splitext(os.path.basename(f))[0], "path": f,
                        "pos": rp["pos"], "dur": rp["dur"]}
            if rp:
                at = max(0.0, rp["pos"] - RESUME_BACK)
        if S["queue"] and S["state"] != "idle":
            remember(S["queue"][S["index"]], _place(), S["dur"])     # another film replaces this one
        CHOSEN.clear()          # a film started anew plays its usual track (Russian), not the one picked last time
        if at and not needs_remux(q[i]):
            # a file the TV plays as it is starts only at 0 (its own Seek right after Play is refused):
            # remuxed, it starts at the place, like after our pause
            CHOSEN[q[i]] = audio_track(q[i])[0]
        S.update(renderer=_renderer(renderer), queue=q)
        try:
            _start(i, at=at)
        except OSError:
            # a failed start leaves no queue: the watch polled a dead address every 3 s for
            # a day (15k log lines, 2026-12-02)
            S.update(queue=[], state="idle")
            raise
    return state()


def _place():
    """Where the film is now: a seek waiting counts, our pause's place, else the TV's."""
    return _restart["at"] if _restart["at"] is not None else S["held"] if S.get("held") is not None else S["pos"]


def control(action, to=None):
    if not (S["renderer"] and S["queue"]) and (lounge.active() or _yt_open()):
        return _yt_control(action, to)
    with _slock:
        if not S["renderer"] or not S["queue"]:
            return {"error": "видео не играет"}
        if action == "pause":
            if S.get("held") is not None:
                return state()
            try:
                soap(S["renderer"], "Pause")
            except OSError as e:
                # the TV answers 501 "Action Failed" to Pause on the live remuxed stream, though it lists
                # Pause (2026-12-02): our own pause - the place kept, the TV stopped, resume starts there
                if "/video/t/" not in file_url(S["queue"][S["index"]], S["renderer"]):
                    raise
                try:
                    # the place now, not the watch's of up to 3 s ago: resume starts 3 s before it anyway
                    rel = _secs(_tag(soap(S["renderer"], "GetPositionInfo"), "RelTime"))
                    if rel:
                        S["pos"] = _abs(rel)
                except OSError:
                    pass
                err(f"pause: {e}; stopped at {S['pos']:.0f} s instead")
                S.update(stopped_by_us=True, held=S["pos"])
                soap(S["renderer"], "Stop")
                S["state"] = "paused"
        elif action == "resume":
            if S.get("held") is not None:
                # the very place: no step back (it went 3 s + up to a keyframe back, 2026-12-04)
                _start(S["index"], at=S["held"])
            else:
                soap(S["renderer"], "Play", "<Speed>1</Speed>")
        elif action == "stop":
            remember(S["queue"][S["index"]], _place(), S["dur"])
            S["held"] = None
            S["stopped_by_us"] = True
            soap(S["renderer"], "Stop")
            S.update(queue=[], state="idle")
            leave_player(S["renderer"])
        elif action in ("next", "previous"):
            i = S["index"] + (1 if action == "next" else -1)
            if not 0 <= i < len(S["queue"]):
                return {"error": "дальше в очереди ничего нет" if action == "next" else "это первое видео"}
            _start(i)
        elif action == "volume" and to:
            return dict(state(), volume=volume(S["renderer"], to))
        elif action == "seek" and to:
            # «+30» / «-300» from where it is, or a time «1:02:03» / seconds. The TV seeks no live
            # stream (710, 2026-12-03): a remuxed film starts again from there; a file is sought on the TV
            p = S["queue"][S["index"]]
            # a seek waiting to be done counts as where the film is: «+30 +30 +30» is +90
            now = _restart["at"] if _restart["at"] is not None else S["held"] if S.get("held") is not None else S["pos"]
            t = now + float(to) if to[:1] in "+-" else (_secs(to) if ":" in to else float(to))
            t = max(0.0, min(t, (S["dur"] or t + 1) - 10))
            if "/video/t/" in file_url(p, S["renderer"]):
                _schedule_restart(t)
            else:
                h, m = divmod(int(t), 3600)
                soap(S["renderer"], "Seek", f"<Unit>REL_TIME</Unit><Target>{h}:{m // 60:02d}:{m % 60:02d}</Target>")
                S["pos"] = t
        elif action == "audio":
            # the next sound track (or the one named): the film starts again from where it is, remuxed
            p = S["queue"][S["index"]]
            tr = audio_tracks(p)
            if len(tr) < 2:
                return {"error": "в фильме одна звуковая дорожка"}
            cur = audio_track(p)[0]
            ids = [x["index"] for x in tr]
            new = int(to) if to and to.isdigit() and int(to) in ids else ids[(ids.index(cur) + 1) % len(ids)]
            if new == cur and _restart["timer"] is None:
                return state()                 # the track already playing: nothing to restart
            CHOSEN[p] = new
            # the place as it is: the stream starts at the keyframe before it anyway (no -3 s more)
            now = _restart["at"] if _restart["at"] is not None else S["held"] if S.get("held") is not None else S["pos"]
            _schedule_restart(now, 0.2 if to else RESTART_DELAY)
        else:
            return {"error": f"не знаю действия {action}"}
    return state()


def state(full=False):
    """The film now. full: also the TV's volume and the sound track (the remote's view; a SOAP call more)."""
    q = S["queue"]
    if not q and (lounge.active() or _yt_open()):
        return _yt_state(full)
    cur = q[S["index"]] if q else None
    held = S.get("held")
    out = {"state": S["state"], "title": os.path.splitext(os.path.basename(cur))[0] if cur else None,
           "path": cur, "index": S["index"] + 1 if q else 0, "count": len(q),
           "pos": round(_restart["at"] if _restart["at"] is not None else held if held is not None else S["pos"]),
           "dur": round(S["dur"]), "renderer": S["renderer"],
           "switching": _restart["timer"] is not None}      # a restart (track, seek) is waiting: the remote shows it
    if full and cur:
        out["volume"] = _volume_now(S["renderer"])
        tr, idx = audio_tracks(cur), audio_track(cur)[0]
        x = next((t for t in tr if t["index"] == idx), None)
        out["tracks"] = len(tr)
        out["track"] = idx
        out["track_list"] = [{"index": t["index"], "label": " ".join(v for v in (
            t["title"] or t["lang"] or f"дорожка {n}", f"({t['codec']}" + (f" {t['channels']}ch)" if t.get("channels")
                                                                          else ")")) if v)}
                             for n, t in enumerate(tr, 1)]
        if x:
            out["audio"] = " ".join(v for v in (x["title"] or x["lang"], f"({x['codec']}"
                                                + (f" {x['channels']}ch)" if x.get("channels") else ")")) if v)
    return out


def _abs(rel):
    """The TV's RelTime -> the film's time. A remuxed stream we started at ?t=<s> is counted by the TV
    from 0: the offset always goes on top. It used to be added only while RelTime < base - 5: a film
    resumed at 19 s and paused 26 s later was "at 22 s" again, and every resume went back to 19 s - the
    remote's pause seemed to start the film over (todo 2, 2026-12-03 22:38)."""
    base = S.get("base") or 0.0
    if not base:
        return rel
    if S.get("base_mode") == "add":
        return rel + base
    return rel + base if rel < base - 5 else rel      # a seek by bytes: the TV's own count is unknown


def watch():
    """The series goes on: a film the TV played to its end (or near it) starts the next one; a stop
    in the middle (the TV's remote) ends the queue."""
    while True:
        time.sleep(3)
        with _slock:
            if not S["renderer"] or not S["queue"]:
                continue
            if not S.get("woke") and time.time() - S["at"] > WAKE_AFTER:
                _wake()                         # the TV's control may hang till a key: then by time
            try:
                # short timeouts: this holds the lock, and a hung TV held stop / seek 20 s a poll (2026-12-04)
                st = _tag(soap(S["renderer"], "GetTransportInfo", timeout=4), "CurrentTransportState") or "?"
                pi = soap(S["renderer"], "GetPositionInfo", timeout=4)
            except OSError as e:
                S["fails"] = S.get("fails", 0) + 1
                if S["fails"] >= 20:            # a minute without the TV: it is off, the queue ends
                    err(f"renderer gone: {e}; the queue ends")
                    S.update(queue=[], state="idle", fails=0)
                continue
            S["fails"] = 0
            pos = _abs(_secs(_tag(pi, "RelTime")))
            if st in ("PLAYING", "PAUSED_PLAYBACK", "TRANSITIONING"):
                # after_play once the picture really moves, not at the first PLAYING: keys a second after
                # Play came before the TV muted its start (2026-12-04 evening: 6 starts of 7 silent)
                if st == "PLAYING" and not S.get("woke") and pos and pos >= S["base"] + WAKE_MOVED:
                    _wake()
                S["seen_play"] = S["seen_play"] or st == "PLAYING"
                S["state"] = {"PLAYING": "playing", "PAUSED_PLAYBACK": "paused"}.get(st, "starting")
                if pos:
                    S["pos"] = pos
                    if st == "PLAYING" and time.time() - S.get("saved", 0) > 30:
                        S["saved"] = time.time()
                        remember(S["queue"][S["index"]], _place(), S["dur"])
                continue
            if st in ("STOPPED", "NO_MEDIA_PRESENT") and S["seen_play"] and not S["stopped_by_us"]:
                dur = S["dur"] or _secs(_tag(pi, "TrackDuration"))
                ended = dur and S["pos"] >= dur - 90
                remember(S["queue"][S["index"]], dur if ended else S["pos"], dur)
                if ended and S["index"] + 1 < len(S["queue"]):
                    try:
                        _start(S["index"] + 1)
                    except OSError as e:
                        err(f"next: {e}")
                    continue
                err(f"{'finished' if ended else 'stopped on the TV'} at {S['pos']:.0f}/{dur:.0f} s")
                S.update(queue=[], state="idle")
                if ended:
                    # played to its end: the TV sits on its black player screen. Not after a stop on the TV:
                    # its remote's Back may be what stopped it, and a second Back on her screen goes on
                    leave_player(S["renderer"])
            elif st in ("STOPPED", "NO_MEDIA_PRESENT") and not S["seen_play"] and time.time() - S["at"] > 30:
                err(f"the renderer did not start ({st})")
                S.update(queue=[], state="idle")


# ---- YouTube on the TV: its own app, started by DIAL (todo 3, 2026-12-05) ----
# The TV (Vestel MB120) lists «YouTube» among its DIAL apps; a POST of "v=<id>" to it starts the app on
# that video (the way a phone's «cast» does), "list=<id>" plays a playlist. The app is the TV's: its own
# player, remote and accounts - nothing decoded here. The brain (core/youtube.py) finds what to play.
YT = {"v": None, "list": None, "title": None, "at": None, "run": None}


def _dial_apps():
    r = S.get("renderer") or _renderer()
    base = facts(r).get("dial_apps") or ""
    if not base:
        _facts.pop(r, None)
        raise ValueError("телевизор не отвечает по DIAL - он включён?")
    return base.rstrip("/") + "/"


def youtube(v=None, lst=None, t=None, title=None):
    """The TV's YouTube app on this video (or playlist; nothing - the app's home). A film of ours on the TV
    is stopped first."""
    base = _dial_apps()
    if S.get("renderer") and S.get("queue"):
        try:
            control("stop")
            time.sleep(2.5)      # its after_stop (Back, a second later) must not land in the YouTube app
        except (OSError, ValueError) as e:
            err(f"youtube: the film did not stop: {e}")
    if v and not lst and not t and lounge.ST["connected"]:
        # the app is open and ours: the video goes in like a phone's cast, no restart of the app
        try:
            if lounge.cmd("play_video", v):
                YT.update(v=v, list=None, title=title, at=time.time())
                return {"ok": True, "lounge": True}
        except Exception as e:
            err(f"youtube by lounge: {e!r} - by DIAL")
    body = urllib.parse.urlencode({k: x for k, x in (("v", v), ("list", lst), ("t", t)) if x})
    req = urllib.request.Request(base + "YouTube", data=body.encode() or b"", method="POST",
                                 headers={"Content-Type": 'text/plain; charset="utf-8"'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            run = resp.headers.get("Location")
            code = resp.status
    except urllib.error.HTTPError as e:
        raise ValueError(f"телевизор не запустил YouTube (DIAL {e.code})") from None
    YT.update(v=v, list=lst, title=title, at=time.time(), run=run)
    err(f"youtube: {code} v={v} list={lst} {title or ''} run={run}")
    return {"ok": True, "run": run}


# the TV's YouTube app as "the film" for the remote page and her voice («Ева, пауза», «дальше», «громче»):
# /dlna/state and /dlna/control speak for it while no film of ours is on (todo 3, 2026-12-05). No path in
# the state: the brain's film-end watcher (library.folder_after_film) leaves it alone.
def _yt_open():
    """The TV's YouTube app is open (its home too, nothing playing): «Ева, стоп» / «на главный экран» closed
    nothing while the children's «включи ютуб» sat on its home screen (2026-12-05 12:48)."""
    return bool(_YTR["was"] or lounge.ST["running"])


def _yt_state(full=False):
    st = lounge.ST
    playing = lounge.active()
    out = {"state": ("playing" if st["state"] in ("buffering", "cued") else st["state"]) if playing else "open",
           "title": (st["title"] or YT.get("title") or "YouTube") if playing else "YouTube", "path": None, "index": 1, "count": 1,
           "pos": round(lounge.pos()) if playing else 0, "dur": round(st["dur"] or 0) if playing else 0,
           "renderer": None, "switching": False, "source": "youtube", "video": st["video"] if playing else None}
    if full:
        r = (settings().get("renderer") or {}).get("url")
        out["volume"] = _volume_now(r) if r else st["volume"]
    return out


def _yt_control(action, to=None):
    if action == "pause":
        lounge.cmd("pause")
    elif action == "resume":
        lounge.cmd("play")
    elif action in ("next", "previous"):
        lounge.cmd(action)
    elif action == "seek" and to:
        t = lounge.pos() + float(to) if str(to)[:1] in "+-" else (_secs(to) if ":" in str(to) else float(to))
        lounge.cmd("seek_to", max(0.0, min(t, (lounge.ST["dur"] or t + 1) - 3)))
    elif action == "volume" and to:
        # the TV's own volume, as for a film: the number the remote shows and the TV's bar agree
        return dict(_yt_state(), volume=volume(_renderer(), to))
    elif action == "stop":
        out = youtube_stop()
        if not out.get("ok"):
            return {"error": out.get("error")}
        return {"state": "idle", "count": 0}
    elif action == "audio":
        return {"error": "у YouTube звуковую дорожку выбирают на телевизоре"}
    else:
        return {"error": f"не знаю действия {action}"}
    return _yt_state()


# The app closed - by her, or by the TV's Back - leaves this TV on its Smart Center portal, a page of
# TP Vision's cloud with SQL errors (2026-12-05), not on the input it came from. The renderer profile's
# after_app_exit (keys of its own remote) is pressed then; the app's state is watched by DIAL.
_YTR = {"base": None, "at": 0.0, "was": False, "tried": time.time()}


def _yt_running():
    if not _YTR["base"] or time.time() - _YTR["at"] > 300:
        r = S.get("renderer") or (settings().get("renderer") or {}).get("url")
        if r and "dmr" not in facts(r) and time.time() - _YTR["tried"] < 600:
            _YTR.update(base=None, was=False)
            return False               # the TV is off: no search for it (SSDP, a log line) every few seconds
        _YTR["tried"] = time.time()
        try:
            _YTR.update(base=_dial_apps(), at=time.time())
        except (OSError, ValueError, KeyError, AttributeError):
            _YTR.update(base=None, at=time.time())
            return False
    if not _YTR["base"]:
        return False
    try:
        x = urllib.request.urlopen(_YTR["base"] + "YouTube", timeout=3).read().decode(errors="replace")
        now = "<state>running</state>" in x
    except OSError:
        _YTR["base"] = None
        now = False
    if _YTR["was"] and not now:
        err("youtube: the app closed")
        r = (settings().get("renderer") or {}).get("url")
        if r and not S.get("queue"):
            profile_actions(r, "after_app_exit", 1.5)
    _YTR["was"] = now
    return now


def youtube_state():
    """The TV's word on its YouTube app: running / stopped / hidden, and what we started last."""
    try:
        x = urllib.request.urlopen(_dial_apps() + "YouTube", timeout=5).read().decode(errors="replace")
        m = re.search(r"<state>(.*?)</state>", x)
        st = m.group(1).strip() if m else "?"
    except (OSError, ValueError) as e:
        st = f"unreachable: {e}"
    return dict(YT, state=st)


def youtube_stop():
    """The app closed by DIAL (its run instance, else the app's /run); the TV goes back to where it was."""
    base = _dial_apps()
    for url in [u for u in (YT.get("run"), base + "YouTube/run") if u]:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="DELETE"), timeout=8) as resp:
                err(f"youtube stop: {resp.status} {url}")
                YT.update(v=None, list=None, title=None, run=None)
                return {"ok": True}
        except urllib.error.HTTPError as e:
            err(f"youtube stop: {e.code} {url}")
        except OSError as e:
            err(f"youtube stop: {e} {url}")
    return {"ok": False, "error": "телевизор не закрыл YouTube"}


def route(h, path, q):
    """music_server's GET for /video/* and /dlna/*. -> True if handled."""
    try:
        kind = q.get("kind") if q.get("kind") in EXT else "video"
        if path == "/library/list":
            return h._json(200, listing(q.get("dir"), kind)) or True
        if path == "/library/files":
            got = files(q.get("dir", ""), kind)
            if q.get("names") and kind == "music":
                nm = names(got)
                got = [{"path": f, "name": nm[f]} for f in got]
            return h._json(200, got) or True
        if path == "/library/find":
            return h._json(200, find(q.get("q", ""), kind)) or True
        if path == "/library/poster":
            f = poster(q.get("path", ""), kind)
            if not f:
                return h._json(404, {"error": "нет постера"}) or True
            b = open(f, "rb").read()
            h.send_response(200)
            h.send_header("Content-Type", "image/png" if f.lower().endswith(".png") else "image/jpeg")
            h.send_header("Content-Length", str(len(b)))
            h.send_header("Cache-Control", "max-age=86400")
            h.end_headers()
            h.wfile.write(b)
            return True
        if path.startswith("/video/f/"):
            serve_file(h, path[len("/video/f/"):])
            return True
        if path.startswith("/video/t/"):
            serve_remux(h, path[len("/video/t/"):])
            return True
        if path == "/dlna/renderers":
            return h._json(200, renderers()) or True
        if path == "/dlna/play":
            return h._json(200, play(q.get("path", ""), q.get("all") in ("1", "true"), q.get("renderer"),
                                     q.get("from"))) or True
        if path == "/dlna/control":
            return h._json(200, control(q.get("action", ""), q.get("to"))) or True
        if path == "/dlna/state":
            return h._json(200, state(q.get("full") == "1")) or True
        if path == "/dlna/power":
            return h._json(200, {"on": power(), "name": (settings().get("renderer") or {}).get("name")}) or True
        if path == "/dlna/profile":
            # which profile drives the renderer and what it said about itself (descriptions cut)
            p, f = profile_of(q.get("renderer") or S.get("renderer") or (settings().get("renderer") or {}).get("url"))
            return h._json(200, {"profile": p, "facts": {k: (v if k not in ("dmr", "dial_dd") else len(v))
                                                         for k, v in f.items()}}) or True
        if path == "/dlna/key":
            return h._json(200, {"ok": tv_key(q.get("name", ""), q.get("renderer") or None)}) or True
        if path == "/dlna/youtube":
            return h._json(200, youtube(q.get("v"), q.get("list"), q.get("t"), q.get("title"))) or True
        if path == "/dlna/youtube/state":
            return h._json(200, youtube_state()) or True
        if path == "/dlna/duck":
            return h._json(200, duck(q.get("on") == "1", float(q.get("s") or 6))) or True
        if path == "/dlna/youtube/stop":
            return h._json(200, youtube_stop()) or True
    except (ValueError, OSError, KeyError) as e:
        err(f"{path} {q}: {e!r}")
        return h._json(400, {"error": str(e)[:300]}) or True
    return False


threading.Thread(target=watch, daemon=True).start()


def _yt_watch():
    while True:
        _yt_running()
        time.sleep(5)


if not lounge.start(_yt_running):
    # no lounge (no paired screen): the app's close is still watched, for the profile's after_app_exit
    threading.Thread(target=_yt_watch, daemon=True, name="yt-watch").start()

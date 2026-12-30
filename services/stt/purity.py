"""Is a logged phrase one person's, or several people's? (2026-12-30, the user: «only clean voices in the filter»)

The segmentation model (stt_server.speaker_turns) tells a man from a woman well and the women and children of one
family badly: of glued phrases of the mother and the daughters it found 2-10 % at 5 % false alarms. The voice base
knows these people, so the question here is another one: read by 1.5 s windows, is the phrase told better by two
different family voices side by side than by any single one? Prints are compared after whitening by how much ONE
person's prints vary (the plain cosine is ruled by the room and the loudness): 24-63 % at 5 % false alarms, 43-83 % at
15 % (575 glued and single phrases, the phrase's own days left out of the base; AI/tools/voice-bench/two_people.py).

Slow (~75 ms a window), so it runs beside the ear on a thread of its own, after the phrase was answered. Results:
<log>/<day>/mix.jsonl, one line a phrase or a part of it: {"a": clip, "f": from, "s": score or null (too short to
tell), "t": where, "p": [who, who], "v": VERSION}. The last line of a clip counts."""
import collections
import json
import os
import threading
import time

import numpy as np

SR = 16000
WIN, HOP, CTX, EDGE = 1.5, 0.5, 3.0, 0.45     # s: window, step, how far each side of a cut looks, how much a window may lap over it
MIN_SEC = 2.1                                 # s: a shorter phrase has no two windows apart
SHRINK = 0.2
TOP = 5
QUIET = 0.25                                  # a window this much below the phrase's level is a pause
VERSION = 1
THREADS = 3                                   # low priority, a core each: a day of 1500 phrases on one took over half an hour
BACK_DAYS = 3                                 # days read by itself after a start, the newest first
_cv = threading.Condition()
_asked, _new = collections.deque(), collections.deque()       # clips a person looks at; the ear's fresh ones
_back = collections.deque()                   # the last days, read when nothing else waits
_busy = set()                                 # clips being read now: one may wait in two queues
_file = threading.Lock()
_done = {}                                    # day -> {(clip, from)}
_lens = [None, None]


def S():
    import stt_server
    return stt_server


def _unit(v):
    return v / (np.linalg.norm(v, axis=-1, keepdims=True) + 1e-9)


def lens(vb):
    """The family's prints seen through the whitening: (names, matrix, centre, prints, whose). None: under two voices."""
    with vb.lock:
        fam = {k: v for k, v in vb._voices().items() if vb.family(k) and len(v) >= TOP}
    key = tuple((k, len(v)) for k, v in sorted(fam.items()))
    if _lens[0] == key:
        return _lens[1]
    out = None
    if len(fam) >= 2:
        names = sorted(fam)
        P = [_unit(np.asarray(fam[k], np.float32)) for k in names]
        n = P[0].shape[1]
        W = sum((p - p.mean(0)).T @ (p - p.mean(0)) / len(p) for p in P) / len(P)
        W = (1 - SHRINK) * W + SHRINK * np.trace(W) / n * np.eye(n)
        w, V = np.linalg.eigh(W)
        A = V @ np.diag(w ** -0.5) @ V.T
        m = np.stack([p.mean(0) for p in P]).mean(0)
        out = (names, A, m, _unit((np.concatenate(P) - m) @ A), np.repeat(np.arange(len(P)), [len(p) for p in P]))
    _lens[0], _lens[1] = key, out
    return out


def best_cut(T, L, dur):
    """T: window starts, L: windows x people. -> (score, t, (who before, who after)): how much better two different
    people on the two sides of t tell the CTX s around it than one person does."""
    best = (None, None, None)
    for t in np.arange(0.9, dur - 0.85, 0.25):
        a = (T + WIN <= t + EDGE) & (T >= t - CTX - 0.05)
        b = (T >= t - EDGE) & (T + WIN <= t + CTX + 0.05)
        if not a.any() or not b.any():
            continue
        x, y = L[a].mean(0), L[b].mean(0)
        D = x[:, None] + y[None] - (x + y).max()
        np.fill_diagonal(D, -9.0)
        i, j = np.unravel_index(int(D.argmax()), D.shape)
        if best[0] is None or D[i, j] > best[0]:
            best = (float(D[i, j]), float(t), (int(i), int(j)))
    return best


def score(a, emb, eye):
    """a: 16 kHz sound -> (score or None, t, [who, who])"""
    dur = len(a) / SR
    if dur < MIN_SEC:
        return None, None, None
    names, A, m, X, whose = eye
    level = float(np.sqrt((a ** 2).mean()))
    T, W = [], []
    for t in np.arange(0, dur - WIN + 0.01, HOP):
        y = a[int(t * SR):int((t + WIN) * SR)]
        if float(np.sqrt((y ** 2).mean())) >= QUIET * level:
            T.append(t)
            W.append(emb(y))
    if len(W) < 2:
        return None, None, None
    s = _unit((np.stack(W) - m) @ A) @ X.T
    L = np.stack([np.sort(s[:, whose == k], 1)[:, -TOP:].mean(1) for k in range(len(names))], 1)
    g, t, who = best_cut(np.asarray(T), L, dur)
    return g, t, who and [names[k] for k in who]


def _extractor():
    """An extractor of its own on one core: the ear's never waits for this."""
    import sherpa_onnx
    ex = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=S().SPK_MODEL, num_threads=1))

    def emb(a):
        s = ex.create_stream()
        s.accept_waveform(SR, (a / (np.abs(a).max() + 1e-9) * 0.9).astype(np.float32))
        s.input_finished()
        return _unit(np.array(ex.compute(s), dtype=np.float32))
    return emb


def _day_done(day):
    if day not in _done:
        got = set()
        try:
            for line in open(os.path.join(S().LOG_DIR, day, "mix.jsonl"), encoding="utf-8"):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue                      # a line cut by a restart
                if r.get("v") == VERSION:
                    got.add(r["a"])
        except OSError:
            pass
        _done[day] = got
    return _done[day]


def _info(audio):
    try:
        return json.load(open(os.path.join(S().LOG_DIR, audio + ".json"), encoding="utf-8"))
    except (OSError, ValueError):
        return None


def wanted(info):
    """A phrase of people: words in it, not her own voice, not a window over it, not a sound."""
    return bool(info and (info.get("text") or "").strip() and not info.get("window") and not info.get("echo")
                and not info.get("record") and not info.get("joined_into")
                and (info.get("sound") or {}).get("verdict") != "noise")


def _one(audio, emb):
    import wave
    st = S()
    day, name = audio.split("/")
    if name in _day_done(day):
        return False
    info = _info(audio)
    if not wanted(info):
        _day_done(day).add(name)
        return False
    eye = lens(st.VOICES)
    if eye is None:
        return False
    with wave.open(os.path.join(st.LOG_DIR, audio + ".wav"), "rb") as w:
        a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
    lines = []
    for w in info.get("who") or [{}]:             # each part by itself: the cuts are already known
        f, to = w.get("from") or 0.0, w.get("to")
        g, t, who = score(a[int(f * SR):int(to * SR) if to else None], emb, eye)
        lines.append({"a": name, "f": f, "s": None if g is None else round(g, 3),
                      "t": None if t is None else round(f + t, 2), "p": who, "v": VERSION})
    with _file, open(os.path.join(st.LOG_DIR, day, "mix.jsonl"), "a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in lines))
    _day_done(day).add(name)
    return True


def _logged(day):
    d = os.path.join(S().LOG_DIR, day)
    return [f"{day}/{f[:-5]}" for f in sorted(os.listdir(d), reverse=True) if f.endswith(".json") and f[:6].isdigit()]


def _run():
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)       # Linux: this thread only
    except (AttributeError, OSError):
        pass
    st = S()
    while st.VOICES is None or not st.VOICES.loaded:
        time.sleep(5)
    emb = _extractor()
    n, t0 = 0, time.time()
    while True:
        with _cv:
            # a fresh phrase waits 5 s: who said it is written into its json after the answer
            while not _asked and not _back and not (_new and time.time() - _new[0][1] >= 5):
                _cv.wait(5)
            audio = _new.popleft()[0] if _new and time.time() - _new[0][1] >= 5 else (_asked or _back).popleft()
            if audio in _busy:
                continue
            _busy.add(audio)
        try:
            n += _one(audio, emb)
        except Exception as e:                    # one bad clip never stops the rest
            print("purity:", audio, repr(e), flush=True)
            _day_done(audio.split("/")[0]).add(audio.split("/")[-1])          # not again and again
        finally:
            with _cv:
                _busy.discard(audio)
        if n and n % 500 == 0:
            print(f"purity: {n} phrases read in {time.time() - t0:.0f} s, waiting {len(_asked) + len(_back)}", flush=True)
            n, t0 = 0, time.time()


def start():
    if S().LOG_DIR:
        _back.extend(a for d in S().log_days()[::-1][:BACK_DAYS] for a in _logged(d))
        for k in range(THREADS):
            threading.Thread(target=_run, daemon=True, name=f"purity-{k}").start()


def fresh(audio):
    if audio:
        with _cv:
            _new.append((audio, time.time()))
            _cv.notify()


def ask(audios):
    """A day somebody looks at: its phrases not read yet go first. -> {"left": how many}"""
    todo = [a for a in audios if "/" in a and a.split("/")[1] not in _day_done(a.split("/")[0])]
    with _cv:
        have = set(_asked)
        _asked.extend(a for a in todo if a not in have)
        _cv.notify()
    return {"left": len(todo)}


def results(day):
    """{clip: {from: score or None}} of a day"""
    out = {}
    try:
        for line in open(os.path.join(S().LOG_DIR, day, "mix.jsonl"), encoding="utf-8"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("v") == VERSION:
                out.setdefault(r["a"], {})[r["f"]] = r["s"]
    except OSError:
        pass
    return out


MIX = 0.032      # 15 % of one-person phrases are over it: here a clean list matters more than a full one


def clean(audios):
    """Of these whole clips the ones read as one person's (not split, not read yet - left out)."""
    by = {}
    for d in {a.split("/")[0] for a in audios}:
        by[d] = results(d)
    ok = []
    for a in audios:
        r = by[a.split("/")[0]].get(a.split("/")[1])
        if r is not None and len(r) == 1 and all(s is None or s < MIX for s in r.values()):
            ok.append(a)
    return ok

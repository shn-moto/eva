"""Re-reading who said what, after the voices learnt more (on demand, from the
admin page). Nothing is changed here: the job gives proposals, a person looks
at them and the admin page applies the ones he keeps.

- a phrase in the memory that she labelled herself (not a person's correction)
  and that the voice base now gives to another family member, surely;
- a heard-only clip (a voice she did not know then, so not in the memory) that
  is now surely a family member's.

Same base and thresholds as the live recognition (voices.identify_many: no
learning, no guest groups). Each phrase's print is computed once - when the
hub hears it (hear.py), or here the first time it is missing - and kept in
voice_clip_prints: a rescan is then matrix arithmetic, not audio work (it took
a minute for 3 days and would have taken hours for a year, 2026-11-25).
"""
import json
import os
import threading
import time

SAME = 0.98          # a print this like the phrase is the phrase itself
SELF_MAX = 0.4       # this like Eva's own voice: her echo, not a person (the live echo rule: 0.45)
HEARD_MIN = 0.5      # a clip to bring into the memory: a sure match only, not the weaker "another room" one
JOB = {"state": "idle", "done": 0, "total": 0, "proposals": [], "started": None, "error": None, "secs": None}
LABEL = {"state": "idle", "done": 0, "total": 0, "labelled": 0}
_lock = threading.Lock()


def S():
    import stt_server
    return stt_server


def start(days):
    with _lock:
        if JOB["state"] == "running":
            return status()
        JOB.update(state="running", done=0, total=0, proposals=[], started=time.time(), error=None, secs=None)
    threading.Thread(target=_run, args=(int(days),), daemon=True).start()
    return status()


def status():
    with _lock:
        return dict(JOB, proposals=list(JOB["proposals"]))


def _run(days):
    try:
        _scan(days)
        JOB.update(state="done", secs=round(time.time() - JOB["started"], 1))
    except Exception as e:
        JOB.update(state="error", error=repr(e))


def _heard_clips(days, linked):
    """The STT log's clips of these days that no memory row points to."""
    st, out = S(), []
    for day in st.log_days()[-days - 1:]:
        d = os.path.join(st.LOG_DIR, day)
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json") or "-raw" in fn:
                continue
            base = f"{day}/{fn[:-5]}"
            if base in linked:
                continue
            try:
                info = json.load(open(os.path.join(d, fn), encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (info.get("text") or "").strip() and not info.get("joined_into") and not info.get("record") \
                    and not info.get("window") and not info.get("echo"):
                out.append((base, info))
    return out


def prints(keys, progress=None):
    """{audio key: (emb, dur)} from voice_clip_prints; the missing ones computed
    from the sound once and kept."""
    import psycopg
    st, vb = S(), S().VOICES
    have = {}
    with psycopg.connect(st.VOICE_DSN, connect_timeout=5) as c:
        for i in range(0, len(keys), 5000):
            for a, dur, emb in c.execute("SELECT audio, dur, emb FROM voice_clip_prints WHERE audio = ANY(%s)",
                                         (keys[i:i + 5000],)):
                have[a] = (emb, dur or 0.0)
    for k in keys:
        if k in have:
            continue
        e = st.clip_emb(k)
        if progress:
            progress()
        if "error" not in e:
            have[k] = (e["emb"], e["dur"])
            vb.store_print(k, e["emb"], e["dur"])
    return have


def _scan(days):
    import psycopg
    st, vb = S(), S().VOICES
    mark_echo(days)
    with psycopg.connect(st.VOICE_DSN, connect_timeout=5) as c:
        rows = c.execute(
            "SELECT id, ts, speaker, audio, text FROM utterances WHERE role = 'user' AND audio IS NOT NULL"
            " AND corrected_at IS NULL AND ts > now() - make_interval(days => %s) ORDER BY ts", (days,)).fetchall()
        linked = {a.split("#")[0] for (a,) in c.execute(
            "SELECT audio FROM utterances WHERE audio IS NOT NULL AND ts > now() - make_interval(days => %s)",
            (days + 1,)).fetchall()}
        # marked «не размечать» on the admin page: several voices, noise, the TV
        skip = {a for (a,) in c.execute("SELECT audio FROM voice_skip").fetchall()}
    rows = [r for r in rows if r[3] not in skip]
    heard = [(b, i) for b, i in _heard_clips(days, linked) if not i.get("correct") and b not in skip]
    keys = [r[3] for r in rows] + [b for b, _ in heard]
    JOB["total"] = len(keys)

    def tick():
        JOB["done"] += 1
    have = prints(keys, tick)
    JOB["done"] = JOB["total"]
    # one matrix pass over all of them
    rk = [r for r in rows if r[3] in have]
    hk = [(b, i) for b, i in heard if b in have]
    res = vb.identify_many([have[r[3]][0] for r in rk] + [have[b][0] for b, _ in hk],
                           [have[r[3]][1] for r in rk] + [have[b][1] for b, _ in hk], skip_same=SAME,
                           clips=[r[3] for r in rk] + [b for b, _ in hk])
    selfs = vb.self_sims([have[b][0] for b, _ in hk])
    for (uid, ts, speaker, audio, text), (label, sim, known) in zip(rk, res[:len(rk)]):
        if known and label != speaker:
            JOB["proposals"].append({"kind": "retag", "id": uid, "ts": ts.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                                     "old": speaker, "new": label, "sim": sim, "text": text, "audio": audio})
    for ((base, info), (label, sim, known)), ss in zip(zip(hk, res[len(rk):]), selfs):
        if known and sim >= HEARD_MIN and ss < SELF_MAX:     # her own voice (echo) is not a family member's
            day, name = base.split("/")
            JOB["proposals"].append({"kind": "heard", "audio": base, "old": None, "new": label, "sim": sim,
                                     "ts": f"{day} {name[:2]}:{name[2:4]}:{name[4:6]}", "text": info.get("text")})


def _words(t):
    import re
    return re.findall(r"\w+", (t or "").lower().replace("ё", "е"))


def mark_echo(days=30):
    """Her own voice caught in the log (a window over her speech, an echo after
    it): a short clip whose words are her reply's words of the same minutes ->
    "echo" in its json (not labelled, not proposed, «Ева (эхо)» on the page).
    New windows are marked as they are heard; this finds the older ones."""
    import psycopg
    import datetime
    st = S()
    with psycopg.connect(st.VOICE_DSN, connect_timeout=5) as c:
        replies = c.execute("SELECT ts, text FROM utterances WHERE role = 'assistant'"
                            " AND ts > now() - make_interval(days => %s)", (days + 1,)).fetchall()
    replies = [(ts.timestamp(), set(_words(t))) for ts, t in replies]
    n = 0
    for day in st.log_days()[-days - 1:]:
        d = os.path.join(st.LOG_DIR, day)
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json") or "-raw" in fn:
                continue
            p = os.path.join(d, fn)
            try:
                info = json.load(open(p, encoding="utf-8"))
            except (OSError, ValueError):
                continue
            words = _words(info.get("text"))
            if not words or info.get("echo") or info.get("correct") or (info.get("duration") or 99) > 4:
                continue
            t = datetime.datetime.strptime(day + fn[:6], "%Y-%m-%d%H%M%S").timestamp()
            near = set().union(*[w for ts, w in replies if -180 <= ts - t <= 120] or [set()])
            # cut words at the edges («прогна») spoil a few: half of two or more is enough
            if near and sum(w in near for w in words) / len(words) >= (0.5 if len(words) >= 2 else 1.0):
                info["echo"] = True
                info.pop("who", None)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(info, f, ensure_ascii=False)
                n += 1
    return n


def label_heard(days=30):
    """The voice group of every heard-only clip with none kept yet (existing
    groups only): the admin page shows strangers as «Неизвестный N»."""
    if LABEL["state"] == "running":
        return dict(LABEL)
    LABEL.update(state="running", done=0, total=0, labelled=0)

    def run():
        import hear
        vb = S().VOICES
        mark_echo(days)
        todo = [b for b, i in _heard_clips(days, set()) if not i.get("who")]
        LABEL["total"] = len(todo)

        def tick():
            LABEL["done"] += 1
        have = prints(todo, tick)
        keys = [b for b in todo if b in have]
        res = vb.identify_many([have[b][0] for b in keys], [have[b][1] for b in keys], clips=keys)
        guests = vb.guests_of([have[b][0] for b in keys])
        for b, (label, sim, known), (g, gsim) in zip(keys, res, guests):
            if not known and g:
                label, sim = g, gsim
            if label and label != "unknown":
                hear.note_who(b, None, label, sim)
                LABEL["labelled"] += 1
        LABEL.update(state="done", done=LABEL["total"])
    threading.Thread(target=run, daemon=True).start()
    return dict(LABEL)


# ---- the unknown voices of a day, gathered into groups for the journal's filter (user, 2026-12-30: 771 «unknown»
# a day are the same few people). A group is for a person to listen to and name: named by itself it was wrong too
# often (26 right, 6 wrong, 10 strangers given a family name on the corrected clips).
GROUP_AT = 0.6       # average likeness inside a group (0.55 mixed two of the family)
GROUP_MIN = 5        # phrases; fewer - «the rest»
GROUP_SEC = 1.5      # a shorter phrase tells too little about the voice
GROUP_MAX = 3000     # prints at once: a day of the TV has 9000 clips
NEAR_SIM, NEAR_LEAD = 0.6, 0.05     # «looks like X» for one phrase
TEACH = 12           # the most typical phrases of a named group go into the voice, not all: a big group may be mixed


def _day_prints(audios):
    """{clip: (emb, dur)} of the kept prints; a split clip - its longest part. Nothing is computed from sound here."""
    import psycopg
    out, days = {}, sorted({a.split("/")[0] for a in audios})
    want = set(audios)
    with psycopg.connect(S().VOICE_DSN, connect_timeout=5) as c:
        for d in days:
            for a, dur, emb in c.execute("SELECT audio, dur, emb FROM voice_clip_prints WHERE audio LIKE %s", (d + "/%",)):
                base = a.split("#")[0]
                if base in want and (a == base or base not in out or (out[base][2] and (dur or 0) > out[base][1])):
                    out[base] = (emb, dur or 0.0, a != base)
    return {k: v[:2] for k, v in out.items()}


def _cluster(Y, at):
    """Average-linkage clusters of unit rows -> lists of indices, the biggest first."""
    import numpy as np
    n = len(Y)
    if not n:
        return []
    M = (Y @ Y.T).astype(np.float32)
    np.fill_diagonal(M, -9)
    size, cl = np.ones(n, dtype=np.float32), [[i] for i in range(n)]
    best = M.argmax(1)
    val = M[np.arange(n), best]
    while True:
        i = int(val.argmax())
        if val[i] < at:
            break
        j = int(best[i])
        M[i] = (M[i] * size[i] + M[j] * size[j]) / (size[i] + size[j])
        M[i, i] = M[i, j] = -9
        M[:, i] = M[i]
        M[j] = -9
        M[:, j] = -9
        size[i] += size[j]
        cl[i] += cl[j]
        cl[j] = []
        val[j] = -9
        for k in {i, *np.where((best == i) | (best == j))[0].tolist()}:
            if cl[k]:
                best[k] = M[k].argmax()
                val[k] = M[k, best[k]]
        up = np.where(M[:, i] > val)[0]
        best[up], val[up] = i, M[up, i]
    return sorted((q for q in cl if q), key=len, reverse=True)


def _unit_mean(Y):
    import numpy as np
    z = Y.mean(0)
    return z / max(float(np.linalg.norm(z)), 1e-9)


def groups(audios):
    """Clips nobody was named for -> {"groups": [{id, n, names, sim, sure}], "items": {clip: {g?, near?}}}.
    names: whose voice the group is like - one, or two that are too close to tell; [] - like nobody at home.
    sure: today's voice base knows these phrases by itself (it learnt since)."""
    import numpy as np
    vb = S().VOICES
    have = _day_prints(audios)
    keys = sorted((k for k in have if have[k][1] >= GROUP_SEC), reverse=True)[:GROUP_MAX]
    if not keys:
        return {"groups": [], "items": {}}
    X = vb._rows([have[k][0] for k in keys])
    res = vb.identify_many(X, [have[k][1] for k in keys], skip_same=SAME, clips=keys)
    own = np.asarray(vb.self_sims(X)) >= SELF_MAX           # her echo is nobody's group
    fam = {k: vb._rows(v) for k, v in vb._voices().items() if vb.family(k) and v}
    names = list(fam)
    out, items, sure, rest = [], {}, {}, []
    for i, (label, _, known) in enumerate(res):
        if own[i]:
            continue
        if known and vb.family(label):
            sure.setdefault(label, []).append(i)
        else:
            rest.append(i)
    if names and rest:
        P = np.stack([(X[rest] @ fam[k].T).max(1) for k in names], 1)
        for r, i in enumerate(rest):
            o = np.argsort(-P[r])
            lead = float(P[r, o[0]] - P[r, o[1]]) if len(o) > 1 else 1.0
            if P[r, o[0]] >= NEAR_SIM and lead >= NEAR_LEAD:
                items[keys[i]] = {"near": names[o[0]]}
    for k, q in sorted(sure.items(), key=lambda x: -len(x[1])):
        out.append({"id": "sure-" + k, "n": len(q), "names": [k], "sim": None, "sure": True})
        for i in q:
            items[keys[i]] = {"g": "sure-" + k}
    cent = {k: _unit_mean(v) for k, v in fam.items() if len(v) >= 5}
    for q in _cluster(X[rest], GROUP_AT):
        if len(q) < GROUP_MIN:
            break
        q = [rest[i] for i in q]
        z = _unit_mean(X[q])
        sc = sorted(((float(z @ v), k) for k, v in cent.items()), reverse=True)
        near = [k for s, k in sc[:2] if sc[0][0] >= GROUP_AT and sc[0][0] - s < 0.08]
        gid = keys[min(q)]
        out.append({"id": gid, "n": len(q), "names": near, "sim": round(sc[0][0], 2) if sc else None, "sure": False})
        for i in q:
            items.setdefault(keys[i], {})["g"] = gid
    return {"groups": out, "items": items}


def teach_group(speaker, audios):
    """A group a person listened to and named: its most typical phrases into that voice. Those the base surely
    takes for another one of the family are left out, and so are those nearer to another one: of the 12 most typical
    phrases of a group like Лиза five were nearer to Ольга (2026-12-30) - a big group may hold two people."""
    import numpy as np
    import purity
    st, vb = S(), S().VOICES
    have = _day_prints(purity.clean(audios))      # several people's phrases never teach a voice (user, 2026-12-30)
    keys = [k for k in have if have[k][1] >= GROUP_SEC]
    if not keys:
        return {"taught": 0}
    X = vb._rows([have[k][0] for k in keys])
    res = vb.identify_many(X, [have[k][1] for k in keys], skip_same=SAME, clips=keys)
    fam = {k: (X @ vb._rows(v).T).max(1) for k, v in vb._voices().items() if vb.family(k) and v}
    mine = next((v for k, v in fam.items() if vb.same_person(k, speaker)), None)
    other = [v for k, v in fam.items() if not vb.same_person(k, speaker)]
    if mine is None:
        return {"taught": 0}
    lead = mine - np.max(other, 0) if other else mine
    taught, tried = 0, 0
    for i in np.argsort(-(X @ _unit_mean(X))):
        label, _, known = res[i]
        if (known and not vb.same_person(label, speaker)) or lead[i] < 0:
            continue
        if taught >= TEACH or tried >= 3 * TEACH:
            break
        tried += 1
        e = st.clip_emb(keys[i])                 # refuses a phrase of two voices
        if "error" not in e and vb.add_corrected(speaker, e["emb"], None, keys[i], None):
            taught += 1
    return {"taught": taught}

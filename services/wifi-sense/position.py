"""Where a person is in the room, from the net's links: learnt on recordings where a camera was the teacher.

DATA/plan.json, edited on the admin page «Датчики» (parts of the room's width and height, 0..1):
    {"room": [[x, y], ...],  the walls      "aspect": width / height,
     "items": [{"id", "name", "kind": node|router|camera|hub|thing, "x", "y"}],
     "spots": [{"name", "x", "y", "f": [shoulders x, shoulders y, torso] }]}
spots: places the person stood at on request, as the camera saw them (f, parts of the frame; absent for a place
the camera does not see) and where they are on the plan. A recording made AT a spot (no camera) is that place. A camera sees a person in its picture, not on the floor: a pose becomes a place on the plan by its
likeness to the spots, so moving a spot on the page and training again moves the map.

The model: the most alike learnt windows (each link's mean channel shape over 1 s) answer. The shape drifts within hours (an empty
room over a night changed as much as a person does, 2026-11-29): `far` says how unlike anything learnt the
channel is now, and the page shows the camera's truth next to the guess when asked."""
import glob
import json
import os
import time

import numpy as np

W, NC = 1.0, 51
MIN_FRAMES = 3


def pose_features(kp):
    """people x 17 x 3 of one frame -> (shoulders x, shoulders y, torso height), score of the surest person; or None."""
    sc = np.where(np.isfinite(kp[..., 2]).all(-1), np.nan_to_num(kp[..., 2]).mean(-1), -1) if len(kp) else np.array([])
    if not len(sc) or sc.max() < 0:
        return None
    p = kp[sc.argmax()]
    if np.nanmean(p[:, 2]) < .3:
        return None
    sh, hip = p[[5, 6], :2].mean(0), p[[11, 12], :2].mean(0)
    return np.array([sh[0], sh[1], abs(hip[1] - sh[1])], np.float32)


SCALE = np.array([1.0, 1.5, 2.0], np.float32)       # a part of the frame in x, in y, of torso height, made comparable


def to_plan(f, spots):
    """A pose's features -> the place on the plan: the spots weighed by likeness."""
    spots = [s for s in spots if s.get("f")]
    if not spots:
        return None
    d2 = np.array([(((f - np.array(s["f"])) * SCALE) ** 2).sum() for s in spots])
    w = 1 / (d2 + .0015) ** 2
    w /= w.sum()
    return np.array([(w * [s["x"] for s in spots]).sum(), (w * [s["y"] for s in spots]).sum()])


def window(t, a, lo, hi):
    """The mean shape of a link in [lo, hi), or NaN."""
    i, j = np.searchsorted(t, lo), np.searchsorted(t, hi)
    if j - i < MIN_FRAMES:
        return np.full(NC, np.nan, np.float32)
    x = a[i:j]
    return x.mean(0)


NEAR = 15


class Model:
    """The learnt windows as they are and the place of each (NaN = nobody): the NEAR most alike answer. A ridge on
    the same windows missed by 0.35 of the room's height where this missed by 0.03 (2026-11-29, another recording
    of the same morning) and put an empty room's person into its middle."""

    def __init__(self, links, mean, std, lib, place, typical):
        self.links, self.mean, self.std = links, mean, std
        self.lib, self.place, self.typical = lib, place, typical
        self.sq = lib ** 2

    def guess(self, shapes):
        """{link: shape} of the last second -> {x, y, here, far}; here 0..1 = how many of the most alike windows
        had a person, far ~1 = as like the learnt as they are to each other. None: too few links."""
        x = np.concatenate([shapes.get(k, np.full(NC, np.nan, np.float32)) for k in self.links])
        got = np.isfinite(x)
        if got.mean() < .4:
            return None
        z = np.clip((x[got] - self.mean[got]) / self.std[got], -6, 6).astype(np.float32)
        lib = self.lib[:, got]
        d = np.sqrt(np.maximum((self.sq[:, got].sum(1) + (z ** 2).sum() - 2 * lib @ z) / got.sum(), 0))
        ix = np.argpartition(d, NEAR)[:NEAR]
        w = 1 / (d[ix] + .05) ** 2
        full = np.isfinite(self.place[ix, 0])
        out = {"here": round(float((w * full).sum() / w.sum()), 2),
               "far": round(float(np.sort(d[ix])[:5].mean() / max(self.typical, 1e-6)), 2)}
        if full.any():
            q = w[full] / w[full].sum()
            out.update(x=round(float(q @ self.place[ix][full, 0]), 3), y=round(float(q @ self.place[ix][full, 1]), 3))
        return out


def load_recording(p):
    """-> links, pose times, poses, place (poses and place None: nobody was there)."""
    d = np.load(p)
    links = {}
    for k in {n.split("/")[0] for n in d.files if ">" in n}:
        t, a = d[k + "/t"], d[k + "/amp"].astype(np.float32)
        if len(t) >= 60 and len(t) / max(1, t[-1] - t[0]) > 3:
            links[k] = (t, a / np.maximum(a.mean(1, keepdims=True), 1e-6 if k + "/quiet" in d.files else 1))
            if k + "/quiet" in d.files:
                links[k] += (float(d[k + "/quiet"]),)
    place = str(d["place"]) if "place" in d.files else None
    return (links, d["pose/t"], d["pose/kp"], place) if "pose/kp" in d.files else (links, None, None, place)


def windows(rec, links, spots, step=.4):
    """-> (windows x features, their places; NaN place = nobody)"""
    lk, t, kp, place = rec
    X, Y = [], []
    spot = next((s for s in spots if s["name"] == place), None) if place else None
    if place and not spot:
        return np.array(X), np.array(Y)                # the place was taken off the plan
    if t is None:
        a, b = max(v[0][0] for v in lk.values()), min(v[0][-1] for v in lk.values())
    else:
        a, b = t[0], t[-1]
    for c in np.arange(a + 1, b - 1, step):
        y = np.array([spot["x"], spot["y"]] if spot else [np.nan, np.nan])
        if t is not None and not spot:
            fs = [f for i in np.where(np.abs(t - c) < .5)[0] if (f := pose_features(kp[i])) is not None]
            if not fs:
                continue
            y = to_plan(np.mean(fs, 0), spots)
        X.append(np.concatenate([window(*lk[k], c - W / 2, c + W / 2) for k in links]))
        Y.append(y)
    return np.array(X, np.float32), np.array(Y)


def train(files, spots):
    """files: recordings with poses (somebody) and without (nobody) -> (Model, report). The report's error: each
    recording with poses asked by a model learnt on the others."""
    if not files:
        raise ValueError("записей мест ещё нет")
    recs = {p: load_recording(p) for p in files}
    links = sorted(set.intersection(*[set(r[0]) for r in recs.values()]))
    if not links or not spots:
        raise ValueError("no common links or no spots")
    D = {p: windows(r, links, spots) for p, r in recs.items()}
    D = {p: v for p, v in D.items() if len(v[0])}

    def build(use):
        X, Y = np.concatenate([D[p][0] for p in use]), np.concatenate([D[p][1] for p in use])
        m, s = np.nanmean(X, 0), np.nanstd(X, 0) + 1e-4
        Z = np.clip(np.nan_to_num((X - m) / s), -6, 6).astype(np.float32)
        part = Z[::-(-len(Z) // 500)]
        dd = np.sqrt(np.maximum((part ** 2).mean(1)[:, None] + (part ** 2).mean(1) - 2 * part @ part.T / part.shape[1], 0))
        np.fill_diagonal(dd, np.inf)
        return Model(links, m, s, Z, Y.astype(np.float32), float(np.median(np.sort(dd, 1)[:, :5].mean(1))))
    rep = {"windows": int(sum(len(v[0]) for v in D.values())), "links": len(links), "files": [os.path.basename(p) for p in D],
           "made": time.strftime("%Y-%m-%d %H:%M"), "error": None, "guess_error": None, "seen": None, "nobody_right": None}
    err, base, seen, away = [], [], [], []
    for p in D:
        others = [q for q in D if q != p]
        if not any(np.isfinite(D[q][1][:, 0]).any() for q in others):
            continue
        m = build(others)
        mean = np.nanmean(np.concatenate([D[q][1] for q in others]), 0)
        nobody_known = any(not np.isfinite(D[q][1]).all() for q in others)
        for x, y in list(zip(*D[p]))[::3]:
            g = m.guess({k: x[i * NC:(i + 1) * NC] for i, k in enumerate(links)})
            if g is None:
                continue
            if np.isfinite(y[0]):
                seen.append(g["here"] > .5)
                if "x" in g:
                    err.append(np.hypot(g["x"] - y[0], g["y"] - y[1]))
                    base.append(np.hypot(mean[0] - y[0], mean[1] - y[1]))
            elif nobody_known:
                away.append(g["here"] <= .5)
    if err:
        rep.update(error=round(float(np.median(err)), 3), guess_error=round(float(np.median(base)), 3), seen=round(float(np.mean(seen)), 2))
    if away:
        rep["nobody_right"] = round(float(np.mean(away)), 2)
    return build(list(D)), rep


def save(model, report, path):
    np.savez_compressed(path, links=np.array(model.links), mean=model.mean, std=model.std, lib=model.lib, place=model.place,
                        typical=model.typical, report=json.dumps(report))


def load(path):
    d = np.load(path)
    return Model([str(x) for x in d["links"]], d["mean"], d["std"], d["lib"], d["place"], float(d["typical"])), json.loads(str(d["report"]))


def usable(data):
    """The recordings a model is learnt on: with poses, or labelled empty* (nobody there)."""
    poses = set(recordings_with_pose(data))
    out = []
    for p in sorted(glob.glob(os.path.join(data, "*.npz"))):
        f = os.path.basename(p)
        if f.endswith(".tmp.npz") or not (f.startswith(("empty", "at_", "mix_", "pt_", "pm_")) or f in poses):
            continue
        with np.load(p) as d:
            # v5: the nodes' numbers are the hub's; an older recording names other links
            if "v" in d.files and int(d["v"]) >= 5:
                out.append(f)
    return out


def recordings_with_pose(data):
    out = []
    for p in sorted(glob.glob(os.path.join(data, "*.npz"))):
        try:
            with np.load(p) as d:
                if "pose/kp" in d.files:
                    out.append(os.path.basename(p))
        except Exception:
            continue
    return out

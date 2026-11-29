"""In which place of the home somebody moves: how much each link's channel moves, against its own noise.

The still shape of the channel remembered the recording, not the room: learnt in one recording it told the
halves of a recording apart by 100 % and then showed a man of one room in another (2026-11-29). Motion is a thing
of now - the link next to him bends, the others do not - and it does not drift with the furniture or the night.

    move(t, shapes, lo, hi)   the link's motion in a window: log(slow change / frame to frame noise); ~0 = quiet
    Rooms.learn(recordings)   recordings made AT a place (40 s of walking about it), empty ones = the quiet
    Rooms.step(features, now) -> {place: {"moving", "level" 1 .. 0, "ago"}}: EVERY place on its own, several at once -
                              people walk all over the home, one «where is the person» is a wrong question
                              (2026-11-29). A place's share in what moves: the links' motions taken apart into the
                              places' own patterns, none negative (act 1 = as when it was recorded)."""
import numpy as np

W = 3.0                       # s of a window
FAST = 1.5                    # s: the beginning of a motion is looked for in a shorter one too
BURST, FLASH = 2.2, .4        # a link's bend against its quiet floor over FLASH s: one wave of a hand is this (the circle
                              # on the page); its place lights up by it alone, no window to wait for (2026-11-29)
QUIET = .35                   # a window whose strongest links move less than this tells nothing
FLOOR = .22                   # the spread of a quiet link's number, at least
ON, SIGMA = .5, 2.5           # a place's share in its recorded motion that is motion: ON, or less where its own links
                              # answer so loudly that SIGMA of their noise is less (a fidget of a sitting man)
FALL = 2.0                    # s: a figure comes at once (the user, 2026-11-29) and the share falls slowly
FADE = 45.0                   # s: the figure fades away after the last motion, to nothing (the user, 2026-11-29)
NEAR = 10.0                   # s: a place that moved so lately may be what a neighbour's link answers to
LEFT, STAY = 8.0, 15.0        # s: an empty place that comes alive within LEFT of a place's last motion = he went
                              #    over there: the place he left fades in STAY


def move(t, a, lo, hi):
    i, j = np.searchsorted(t, lo), np.searchsorted(t, hi)
    if j - i < 8:
        return np.nan
    x = a[i:j]
    n = max(2, (j - i) // 6)
    edges = np.linspace(0, len(x), n + 1).astype(int)
    g = np.array([x[p:q].mean(0) for p, q in zip(edges[:-1], edges[1:])])
    noise = np.abs(np.diff(x, axis=0)).mean() / np.sqrt(max(1.0, len(x) / n))
    return float(np.log(max(g.std(0).mean(), 1e-6) / max(noise, 1e-6)))


class Bend:
    """One link's bend now against its quiet floor, frame by frame (the boards' measure)."""

    def __init__(self):
        self.fast = self.slow = None
        self.seen, self.quiet, self.bend, self.ratio = 0, 0.0, 0.0, 1.0

    def add(self, x):
        if self.fast is None:
            self.fast, self.slow = x.copy(), x.copy()
        self.fast += .3 * (x - self.fast)
        self.slow += .02 * (x - self.slow)
        d = self.bend = float(np.abs(self.fast - self.slow).mean())
        self.seen += 1
        if self.seen < 150:
            self.quiet = d
        else:
            self.quiet = self.quiet + .03 * (d - self.quiet) if d < self.quiet else self.quiet * 1.0001
            self.ratio = d / max(self.quiet, 1e-4)
        return self.ratio


def flashes(t, a, step=.2):
    """The link's bend ratio over FLASH s, all along a recording (its first seconds, the floor unknown yet, left out)."""
    q = Bend()
    r = np.array([q.add(x) for x in a])
    out = [r[(t > c - FLASH) & (t <= c)] for c in np.arange(t[0] + 8, t[-1], step)]
    return np.array([x.mean() for x in out if len(x) >= 3])


def strength(f):
    """How much moves at all: the mean of the two strongest links."""
    v = np.sort(f[np.isfinite(f)])
    return float(v[-2:].mean()) if len(v) else 0.0


class Rooms:
    def __init__(self, links, base, spread, places, means, level=None, leak=None):
        self.links, self.base, self.spread, self.places, self.means = links, base, spread, places, means
        self.act, self.on, self.last, self.at = np.zeros(len(places)), np.zeros(len(places), bool), [None] * len(places), None
        self.fade, self.level = [FADE] * len(places), np.zeros(len(places))
        loud = np.linalg.norm(np.maximum(means - base, 0) / spread, axis=1)
        self.need = np.clip(SIGMA / np.maximum(loud, 1e-6), .25, ON)
        # the links a place is told by: the loudest and those near it
        A = np.maximum(means - base, 0) / spread
        self.own = [np.where(v >= max(.8, .5 * v.max()))[0] for v in A]
        # a burst of a link is one above its level; above its leak while the place it leaks from is alive: a figure stood
        # in an empty room as long as somebody sat in the next one (2026-11-29)
        self.ceil = np.full(len(links), BURST) if level is None else np.array(level)
        self.leak = np.full((len(places), len(links)), BURST) if leak is None else np.array(leak)

    @classmethod
    def learn(cls, recs, step=.5):
        """recs: [(place or None, {link: (t, shapes)})] -> (Rooms, report)"""
        links = sorted(set().union(*[set(L) for _, L in recs]))
        rows = []
        for n, (place, L) in enumerate(recs):
            if not L:
                continue
            a, b = min(v[0][0] for v in L.values()), max(v[0][-1] for v in L.values())
            for c in np.arange(a, b - W, step):
                f = np.array([move(*L[k], c, c + W) if k in L else np.nan for k in links])
                rows.append((n, place, (c - a) / max(b - a, 1), f))
        X = np.array([r[3] for r in rows])
        # a link heard through one recording is enough: a node that moved has only the newer ones
        src = np.array([r[0] for r in rows])
        ok = np.max([np.isfinite(X[src == n]).mean(0) for n in set(src)], 0) > .5
        links, X = [k for k, o in zip(links, ok) if o], X[:, ok]
        if not links:
            raise ValueError("ни одной живой линии в записях")
        act = np.array([strength(f) > QUIET for f in X])
        P = np.array([r[1] or "" for r in rows])
        quiet = X[~act] if (~act).sum() > 10 else np.sort(X, 0)[:max(5, len(X) // 5)]
        base, spread = [], []
        for k in range(X.shape[1]):
            v = quiet[:, k][np.isfinite(quiet[:, k])]
            if len(v) < 5:
                v = np.sort(X[:, k][np.isfinite(X[:, k])])
                v = v[:max(5, len(v) // 5)]
            base.append(np.median(v))
            spread.append(max(v.std(), FLOOR))
        base, spread = np.array(base), np.array(spread)
        places = [str(p) for p in dict.fromkeys(P) if p and (act & (P == p)).sum() >= 4]
        if not places:
            raise ValueError("в записях мест не видно движения")
        half = np.array([r[2] for r in rows])

        rec = np.array([r[0] for r in rows])

        def fit(use):
            """A place's pattern: the median of its moving windows; with several recordings the least of them, link
            by link - a neighbour who walked during one of them is not in the other."""
            out = []
            for p in places:
                per = [np.nanmedian(np.where(np.isfinite(X), X, base)[m], 0) for n in set(rec[P == p]) if (m := use & act & (P == p) & (rec == n)).sum() >= 3]
                out.append(np.min(per, 0) if per else base)
            return np.array(out)
        # each place learnt on its first half, asked on the second
        right = {}
        M = fit(half < .5)
        for p in places:
            q = X[(half > .58) & act & (P == p)]
            if len(q):
                r = cls(links, base, spread, places, M)
                right[p] = round(float(np.mean([int(np.argmax(r.shares(f))) == places.index(p) for f in q])), 2)
        rep = {"places": {p: int((act & (P == p)).sum()) for p in places}, "right": right, "links": len(links), "windows": len(X),
               "weak": sorted({str(r) for r in P if r} - set(places))}
        r = cls(links, base, spread, places, fit(half <= 1))
        for i, k in enumerate(links):
            by = {}
            for pl, L in recs:
                if k in L and len(L[k][0]) >= 250 and len(q := flashes(*L[k])) > 20:
                    by.setdefault(pl, []).append(q)
            for n, p in enumerate(places):
                if p in by:
                    r.leak[n, i] = max(BURST, min(np.percentile(q, 97) for q in by[p]))
            strange = [np.percentile(q, 99) for pl, v in by.items() for q in v if not any(pl == p and i in r.own[n] for n, p in enumerate(places))]
            if strange:
                r.ceil[i] = max(BURST, min(strange))
        rep["burst"] = {p: {links[i]: {"": round(float(r.ceil[i]), 1), **{q: round(float(r.leak[n, i]), 1) for n, q in enumerate(places) if q != p}}
                            for i in r.own[k]} for k, p in enumerate(places)}
        return r, rep

    def shares(self, f):
        """The places' shares in the motion f: non-negative least squares over the measured links, a sparse one
        (a little of every place is dearer than one place whole)."""
        got = np.isfinite(f)
        A = np.maximum((self.means - self.base)[:, got], 0) / self.spread[got]
        A = np.where(A < .8, 0, A)                # a link that hardly answers to a place says nothing of it
        y = np.maximum(f[got] - self.base[got], 0) / self.spread[got]
        n = len(self.places)
        G, h, x = A @ A.T, A @ y - .6, np.zeros(n)
        for _ in range(60):
            for k in range(n):
                if G[k, k] > 1e-6:
                    x[k] = max(0.0, (h[k] - G[k] @ x + G[k, k] * x[k]) / G[k, k])
        return np.minimum(x, 2.0)

    def step(self, f, now, quick=None, flash=None):
        """f: the links' motions in W; quick: in FAST; flash: their bend ratios over FLASH."""
        dt = .5 if self.at is None else min(2.0, max(.05, now - self.at))
        self.at = now
        got = self.shares(f) if quick is None else np.maximum(self.shares(f), self.shares(quick))
        self.act += np.minimum(1.0, dt / np.where(got > self.act, 1e-3, FALL)) * (got - self.act)
        lively = [n for n in range(len(self.places)) if self.last[n] is not None and now - self.last[n] < NEAR]
        out, was = {}, [v > 0 for v in self.level]
        for k, p in enumerate(self.places):
            hit = flash is not None and any(flash[i] > max([self.ceil[i]] + [self.leak[n, i] for n in lively if n != k]) for i in self.own[k])
            self.on[k] = hit or self.act[k] > self.need[k] * (.5 if self.on[k] else 1)
            if self.on[k]:
                self.last[k], self.fade[k] = now, FADE
                if not was[k]:                     # it was empty: somebody came, perhaps from a place just gone quiet
                    q = [i for i in range(len(self.places)) if i != k and not self.on[i] and self.last[i] and now - self.last[i] < LEFT]
                    if q:
                        self.fade[max(q, key=lambda i: self.last[i])] = STAY
        for k, p in enumerate(self.places):
            ago = None if self.last[k] is None else now - self.last[k]
            self.level[k] = 0.0 if ago is None else max(0.0, 1 - ago / self.fade[k])
            out[p] = {"act": round(float(self.act[k]), 2), "moving": bool(self.on[k]), "here": bool(self.level[k] > 0),
                      "level": round(float(self.level[k]), 3), "ago": None if ago is None else round(ago, 1)}
        return out

    def dump(self):
        return {"links": self.links, "base": self.base.tolist(), "spread": self.spread.tolist(), "places": self.places, "means": self.means.tolist(), "level": self.ceil.tolist(), "leak": self.leak.tolist()}

    @classmethod
    def restore(cls, d):
        return cls(d["links"], np.array(d["base"]), np.array(d["spread"]), d["places"], np.array(d["means"]), d.get("level"), d.get("leak"))

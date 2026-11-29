"""In which place of the home somebody moves: how much each link's channel moves, against its own noise.

The still shape of the channel remembered the recording, not the room: learnt in one recording it told the
halves of a recording apart by 100 % and then showed a man of one room in another (2026-11-29). Motion is a thing
of now - the link next to him bends, the others do not - and it does not drift with the furniture or the night.

    move(t, shapes, lo, hi)   the link's motion in a window: log(slow change / frame to frame noise); ~0 = quiet
    Rooms.learn(recordings)   recordings made AT a place (40 s of walking about it), empty ones = the quiet
    Rooms.step(features, now) -> {"place", "p": {place: 0..1}, "moving", "since"}: the belief, kept while nothing
                              moves: a man who sits still has not left the room he was last seen moving in."""
import numpy as np

W = 3.0                       # s of a window
QUIET = .35                   # a window whose strongest links move less than this tells nothing
FLOOR = .22                   # the spread of a quiet link's number, at least
TAU = 4.0                     # s: how fast the belief follows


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


def strength(f):
    """How much moves at all: the mean of the two strongest links."""
    v = np.sort(f[np.isfinite(f)])
    return float(v[-2:].mean()) if len(v) >= 2 else 0.0


class Rooms:
    def __init__(self, links, base, spread, places, means):
        self.links, self.base, self.spread, self.places, self.means = links, base, spread, places, means
        self.logp, self.at, self.place, self.since, self.moved = None, None, None, None, None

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
        ok = np.isfinite(X).mean(0) > .5
        links, X = [k for k, o in zip(links, ok) if o], X[:, ok]
        if not links:
            raise ValueError("ни одной живой линии в записях")
        act = np.array([strength(f) > QUIET for f in X])
        P = np.array([r[1] or "" for r in rows])
        quiet = X[~act] if (~act).sum() > 10 else np.sort(X, 0)[:max(5, len(X) // 5)]
        base = np.nanmedian(quiet, 0)
        spread = np.maximum(np.nanstd(quiet, 0), FLOOR)
        places = [str(p) for p in dict.fromkeys(P) if p and (act & (P == p)).sum() >= 4]
        if not places:
            raise ValueError("в записях мест не видно движения")
        half = np.array([r[2] for r in rows])

        def fit(use):
            return np.array([np.nanmean(np.where(np.isfinite(X), X, base)[use & act & (P == p)], 0) if (use & act & (P == p)).any() else base for p in places])
        # each place learnt on its first half, asked on the second
        right = {}
        M = fit(half < .5)
        for p in places:
            q = X[(half > .58) & act & (P == p)]
            if len(q):
                r = cls(links, base, spread, places, M)
                right[p] = round(float(np.mean([places[int(np.argmax(r.score(f)))] == p for f in q])), 2)
        rep = {"places": {p: int((act & (P == p)).sum()) for p in places}, "right": right, "links": len(links), "windows": len(X),
               "weak": sorted({str(r) for r in P if r} - set(places))}
        return cls(links, base, spread, places, fit(half <= 1)), rep

    def score(self, f):
        """The log likelihood of each place; only links that were measured count."""
        got = np.isfinite(f)
        z = (f[got] - self.means[:, got]) / (1.6 * self.spread[got])
        return -.5 * (z ** 2).clip(0, 9).sum(1) / max(1, got.sum()) * min(got.sum(), 6)

    def step(self, f, now):
        n = len(self.places)
        if self.logp is None:
            self.logp, self.at = np.full(n, -np.log(n)), now
        dt, self.at = max(0.0, now - self.at), now
        s = strength(f)
        moving = s > QUIET
        if moving:
            # the belief leaks towards «anywhere» with time and takes the new word
            k = np.exp(-dt / TAU)
            self.logp = k * self.logp + min(1.0, dt / 1.0) * self.score(f)
            self.logp -= np.log(np.exp(self.logp - self.logp.max()).sum()) + self.logp.max()
            self.moved = now
        p = np.exp(self.logp)
        best = int(np.argmax(p))
        if moving and p[best] > .6 and self.places[best] != self.place:
            self.place, self.since = self.places[best], now
        return {"place": self.place, "p": {q: round(float(v), 2) for q, v in zip(self.places, p)}, "moving": bool(moving),
                "strength": round(s, 2), "since": self.since, "moved": self.moved}

    def dump(self):
        return {"links": self.links, "base": self.base.tolist(), "spread": self.spread.tolist(), "places": self.places, "means": self.means.tolist()}

    @classmethod
    def restore(cls, d):
        return cls(d["links"], np.array(d["base"]), np.array(d["spread"]), d["places"], np.array(d["means"]))

"""In which places of the home somebody moves: a small network over ALL the links at once, every place on its own.

The still shape of the channel remembered the recording, not the room (a man of one room was shown in another,
2026-11-29), so only motion is looked at: a thing of now, the link next to him bends, the others do not. A rule of
one link a room failed where links cross: the kids' room answered to the next one, and had four links of its own.

    move(t, shapes, lo, hi)   the link's motion in a window: log(slow change / frame to frame noise); ~0 = quiet
    Bend                      its bend against its quiet floor, frame by frame: one wave of a hand
    Rooms.learn(recordings)   recordings made AT a place (90 s of walking about it), None = nobody at home
    Rooms.step(features, now) -> {place: {"moving", "level" 1 .. 0, "ago"}}: several at once - people walk all over
                              the home, one «where is the person» is a wrong question

The network sees three numbers a link (bend over FLASH, motion over FAST and W), each against its own quiet. It is
taught on mixtures made of the recordings: any set of places together (the larger motion link by link), weaker and
only just begun motions, links that are silent. A place's answer is its own, so the sum of people is not asked.

Where IN the room: a recording walked by a route (points of the plan by the second, "path") is remembered window by
window; the point now is the middle of the points of the windows most like this moment, as one walks between them (floor.py). A
room never walked by a route has its one marker."""
import numpy as np

from floor import Floor, inside

W, FAST, FLASH = 3.0, 1.5, .4  # s: the windows of the three numbers
ON, OFF = .65, .4             # the network's word: moving above, quiet below
RISE, FALL = .25, 2.0         # s: a figure comes at once (the user, 2026-11-29); one lone sample is no motion
FADE = 45.0                   # s: the figure fades away after the last motion, to nothing
LEFT, STAY = 8.0, 15.0        # s: an empty place that comes alive within LEFT of a place's last motion = he went
#                               over there: the place he left fades in STAY
ACTIVE = 5.0                  # a window of a place's recording counts as motion when some link is so far off its quiet
WALK, RUN, FAR = 1.5, 4.0, 3.0  # m/s of a figure; farther behind than FAR metres - RUN
GO, NEIGHBOURS, SLIDE = 5.0, 15, 1.2   # s to walk to the next point of a route; windows asked; s: how fast the point follows
WEAK = 3.5                    # the same for a point taught on purpose: he moved there, however little is seen of it
QUIET = 3.5                   # a mixture's weaker motion is taught as none
NETS, HIDDEN, MIXED = 5, 32, 30000
VOTERS = 25                   # the nearest taught moments that vote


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

    def __init__(self, quiet=None):
        self.fast = self.slow = None
        self.seen, self.quiet, self.bend, self.ratio = 0 if quiet is None else 150, quiet or 0.0, 0.0, 1.0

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


def numbers(flash, fast, slow):
    """One link's three numbers; flash: the mean bend ratio over FLASH, 0 - unknown."""
    return [np.log(max(flash, .3)) if flash else np.nan, fast, slow]


def features(L, links, step=.2, since=None):
    """-> (times from the beginning, windows x links x 3) of a recording, NaN - the link was not heard."""
    a, b = min(v[0][0] for v in L.values()) + 8, max(v[0][-1] for v in L.values())
    if since is not None:
        a = max(since, a - 5)
    T = np.arange(a, b, step)
    X = np.full((len(T), len(links), 3), np.nan)
    for j, k in enumerate(links):
        if k not in L:
            continue
        t, x = L[k][:2]
        q = Bend(L[k][2] if len(L[k]) > 2 else None)
        r = np.array([q.add(v) for v in x])
        for i, c in enumerate(T):
            s = r[(t > c - FLASH) & (t <= c)]
            X[i, j] = numbers(s.mean() if len(s) >= 2 else 0, move(t, x, c - FAST, c), move(t, x, c - W, c))
    return T - T[0] if len(T) else T, X


def net_make(X, Y, rng, rounds=1500, lr=.01, l2=2e-4):
    d, o = X.shape[1], Y.shape[1]
    p = [rng.normal(0, 1 / np.sqrt(d), (d, HIDDEN)), np.zeros(HIDDEN), rng.normal(0, 1 / np.sqrt(HIDDEN), (HIDDEN, o)), np.zeros(o)]
    m, v = [0 * q for q in p], [0 * q for q in p]
    for t in range(1, rounds + 1):
        i = rng.integers(0, len(X), 256)
        h = np.tanh(X[i] @ p[0] + p[1])
        g = (1 / (1 + np.exp(-(h @ p[2] + p[3]))) - Y[i]) / len(i)
        gh = g @ p[2].T * (1 - h ** 2)
        G = [X[i].T @ gh + l2 * p[0], gh.sum(0), h.T @ g + l2 * p[2], g.sum(0)]
        for k in range(4):
            m[k] = .9 * m[k] + .1 * G[k]
            v[k] = .999 * v[k] + .001 * G[k] ** 2
            p[k] = p[k] - lr * (m[k] / (1 - .9 ** t)) / (np.sqrt(v[k] / (1 - .999 ** t)) + 1e-8)
    return p


def net_ask(p, X):
    return 1 / (1 + np.exp(-(np.tanh(X @ p[0] + p[1]) @ p[2] + p[3])))


def squash(Z):
    return (np.sign(Z) * np.log1p(np.abs(Z))).reshape(len(Z), -1)


def asked(Z):
    """What the network is asked: the links' numbers; a link not heard is its quiet (0). Which links are heard is
    NOT shown to it: that told the recordings' dates apart - after a router moved, only today's had its links, and
    «its links are heard» became the hall while the study stayed dark (2026-11-30). Before, a node that was off while
    the bedroom was taught made «that node is off» the bedroom (2026-11-29): the teaching fills a silent link with a
    real quiet moment of it, never a zero (mix)."""
    return squash(np.nan_to_num(Z))


def fill(Z, quiet, rng):
    """A silent link of a taught moment gets the numbers of a real quiet moment of that link."""
    gap = ~np.isfinite(Z)
    if gap.any() and len(quiet):
        for j in np.unique(np.nonzero(gap)[0]):
            have = np.nonzero(np.isfinite(quiet[:, j, 0]))[0]
            if len(have):
                Z[j] = np.where(gap[j], quiet[have[rng.integers(len(have))], j], Z[j])
    return np.where(np.isfinite(Z), Z, rng.normal(0, 1, Z.shape))


def mix(pools, places, n, rng, quiet, ends):
    """Moments of the home made of the recordings' windows -> (inputs, which places move). All at once, in arrays:
    a loop of one moment at a time took minutes once the points were many (2026-11-30)."""
    L = next(iter(pools.values())).shape[1]
    have = [np.nonzero(np.isfinite(quiet[:, j, 0]))[0] if len(quiet) else np.array([], int) for j in range(L)]

    def calm(m):
        """m moments of real quiet, link by link (a silent link of a taught moment gets one of them)."""
        out = rng.normal(0, 1, (m, L, 3))
        for j, h in enumerate(have):
            if len(h):
                out[:, j] = quiet[h[rng.integers(len(h), size=m)], j]
        return np.where(np.isfinite(out), out, rng.normal(0, 1, out.shape))   # a window without its longer numbers: a NaN
                                                                               # made every label false (2026-11-30)

    X, Y = np.full((n, L, 3), -9.0), np.zeros((n, len(places)))
    for k, p in enumerate(places):
        if not len(pools[p]):
            continue
        on = rng.random(n) < .35
        z = pools[p][rng.integers(len(pools[p]), size=n)]
        z = np.where(np.isfinite(z), z, calm(n))
        z = z * np.where(rng.random(n) < .5, 1.0, rng.uniform(.5, 1, n))[:, None, None]
        begun = rng.random(n) < .3                     # only just begun: the longer windows know little of it yet
        z = np.where(begun[:, None, None], z * np.stack([np.ones(n), rng.uniform(.2, 1, n), rng.uniform(0, .8, n)], 1)[:, None, :], z)
        z = np.where(on[:, None, None], z, -9.0)
        X = np.maximum(X, z)
        Y[:, k] = on & (z.max((1, 2)) > QUIET)
    X = np.maximum(X, rng.normal(0, 1.2, X.shape))
    if len(quiet):                                     # the real quiet, not only the drawn one
        X = np.maximum(X, calm(n))
    X[rng.random((n, L)) < .06] = 0                    # a link that is not heard now: the network sees it quiet
    e = ends.ravel()[rng.integers(ends.size, size=n)]  # a whole node or router is not
    gone = ((ends[None, :, 0] == e[:, None]) | (ends[None, :, 1] == e[:, None])) & (rng.random(n) < .35)[:, None]
    X[gone] = 0
    return asked(X), Y


class Rooms:
    def __init__(self, links, base, spread, places, nets, routes=None, memo=None):
        self.routes, self.xy = routes or {}, {}
        self.memo = memo                       # (taught moving moments as asked, their place's index)
        self.marks, self.floors, self.walker, self.vote, self.size = {}, {}, {}, {}, np.ones(2)
        self.links, self.base, self.spread, self.places, self.nets = links, base, spread, places, nets
        n = len(places)
        self.act, self.on, self.last, self.at = np.zeros(n), np.zeros(n, bool), [None] * n, None
        self.fade, self.level = [FADE] * n, np.zeros(n)

    def norm(self, X):
        Z = (X - self.base) / self.spread
        return np.where(np.isfinite(Z), np.clip(Z, -2, 25), np.nan)

    @classmethod
    def learn(cls, recs):
        """recs: [(place or None, {link: (t, shapes)}, path?, own?)] -> (Rooms, report); path: [(time, x, y)], each held till
        the next; own: only the place's own links were left of it, the others say nothing of it"""
        paths = [r[2] if len(r) > 2 else None for r in recs]
        own = [len(r) > 3 and bool(r[3]) for r in recs]
        recs = [r[:2] for r in recs]
        rng = np.random.default_rng(1)
        links = sorted(set().union(*[set(L) for _, L in recs]))
        if not links:
            raise ValueError("ни одной живой линии в записях")
        R = [(p, *features(L, links, since=None if path is None or not len(path) else path[0][0])) for (p, L), path in zip(recs, paths) if L]
        A = np.concatenate([X for _, _, X in R])
        base, spread = np.zeros(A.shape[1:]), np.ones(A.shape[1:])
        for j in np.ndindex(*base.shape):
            v = np.sort(A[(slice(None),) + j][np.isfinite(A[(slice(None),) + j])])
            v = v[:max(20, int(len(v) * .4))]
            if len(v):
                base[j], spread[j] = np.median(v), max(v.std(), .15)
        r = cls(links, base, spread, [], [])
        rows = [(p, T, np.nan_to_num(r.norm(X)) if o else r.norm(X)) for (p, T, X), o in zip(R, [o for o, (_, L) in zip(own, recs) if L])]
        point = [path is not None and len(path) == 1 for (_, L), path in zip(recs, paths) if L]
        rows = [(p, T, Z, np.nan_to_num(Z, nan=-9.0).max((1, 2)) > (WEAK if o else ACTIVE)) for (p, T, Z), o in zip(rows, point)]
        ends = np.array([k.split(">") for k in links])
        count = {p: int(sum(m.sum() for q, _, _, m in rows if q == p)) for p in dict.fromkeys(p for p, *_ in rows if p)}
        places = [str(p) for p, n in count.items() if n >= 15]
        if not places:
            raise ValueError("в записях мест не видно движения")

        def teach(part, nets):
            pools = {p: np.concatenate([Z[m & part(T)] for q, T, Z, m in rows if q == p]) for p in places}
            return [net_make(*mix(pools, places, MIXED, rng, quiet, ends), rng) for _ in range(nets)]
        quiet = np.concatenate([Z[~m] for _, _, Z, m in rows])

        # each place learnt on the first halves of its recordings, asked on the second ones: it and nobody else
        half, right = teach(lambda T: T < .5 * T[-1], 2), {}
        for k, p in enumerate(places):
            Z = np.concatenate([Z[m & (T > .56 * T[-1])] for q, T, Z, m in rows if q == p])
            if len(Z):
                y = np.mean([net_ask(n, asked(Z)) for n in half], 0) > .5
                right[p] = round(float((y[:, k] & (y.sum(1) == 1)).mean()), 2)
        r = cls(links, base, spread, places, teach(lambda T: T >= 0, NETS))
        moving = [(Z[m], places.index(p)) for p, T, Z, m in rows if p in places and m.any()]
        r.memo = (np.round(np.concatenate([asked(Z) for Z, _ in moving]), 2),
                  np.concatenate([np.full(len(Z), k) for Z, k in moving]))
        for (p, L), path in zip(recs, paths):
            if not L or path is None or not len(path) or p not in places:
                continue
            T, X = features(L, links, since=path[0][0])
            T = T + max(path[0][0], min(v[0][0] for v in L.values()) + 3)
            at = np.searchsorted(path[:, 0], T, side="right") - 1
            ok = (at >= 0) & ((T - path[np.maximum(at, 0), 0] > GO) | (len(path) == 1))     # one point: he stands there already
            z = squash(r.norm(X[ok]))
            was = r.routes.get(p)
            z, xy = np.round(z, 2), path[at[ok], 1:]
            r.routes[p] = (z, xy) if was is None else (np.concatenate([was[0], z]), np.concatenate([was[1], xy]))
        return r, {"routes": {p: len(v[0]) for p, v in r.routes.items()}, "places": count, "right": right, "links": len(links), "windows": len(A), "weak": sorted(set(count) - set(places))}

    def shares(self, f):
        """Each place's word for this moment. f: links x 3 (numbers()). The network (trained on rooms mixed together,
        it knows several at once) half, the nearest taught moments the other half - one moving moment goes where the
        most alike were. Held-out points were named right 56-76 % so, 27-67 % by the network alone (2026-11-30)."""
        z = self.norm(np.asarray(f, float))[None]
        x = asked(z)
        y = np.mean([net_ask(n, x)[0] for n in self.nets], 0)
        if self.memo is None or not len(self.memo[1]) or np.nan_to_num(z, nan=-9).max() <= WEAK:
            return y
        Z, k = self.memo
        near = k[np.argpartition(((Z - x) ** 2).sum(1), min(VOTERS, len(k) - 1))[:VOTERS]]
        prior = np.bincount(k, minlength=len(self.places)) / len(k)
        v = np.bincount(near, minlength=len(self.places)) / len(near) / np.maximum(prior, 1e-3)
        return .5 * y + .5 * v / max(v.sum(), 1e-9)

    def on_plan(self, home):
        """The free floor of the places walked by a route: home.json (metres; the routes are in parts of the plan)."""
        self.size = np.array(home["size"], float)
        for p, (_, xy) in self.routes.items():
            mid = np.median(xy, 0)[None] * self.size
            r = next((r for r in home["rooms"] if r["name"] == p), None) or \
                next((r for r in home["rooms"] if inside(np.array(r["poly"], float), mid)[0]), None)
            if r:
                self.floors[p] = Floor(r["poly"], [b["poly"] for b in home.get("builtins", []) if b.get("room") == r["name"]])

    def point(self, p, f, dt, fresh, moving):
        """The point in the place p now: where the moments most like this one were, walked to over the free floor."""
        if p not in self.routes:
            return
        Z, xy = self.routes[p]
        if p not in self.marks:
            pts, which = np.unique(xy, axis=0, return_inverse=True)
            self.marks[p] = pts, which.reshape(-1)
        pts, which = self.marks[p]
        if moving or fresh:
            d = (Z - squash(self.norm(np.asarray(f, float))[None])) ** 2
            both = np.isfinite(d)                      # the links heard both then and now
            d = np.where(both, d, 0).sum(1) * d.shape[1] / np.maximum(both.sum(1), 6)
            i = np.argpartition(d, min(NEIGHBOURS, len(d) - 1))[:NEIGHBOURS]
            w = np.bincount(which[i], 1 / (d[i] + 1), len(pts))
            w = w / w.sum()
            self.vote[p] = w if fresh or p not in self.vote else self.vote[p] + min(1.0, dt / SLIDE) * (w - self.vote[p])
        w = self.vote.get(p)
        if w is None:
            return
        fl = self.floors.get(p)
        if not fl:
            self.xy[p] = w @ pts
            return
        to = fl.middle(pts * self.size, w)
        at, left = (to, 0.0) if fresh or p not in self.walker else self.walker[p]
        far = fl.field(to)[at]
        self.walker[p] = fl.walk(at, to, min(left, .2) + dt * (RUN if far > FAR else WALK))
        self.xy[p] = fl.xy[self.walker[p][0]] / self.size

    def step(self, f, now):
        dt = .1 if self.at is None else min(2.0, max(.02, now - self.at))
        self.at = now
        got = self.shares(f)
        self.act += np.minimum(1.0, dt / np.where(got > self.act, RISE, FALL)) * (got - self.act)
        out, was = {}, [v > 0 for v in self.level]
        for k, p in enumerate(self.places):
            self.on[k] = self.act[k] > (OFF if self.on[k] else ON)
            if self.on[k]:
                self.last[k], self.fade[k] = now, FADE
                if not was[k]:                     # it was empty: somebody came, perhaps from a place just gone quiet
                    q = [i for i in range(len(self.places)) if i != k and not self.on[i] and self.last[i] and now - self.last[i] < LEFT]
                    if q:
                        self.fade[max(q, key=lambda i: self.last[i])] = STAY
        for k, p in enumerate(self.places):
            if self.on[k] or was[k]:
                self.point(p, f, dt, not was[k], self.on[k])
            ago = None if self.last[k] is None else now - self.last[k]
            self.level[k] = 0.0 if ago is None else max(0.0, 1 - ago / self.fade[k])
            out[p] = {"act": round(float(self.act[k]), 2), "moving": bool(self.on[k]), "here": bool(self.level[k] > 0),
                      "level": round(float(self.level[k]), 3),
                      "xy": [round(float(v), 4) for v in self.xy[p]] if p in self.xy else None, "ago": None if ago is None else round(ago, 1)}
        return out

    def dump(self):
        return {"links": self.links, "base": self.base.tolist(), "spread": self.spread.tolist(), "places": self.places,
                "nets": [[q.tolist() for q in n] for n in self.nets],
                "routes": {p: [z.tolist(), xy.tolist()] for p, (z, xy) in self.routes.items()},
                "memo": None if self.memo is None else [self.memo[0].tolist(), self.memo[1].tolist()]}

    @classmethod
    def restore(cls, d):
        return cls(d["links"], np.array(d["base"]), np.array(d["spread"]), d["places"], [[np.array(q) for q in n] for n in d["nets"]],
                   {p: (np.array(z), np.array(xy)) for p, (z, xy) in d.get("routes", {}).items()},
                   (np.array(d["memo"][0]), np.array(d["memo"][1], int)) if d.get("memo") else None)

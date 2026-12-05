"""In which rooms of the home somebody moves: how far every link is off its own quiet and where the link lies. Nothing
about rooms is taught (the user, 2026-12-01: the taught network of 2026-11-29..30 was of no use live - it and the most
alike taught moments looked at the whole home at once, so whoever walked elsewhere, then or now, moved the answer).

    move(t, shapes, lo, hi)   the link's motion in a window: log(slow change / frame to frame noise); ~0 = quiet
    Bend                      its bend against its quiet floor, frame by frame: one wave of a hand
    Quiet                     the zero of every link: the night's (3-5 o'clock: a cat and birds are the home's usual
                              background, nobody has to leave it), till the first night - the calmest of the last hour
    Rooms(home, plan)         .step(numbers, now) -> {room: {"moving", "level" 1 .. 0, "ago", "xy"}}, several at once
    Rooms.points(recordings)  the points taught from the tablet: only WHERE in a room that already moves

The rule. A link sees a person by the line between its ends, at its ends most of all: SEES of every room is the mean
over the room's floor of exp(-(how much longer the way over that spot is than the line) / LAMBDA). For every set of rooms
(up to PEOPLE) that may move: each link off its quiet speaks for it, a link of it that keeps silent against it; a
room's word is the sum of the sets it is in. So a long link through three rooms lights the one whose own links move
too, and a man in the hall does not hide the one in the study.

Where IN the room: crossings of the lines were tried on the old points - 1.72 m off against 1.83 of the room's middle
(2026-12-01), reflections are stronger than the straight line. So: the most alike moments of the points taught in
that room, by the room's own links only; a room without points - its marker on the plan."""
import itertools
import json
import os
import time

import numpy as np

from floor import Floor, inside

W, FAST, FLASH = 3.0, 1.5, .4  # s: the windows of the three numbers
ON, OFF = .6, .35             # the room's word: moving above, quiet below
RISE, FALL = .25, 2.0         # s: a figure comes at once (the user, 2026-11-29); one lone sample is no motion
FADE, BLIP, GROW = 45.0, 4.0, 5.0   # s: the figure fades away after the last motion, to nothing; a lone burst's in BLIP,
#                               every second of motion adds GROW (a second's burst stood in a room for 45 s, 2026-12-01)
LEFT, STAY = 8.0, 15.0        # s: an empty place that comes alive within LEFT of a place's last motion = he went
#                               over there: the place he left fades in STAY
WALK, RUN, FAR = 1.5, 4.0, 3.0  # m/s of a figure; farther behind than FAR metres - RUN
NEIGHBOURS, SLIDE = 15, 1.2   # moments asked; s: how fast the point follows
WEAK = 3.0                    # a taught moment with the room's own links less off than this says nothing
LAMBDA, GAIN = .3, 2.0        # of SEES (fitted on 36 points of 2026-11-30, with the next four)
OFFZERO, CAP, AGAINST = 3.0, 3.0, .5   # a link counts from so many spreads off its zero; its word for and against: one link
#                               alone does not make a room move, however far off (the study's man lit the kids' room, 2026-12-01)
LEAK, PRIOR, PEOPLE = .01, .15, 4      # a link moves for no reason; a room moves at all; rooms at once
OWN = .1                      # a link sees a room so much: it is one of the room's own
BLIND = .35                   # a room no link sees better is said to be blind
NIGHT = (3, 5)                # o'clock


def move(t, a, lo, hi):
    i, j = np.searchsorted(t, lo), np.searchsorted(t, hi)
    if j - i < 8:
        return np.nan
    x = a[i:j]
    n = max(2, (j - i) // 6)
    edges = np.linspace(0, len(x), n + 1).astype(int)
    # the groups' means in one call, not a mean per group in Python: this was a third of the service's CPU
    # (py-spy, 2026-12-05: room_watch asks every link's two windows ten times a second)
    g = np.add.reduceat(x, edges[:-1], axis=0, dtype=np.float64) / np.diff(edges)[:, None]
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


def squash(Z):
    return (np.sign(Z) * np.log1p(np.abs(Z))).reshape(len(Z), -1)


class Quiet:
    """Every link's zero and spread of the three numbers, and how far off it goes by itself (top)."""

    def __init__(self, path):
        self.path, self.night, self.day, self.n_acc, self.d_acc = path, {}, {}, {}, {}
        self.at = self.made = 0.0
        self.saved = time.time()
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            self.night, self.day = d["night"], d["day"]
        except (OSError, ValueError, KeyError):
            pass

    def add(self, numbers, now):
        """{link: three numbers}, at most once a second."""
        if now - self.at < 1:
            return
        self.at = now
        hour = time.localtime(now).tm_hour
        for k, v in numbers.items():
            if np.isfinite(v).all():
                self.d_acc.setdefault(k, []).append(v)
                del self.d_acc[k][:-3600]
                if NIGHT[0] <= hour < NIGHT[1]:
                    self.n_acc.setdefault(k, []).append(v)
        if self.n_acc and hour >= NIGHT[1]:
            for k, v in self.n_acc.items():
                if len(v) >= 1800:
                    v = np.array(v)
                    base = np.median(v, 0)
                    spread = np.maximum(1.48 * np.median(np.abs(v - base), 0), .15)
                    top = np.percentile(((v - base) / spread).max(1), 99)
                    self.night[k] = {"base": base.tolist(), "spread": spread.tolist(), "top": float(min(top, 8.0)), "t": now, "n": len(v)}
            self.n_acc = {}
            self.save(now)
        if now - self.made > 30:
            self.made = now
            for k, v in self.d_acc.items():
                if len(v) >= 60:
                    # by its calm side (the upper one is people): the middle and the spread a normal noise would have. The
                    # calmest 40 % as they are put the middle too low - every link was 2-4 off at rest (2026-12-01)
                    lo, mid = np.percentile(np.array(v), [10, 40], axis=0)
                    sd = np.maximum((mid - lo) / 1.03, .15)
                    self.day[k] = {"base": (mid + .25 * sd).tolist(), "spread": sd.tolist(), "top": 0.0, "t": now}
            if now - self.saved > 60:
                self.save(now)

    def forget(self, ends):
        """These nodes or routers were carried elsewhere."""
        for d in (self.night, self.day, self.n_acc, self.d_acc):
            for k in [k for k in d if set(k.split(">")) & ends]:
                del d[k]

    def save(self, now):
        self.saved = now
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"night": self.night, "day": self.day}, f)
        os.replace(self.path + ".tmp", self.path)

    def zero(self, k, moved=()):
        """The zero of a link now, None - not known; moved: {end: when}: an older one is not it."""
        since = max([moved.get(e, 0) for e in k.split(">")] if moved else [0])
        for d in (self.night.get(k), self.day.get(k)):
            if d and d["t"] > since:
                return d
        return None


class Rooms:
    def __init__(self, home, plan, quiet, moved=None):
        self.quiet, self.moved, self.size = quiet, moved or {}, np.array(home["size"], float)
        self.places = [r["name"] for r in home["rooms"]]
        self.ends = {i["id"][1:]: np.array([i["x"], i["y"]]) * self.size for i in plan["items"] if i["kind"] in ("node", "router")}
        self.floors, self.cells, self.mid = {}, {}, {}
        for r in home["rooms"]:
            self.floors[r["name"]] = f = Floor(r["poly"], [b["poly"] for b in home.get("builtins", []) if b.get("room") == r["name"]])
            self.cells[r["name"]] = f.xy[::5]
            spot = next((s for s in plan["spots"] if s["name"] == r["name"]), None)
            self.mid[r["name"]] = np.array([spot["x"], spot["y"]]) if spot else np.array(r["c"]) / self.size
        n = len(self.places)
        self.sets = np.array([s for s in itertools.product([0, 1], repeat=n) if sum(s) <= PEOPLE], float)
        self.prior = self.sets.sum(1) * np.log(PRIOR)
        self.seen, self.routes, self.marks, self.walker, self.vote, self.xy = {}, {}, {}, {}, {}, {}
        self.act, self.on, self.last, self.at = np.zeros(n), np.zeros(n, bool), [None] * n, None
        self.fade, self.level, self.off, self.worth = [BLIP] * n, np.zeros(n), {}, np.zeros(n)

    def like(self, old):
        """The life of the figures goes on when the plan is saved anew."""
        if old is not None and old.places == self.places:
            self.act, self.on, self.last, self.at, self.fade, self.level, self.worth = old.act, old.on, old.last, old.at, old.fade, old.level, old.worth
            self.routes = old.routes
        return self

    def sees(self, k):
        """How much a link sees of every room, 0 .. .95; None - an end is not on the plan."""
        if k not in self.seen:
            a, b = (self.ends.get(e) for e in k.split(">"))
            if a is None or b is None:
                self.seen[k] = None
            else:
                d = np.linalg.norm(a - b)
                self.seen[k] = np.array([min(.95, GAIN * np.mean(np.exp(-2 * (np.linalg.norm(c - a, axis=1) + np.linalg.norm(c - b, axis=1) - d) / LAMBDA)) ** .5)
                                         for c in (self.cells[p] for p in self.places)])
        return self.seen[k]

    def offs(self, numbers):
        """{link: how many spreads off its zero, the most of its three numbers}, over what it does by itself at night."""
        out = {}
        for k, v in numbers.items():
            z, v = self.quiet.zero(k, self.moved), np.asarray(v, float)
            if z is not None and np.isfinite(v).any():
                e = np.nanmax((v - z["base"]) / z["spread"])
                out[k] = float(e - max(0.0, z["top"] - OFFZERO))
        return out

    def words(self, off):
        """Every room's word, 0 .. 1, of the links' offs."""
        ks = [k for k in off if self.sees(k) is not None]
        if not ks:
            return np.zeros(len(self.places))
        ll = np.clip([off[k] - OFFZERO for k in ks], -AGAINST, CAP)
        q = 1 - (1 - LEAK) * np.exp(self.sets @ np.log(1 - np.array([self.sees(k) for k in ks])).T)
        lik = np.log(1 - q + q * np.exp(ll)).sum(1) + self.prior
        see = np.max([self.sees(k) for k in ks], 0) >= BLIND          # what no link sees cannot be said to move
        p = np.exp(lik - lik.max()) * (self.sets[:, ~see].sum(1) == 0)
        return (p @ self.sets) / p.sum()

    def blind(self, live):
        """The rooms no living link sees well."""
        s = [self.sees(k) for k in live if self.sees(k) is not None]
        return [p for i, p in enumerate(self.places) if not s or max(v[i] for v in s) < BLIND]

    def points(self, recs):
        """recs: [(room, {link: (t, shapes, quiet?)}, (time, x, y))] - the taught points -> {room: moments}."""
        self.routes, self.marks, self.vote = {}, {}, {}
        for p, L, (t0, x, y) in recs:
            if p not in self.places or not L:
                continue
            i = self.places.index(p)
            links = [k for k in sorted(L) if self.sees(k) is not None and self.sees(k)[i] >= OWN]
            if links:
                _, X = features({k: L[k] for k in links}, links, since=t0)
                for f in X:
                    f = {k: v for k, v in zip(links, f) if np.isfinite(v).any()}
                    o = self.offs(f)
                    if o and max(o.values()) > WEAK:
                        self.routes.setdefault(p, []).append((f, (x, y)))
        return {p: len(v) for p, v in self.routes.items()}

    def table(self, p):
        """The taught moments of a room as arrays, against the zeros of now."""
        if p not in self.marks or time.time() - self.marks[p][-1] > 600:
            links = sorted(set().union(*[f.keys() for f, _ in self.routes[p]]))
            zero = {k: self.quiet.zero(k, self.moved) for k in links}
            links = [k for k in links if zero[k]]
            b, s = np.array([zero[k]["base"] for k in links]), np.array([zero[k]["spread"] for k in links])
            Z = np.array([[f.get(k, [np.nan] * 3) for k in links] for f, _ in self.routes[p]])
            pts, which = np.unique(np.array([xy for _, xy in self.routes[p]]), axis=0, return_inverse=True)
            self.marks[p] = links, b, s, squash((Z - b) / s) if links else None, pts, which.reshape(-1), time.time()
        return self.marks[p]

    def point(self, p, numbers, dt, fresh, moving):
        """The point in the room now: where the taught moments most like this one were, walked to over the free floor."""
        if p not in self.routes:
            self.xy[p] = self.mid[p]
            return
        links, b, s, Z, pts, which, _ = self.table(p)
        if (moving or fresh) and links:
            z = squash(((np.array([numbers.get(k, [np.nan] * 3) for k in links], float) - b) / s)[None])
            d = (Z - z) ** 2
            both = np.isfinite(d)                      # the links heard both then and now
            d = np.where(both.sum(1) >= 3, np.where(both, d, 0).sum(1) / np.maximum(both.sum(1), 1), np.inf)
            if np.isfinite(d).any():
                i = np.argsort(d)[:NEIGHBOURS]
                i = i[np.isfinite(d[i])]
                w = np.bincount(which[i], 1 / (d[i] + .05), len(pts))
                w = w / w.sum()
                old = self.vote.get(p)
                self.vote[p] = w if fresh or old is None or len(old) != len(w) else old + min(1.0, dt / SLIDE) * (w - old)
        w = self.vote.get(p)
        if w is None or len(w) != len(pts):
            self.xy[p] = self.mid[p]
            return
        fl = self.floors[p]
        to = fl.middle(pts * self.size, w)
        at, left = (to, 0.0) if fresh or p not in self.walker else self.walker[p]
        far = fl.field(to)[at]
        self.walker[p] = fl.walk(at, to, min(left, .2) + dt * (RUN if far > FAR else WALK))
        self.xy[p] = fl.xy[self.walker[p][0]] / self.size

    def step(self, numbers, now):
        dt = .1 if self.at is None else min(2.0, max(.02, now - self.at))
        self.at = now
        self.off = self.offs(numbers)
        got = self.words(self.off)
        self.act += np.minimum(1.0, dt / np.where(got > self.act, RISE, FALL)) * (got - self.act)
        out, was = {}, [v > 0 for v in self.level]
        for k, p in enumerate(self.places):
            self.on[k] = self.act[k] > (OFF if self.on[k] else ON)
            if self.on[k]:
                self.worth[k] = min(FADE, (self.worth[k] if was[k] else BLIP) + GROW * dt)
                self.last[k], self.fade[k] = now, self.worth[k]
                if not was[k]:                     # it was empty: somebody came, perhaps from a place just gone quiet
                    q = [i for i in range(len(self.places)) if i != k and not self.on[i] and self.last[i] and now - self.last[i] < LEFT]
                    if q:
                        i = max(q, key=lambda i: self.last[i])
                        self.fade[i] = min(self.fade[i], STAY)
        for k, p in enumerate(self.places):
            if self.on[k] or was[k]:
                self.point(p, numbers, dt, not was[k], self.on[k])
            ago = None if self.last[k] is None else now - self.last[k]
            self.level[k] = 0.0 if ago is None else max(0.0, 1 - ago / self.fade[k])
            out[p] = {"act": round(float(self.act[k]), 2), "moving": bool(self.on[k]), "here": bool(self.level[k] > 0),
                      "level": round(float(self.level[k]), 3),
                      "xy": [round(float(v), 4) for v in self.xy[p]] if p in self.xy else None, "ago": None if ago is None else round(ago, 1)}
        return out

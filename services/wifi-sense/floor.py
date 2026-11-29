"""The free floor of a room: where a person can stand and how he walks there (the figure went through a cupboard,
2026-11-29). Metres, from the home's clean model (home.json): a room's outline less its built-in cupboards.

    Floor(outline, [cupboard outline, ...])
    .cell(x, y)            the nearest free cell
    .field(cell)           the walked distance from it to every cell (inf - no way)
    .middle(points, w)     the point between weighted points, as one walks: never inside a cupboard
    .walk(at, to, length)  the point after so many metres on the way"""
import functools
import heapq

import numpy as np

STEP, GAP = .1, .25


def inside(poly, p):
    c = np.zeros(len(p), bool)
    for (x1, y1), (x2, y2) in zip(poly, np.roll(poly, -1, 0)):
        if y1 != y2:
            c ^= ((y1 > p[:, 1]) != (y2 > p[:, 1])) & (p[:, 0] < (x2 - x1) * (p[:, 1] - y1) / (y2 - y1) + x1)
    return c


def away(poly, p):
    """The distance of points to an outline."""
    d = np.full(len(p), np.inf)
    for a, b in zip(poly, np.roll(poly, -1, 0)):
        v = b - a
        s = np.clip(((p - a) @ v) / max(v @ v, 1e-9), 0, 1)
        d = np.minimum(d, np.linalg.norm(p - (a + s[:, None] * v), axis=1))
    return d


class Floor:
    def __init__(self, outline, blocks=()):
        poly = np.array(outline, float)
        self.lo = poly.min(0)
        n = np.ceil((poly.max(0) - self.lo) / STEP).astype(int) + 1
        gx, gy = np.meshgrid(np.arange(n[0]), np.arange(n[1]), indexing="ij")
        p = self.lo + STEP * np.stack([gx.ravel(), gy.ravel()], 1)
        ok = inside(poly, p) & (away(poly, p) >= GAP)
        for b in blocks:
            b = np.array(b, float)
            ok &= ~inside(b, p) & (away(b, p) >= GAP)
        self.xy = p[ok]
        index = -np.ones(n[0] * n[1], int)
        index[ok] = np.arange(ok.sum())
        index = index.reshape(n)
        near = [(a, b) for a in (-1, 0, 1) for b in (-1, 0, 1) if a or b]
        self.next = []
        for i, j in np.argwhere(index >= 0):
            self.next.append([(int(index[i + a, j + b]), STEP * (a * a + b * b) ** .5) for a, b in near
                              if 0 <= i + a < n[0] and 0 <= j + b < n[1] and index[i + a, j + b] >= 0])
        self.field = functools.lru_cache(maxsize=400)(self._field)

    def cell(self, x, y):
        return int(np.argmin(((self.xy - (x, y)) ** 2).sum(1)))

    def _field(self, cell):
        d = np.full(len(self.xy), np.inf)
        d[cell] = 0
        q = [(0.0, cell)]
        while q:
            v, i = heapq.heappop(q)
            if v > d[i]:
                continue
            for j, s in self.next[i]:
                if v + s < d[j] - 1e-9:
                    d[j] = v + s
                    heapq.heappush(q, (v + s, j))
        return d

    def middle(self, points, w):
        s = np.zeros(len(self.xy))
        for p, v in zip(points, w):
            if v > .02:
                s += v * np.minimum(self.field(self.cell(*p)), 99) ** 2
        return int(np.argmin(s))

    def walk(self, at, to, length):
        """at, to: cells -> (the cell reached, what is left of the length)"""
        d = self.field(to)
        while at != to:
            j, s = min(self.next[at], key=lambda q: d[q[0]] + q[1], default=(at, 9.0))
            if not np.isfinite(d[at]):
                return to, 0.0                     # no way there: be there
            if s > length:
                break
            at, length = j, length - s
        return at, length

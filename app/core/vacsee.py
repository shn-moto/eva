"""What the robot vacuum's lidar saw, put together: the more often a thing is seen, the sharper it stands (user,
2026-12-30: «я ожидал, что сканирование одних и тех же препятствий будет уточнять картину: ножки стула, диван»).

A grid of 2.5 cm cells in the frame of its map. A ray that ends in a cell counts for it, a ray that goes through - against
it: noise and passers-by fade, a chair's leg stays. Each scan is first fitted onto what is there already: its SLAM pose is
a centimetre and a quarter of a degree off (365 scans with turns, 2026-12-30). The counts are capped, so a moved thing goes
within a dozen seconds of looking at its place. Kept in memory between drives; a drive that contradicts it (lost on its
map, the furniture changed) starts it anew.
"""
import math
import threading

import numpy as np

Q = 0.025               # m, a cell
HALF = 10.0             # m, the grid reaches this far from the map's zero (its dock)
N = int(2 * HALF / Q)
FAR = 5.9               # m, the longest ray taken
CAP = 60                # looks a cell remembers
LOCK = threading.Lock()


class Seen:
    def __init__(self):
        self.reset()

    def reset(self):
        self.hit = np.zeros((N, N), np.float32)
        self.miss = np.zeros((N, N), np.float32)
        self.n = 0                              # scans put in; also the version the page asks by
        self.drift = np.zeros(3)                # its pose against this grid, carried from scan to scan
        self.start()

    def start(self):
        """A new drive: its first scans are checked against the grid."""
        self.fresh, self.against = 12, []
        self.drift[:] = 0

    def add(self, pose, pts):
        """A scan (m, the robot's frame) at its SLAM pose (x, y, yaw) -> the pose it fits best."""
        loc = np.asarray(pts, float).reshape(-1, 2)
        loc = loc[np.hypot(loc[:, 0] + 0.1, loc[:, 1]) < FAR]
        p = np.array(pose[:3], float)
        if len(loc) < 30 or max(abs(p[0]), abs(p[1])) > HALF - FAR - 0.5:
            return tuple(p)
        with LOCK:
            i0, j0 = (np.floor((p[:2] - FAR - 0.3 + HALF) / Q)).astype(int)
            w = int(2 * (FAR + 0.3) / Q)
            H, M = self.hit[i0:i0 + w, j0:j0 + w], self.miss[i0:i0 + w, j0:j0 + w]
            org = np.array([i0, j0]) * Q - HALF
            q = p + self.drift
            if self.n > 8:
                d, bad = self._fit(H, M, org, q, loc)
                if self.fresh:
                    self.fresh -= 1
                    self.against.append(bad)
                    if not self.fresh and np.median(self.against) > 0.5:
                        self.hit[:] = self.miss[:] = 0
                        self.n = 0
                        d = np.zeros(3)
                q = q + d
                self.drift = np.clip(self.drift + 0.3 * d, -0.15, 0.15)
            self._put(H, M, org, q, loc)
            self.n += 1
            return tuple(q)

    @staticmethod
    def _world(q, loc):
        c, s = math.cos(q[2]), math.sin(q[2])
        return np.c_[q[0] + loc[:, 0] * c - loc[:, 1] * s, q[1] + loc[:, 0] * s + loc[:, 1] * c]

    def _fit(self, H, M, org, q, loc):
        """-> (the shift that lays the scan on the grid best, the share of its points in cells known to be empty)."""
        f = np.where(H >= 2, H / (H + M + 1), 0)
        g = f.copy()
        g[1:] = np.maximum(g[1:], 0.6 * f[:-1])
        g[:-1] = np.maximum(g[:-1], 0.6 * f[1:])
        g[:, 1:] = np.maximum(g[:, 1:], 0.6 * f[:, :-1])
        g[:, :-1] = np.maximum(g[:, :-1], 0.6 * f[:, 1:])
        top = np.array(H.shape) - 1

        def cells(d):
            k = np.floor((self._world(q + d, loc) - org) / Q).astype(int)
            return np.clip(k, 0, top).T

        def score(d):
            i, j = cells(d)
            return g[i, j].sum() - 40 * (abs(d[0]) + abs(d[1])) - 60 * abs(d[2])
        d = np.zeros(3)
        best = score(d)
        for st in (0.03, 0.015, 0.007):
            for _ in range(12):
                was = best
                for i, z in ((0, st), (0, -st), (1, st), (1, -st), (2, st * 0.6), (2, -st * 0.6)):
                    e = d.copy()
                    e[i] += z
                    if abs(e[0]) < 0.12 and abs(e[1]) < 0.12 and abs(e[2]) < 0.09 and (sc := score(e)) > best + 1e-6:
                        best, d = sc, e
                if best <= was:
                    break
        i, j = cells(d)
        known = (H + M)[i, j] >= 5
        bad = float((g[i, j][known] < 0.1).mean()) if known.sum() > 40 else 0.0
        return d, bad

    def _put(self, H, M, org, q, loc):
        w = self._world(q, loc)
        eye = np.array([q[0] - 0.1 * math.cos(q[2]), q[1] - 0.1 * math.sin(q[2])])
        v = w - eye
        far = np.hypot(v[:, 0], v[:, 1])
        s = np.arange(0, FAR, Q)
        way = eye + (v / far[:, None])[:, None, :] * s[None, :, None]
        free, hit = np.zeros(H.shape, bool), np.zeros(H.shape, bool)
        k = np.floor((way[s[None, :] < far[:, None] - 1.5 * Q] - org) / Q).astype(int)
        free[k[:, 0], k[:, 1]] = True
        k = np.floor((w - org) / Q).astype(int)
        k = k[((k >= 0) & (k < H.shape[0])).all(1)]
        hit[k[:, 0], k[:, 1]] = True
        H += hit
        M += free & ~hit
        old = H + M > CAP
        H[old] *= 0.5
        M[old] *= 0.5

    def cells(self):
        """-> (n x 2 cell centres in m, the robot's map frame; how sure, 0-1): what stands there."""
        with LOCK:
            i, j = np.nonzero(self.hit >= 3)
            h, m = self.hit[i, j], self.miss[i, j]
        sure = h / (h + m)
        ok = sure >= 0.3
        return np.c_[(i[ok] + 0.5) * Q - HALF, (j[ok] + 0.5) * Q - HALF], sure[ok]


SEEN = Seen()

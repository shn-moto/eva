"""The vacuum's map against the home's plan: geometry only, numpy only (no paid API, no scipy in the image).

Two frames:
    the plan   metres, the home's clean model (wifi-sense /home: rooms, walls), y down as drawn
    the robot  Valetudo's centimetres; on a robot without persistent maps (the first Roborock) every run
               draws a new map from its dock, so the frame moves with the dock

    align = {"m": [a, b, c, d], "t": [tx, ty]}      robot = M @ plan + t   (cm from m: |M| ~ 100)

register() finds the align itself: the robot's wall pixels laid on the plan's walls, every turn of 2° (and
mirrored) with the shift from a cross-correlation, then refined on a fine grid. So the dock may be moved:
after the next run the new map lands on the plan again (user, 2026-12-06: «крутнулся и понял, где он»).

rects(poly) turns an outline (a room, a circle round a table) into up to 5 axis-aligned rectangles of the
robot's frame - what Valetudo's zone cleaning takes."""
import math

import numpy as np

CELL = 0.05                    # m, the plan's raster for matching
NEAR = 0.12                    # m, a wall pixel this close to a plan wall counts as on it


# ---- Valetudo's map ----

def runs(layer):
    """A layer's pixels as runs [[x, y, n], ...] (Valetudo pixel units)."""
    if layer.get("compressedPixels"):
        c = layer["compressedPixels"]
        return [c[i:i + 3] for i in range(0, len(c) - 2, 3)]
    p = layer.get("pixels") or []
    return [[p[i], p[i + 1], 1] for i in range(0, len(p) - 1, 2)]


def decode(m):
    """Valetudo's /state/map -> {"px": cm per pixel, "walls": runs, "floor": runs, "path": [[x, y]...] cm,
    "robot": [x, y, angle] or None, "dock": [x, y] or None, "default": the placeholder map, "nonce"}."""
    px = m.get("pixelSize", 5)
    out = {"px": px, "walls": [], "floor": [], "path": [], "robot": None, "dock": None,
           "default": bool((m.get("metaData") or {}).get("defaultMap")), "nonce": (m.get("metaData") or {}).get("nonce")}
    for layer in m.get("layers") or []:
        if layer.get("type") == "wall":
            out["walls"] += runs(layer)
        elif layer.get("type") in ("floor", "segment"):
            out["floor"] += runs(layer)
    for e in m.get("entities") or []:
        pts = e.get("points") or []
        if e.get("type") == "path":
            out["path"] += [pts[i:i + 2] for i in range(0, len(pts) - 1, 2)]
        elif e.get("type") == "robot_position" and len(pts) >= 2:
            out["robot"] = [pts[0], pts[1], (e.get("metaData") or {}).get("angle", 0)]
        elif e.get("type") == "charger_location" and len(pts) >= 2:
            out["dock"] = pts[:2]
    return out


def wall_points(d, most=2500):
    """The walls' pixel centres in cm, at most `most` of them (evenly thinned)."""
    px = d["px"]
    pts = [((x + k) * px + px / 2, y * px + px / 2) for x, y, n in d["walls"] for k in range(n)]
    a = np.array(pts, float).reshape(-1, 2)
    if len(a) > most:
        a = a[np.linspace(0, len(a) - 1, most).astype(int)]
    return a


# ---- transforms ----

def apply(align, p):
    """Plan metres -> robot cm (points N x 2)."""
    m = np.array(align["m"], float).reshape(2, 2)
    return np.asarray(p, float) @ m.T + np.array(align["t"], float)


def inverse(align, p):
    """Robot cm -> plan metres."""
    m = np.array(align["m"], float).reshape(2, 2)
    return (np.asarray(p, float) - np.array(align["t"], float)) @ np.linalg.inv(m).T


def from_pairs(plan_pts, robot_pts, mirror=False):
    """The similarity (turn, scale, shift; mirrored if asked) taking plan points to robot points, least squares."""
    h = np.asarray(plan_pts, float)
    v = np.asarray(robot_pts, float)
    hc = h[:, 0] + 1j * (-h[:, 1] if mirror else h[:, 1])
    vc = v[:, 0] + 1j * v[:, 1]
    hm, vm = hc.mean(), vc.mean()
    a = ((vc - vm) * np.conj(hc - hm)).sum() / max((np.abs(hc - hm) ** 2).sum(), 1e-12)
    b = vm - a * hm
    m = [a.real, -a.imag, a.imag, a.real]
    if mirror:
        m = [a.real, a.imag, a.imag, -a.real]
    return {"m": [float(x) for x in m], "t": [float(b.real), float(b.imag)]}


# ---- the plan's walls as a raster ----

def _fill(mask, poly, x0, y0):
    """Even-odd fill of a polygon (metres) into a boolean raster with origin (x0, y0)."""
    h, w = mask.shape
    ys = y0 + (np.arange(h) + .5) * CELL
    xs = x0 + (np.arange(w) + .5) * CELL
    gx, gy = np.meshgrid(xs, ys)
    c = np.zeros(mask.shape, bool)
    poly = np.asarray(poly, float)
    for (x1, y1), (x2, y2) in zip(poly, np.roll(poly, -1, 0)):
        if y1 != y2:
            c ^= ((y1 > gy) != (y2 > gy)) & (gx < (x2 - x1) * (gy - y1) / (y2 - y1) + x1)
    return c


def plan_walls(home, pad=1.0):
    """-> (wall mask, x0, y0): the plan's walls rasterised at CELL, with a margin round the home."""
    w, h = home["size"]
    x0, y0 = -pad, -pad
    mask = np.zeros((int((h + 2 * pad) / CELL), int((w + 2 * pad) / CELL)), bool)
    for q in home.get("walls") or []:
        m = _fill(mask, q["o"], x0, y0)
        for hole in q.get("h") or []:
            m &= ~_fill(mask, hole, x0, y0)
        mask |= m
    return mask, x0, y0


def near_field(mask, steps):
    """How close each cell is to a wall: 1 on it, falling to 0 `steps` cells away (a cheap chamfer)."""
    f = mask.astype(np.float32)
    cur = mask.copy()
    for k in range(1, steps + 1):
        g = cur.copy()
        g[1:] |= cur[:-1]; g[:-1] |= cur[1:]; g[:, 1:] |= cur[:, :-1]; g[:, :-1] |= cur[:, 1:]
        f[g & ~cur] = 1 - k / (steps + 1)
        cur = g
    return f


# ---- registration ----

def _score(field, x0, y0, pts):
    ix = ((pts[:, 0] - x0) / CELL).astype(int)
    iy = ((pts[:, 1] - y0) / CELL).astype(int)
    ok = (ix >= 0) & (iy >= 0) & (ix < field.shape[1]) & (iy < field.shape[0])
    s = np.zeros(len(pts), np.float32)
    s[ok] = field[iy[ok], ix[ok]]
    return float(s.mean())


def register(home, d, step_deg=2.0):
    """The robot's map onto the plan -> {"align", "score", "on_walls"} or None (too few walls).
    score: mean closeness of the robot's wall pixels to the plan's walls; on_walls: the share within NEAR."""
    v = wall_points(d) / 100.0                       # robot metres
    if len(v) < 150:
        return None
    mask, x0, y0 = plan_walls(home)
    field = near_field(mask, int(0.25 / CELL))
    H, W = mask.shape
    F = np.fft.rfft2(field, s=(2 * H, 2 * W))
    best = (-1, None)
    vc = v - v.mean(0)
    for mirror in (False, True):
        q0 = vc * ([1, -1] if mirror else [1, 1])
        for deg in np.arange(0, 360, step_deg):
            r = math.radians(deg)
            rot = np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])
            q = q0 @ rot.T
            # the points as a raster of their own, correlated with the plan's field: the best shift
            lo = q.min(0)
            ij = ((q - lo) / CELL).astype(int)
            hh, ww = ij[:, 1].max() + 1, ij[:, 0].max() + 1
            if hh >= H or ww >= W:
                continue
            P = np.zeros((hh, ww), np.float32)
            np.add.at(P, (ij[:, 1], ij[:, 0]), 1)
            c = np.fft.irfft2(F * np.conj(np.fft.rfft2(P, s=(2 * H, 2 * W))), s=(2 * H, 2 * W))[:H, :W]
            k = int(np.argmax(c))
            sy, sx = divmod(k, W)
            val = c[sy, sx] / len(q)
            if val > best[0]:
                shift = np.array([x0 + sx * CELL, y0 + sy * CELL]) - lo
                best = (val, (mirror, deg, shift))
    mirror, deg, shift = best[1]
    # fine: turn ±2.5° by 0.25°, shift ±15 cm by 2.5 cm, on the smooth field
    q0 = vc * ([1, -1] if mirror else [1, 1])
    top = (-1, None)
    for dd in np.arange(-2.5, 2.51, .25):
        r = math.radians(deg + dd)
        rot = np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])
        q = q0 @ rot.T + shift
        for dx in np.arange(-.15, .151, .025):
            for dy in np.arange(-.15, .151, .025):
                s = _score(field, x0, y0, q + (dx, dy))
                if s > top[0]:
                    top = (s, (deg + dd, shift + (dx, dy)))
    deg, shift = top[1]
    r = math.radians(deg)
    rot = np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])
    # plan = rot @ (S @ (robot_m - mean)) + shift  ->  robot_cm = 100 * (S @ rot.T @ (plan - shift)) + 100 * mean
    S = np.diag([1, -1]) if mirror else np.eye(2)
    m = 100 * S @ rot.T
    t = 100 * v.mean(0) - m @ shift
    q = vc * ([1, -1] if mirror else [1, 1]) @ rot.T + shift
    on = float((_dist_ok(mask, x0, y0, q)).mean())
    return {"align": {"m": [float(x) for x in m.ravel()], "t": [float(x) for x in t]},
            "score": round(top[0], 3), "on_walls": round(on, 3), "mirror": bool(mirror), "deg": round(float(deg), 2)}


def _dist_ok(mask, x0, y0, q):
    near = near_field(mask, int(NEAR / CELL)) > 0
    ix = ((q[:, 0] - x0) / CELL).astype(int)
    iy = ((q[:, 1] - y0) / CELL).astype(int)
    ok = (ix >= 0) & (iy >= 0) & (ix < near.shape[1]) & (iy < near.shape[0])
    out = np.zeros(len(q), bool)
    out[ok] = near[iy[ok], ix[ok]]
    return out


# ---- zones ----

def _largest(grid):
    """The largest all-true rectangle of a boolean grid -> (area, i0, j0, i1, j1) inclusive, rows i."""
    h, w = grid.shape
    hist = np.zeros(w, int)
    best = (0, 0, 0, -1, -1)
    for i in range(h):
        hist = np.where(grid[i], hist + 1, 0)
        stack = []
        for j in range(w + 1):
            cur = hist[j] if j < w else 0
            start = j
            while stack and stack[-1][1] >= cur:
                s, hgt = stack.pop()
                area = hgt * (j - s)
                if area > best[0]:
                    best = (area, i - hgt + 1, s, i, j - 1)
                start = s
            stack.append((start, cur))
    return best


def rects(poly_plan, align, most=5, cover=0.92, min_m2=0.2, cell_cm=10):
    """An outline in plan metres -> up to `most` rectangles [x1, y1, x2, y2] in robot cm, axis-aligned in the
    robot's frame, inside the outline, greedily largest first until `cover` of it is taken."""
    p = apply(align, poly_plan)
    lo, hi = p.min(0), p.max(0)
    w, h = int((hi[0] - lo[0]) / cell_cm) + 1, int((hi[1] - lo[1]) / cell_cm) + 1
    xs = lo[0] + (np.arange(w) + .5) * cell_cm
    ys = lo[1] + (np.arange(h) + .5) * cell_cm
    gx, gy = np.meshgrid(xs, ys)
    inside = np.zeros((h, w), bool)
    for (x1, y1), (x2, y2) in zip(p, np.roll(p, -1, 0)):
        if y1 != y2:
            inside ^= ((y1 > gy) != (y2 > gy)) & (gx < (x2 - x1) * (gy - y1) / (y2 - y1) + x1)
    total, left, out = inside.sum(), inside.copy(), []
    min_cells = min_m2 * 1e4 / cell_cm ** 2
    while len(out) < most and left.sum() > (1 - cover) * total:
        area, i0, j0, i1, j1 = _largest(left)
        if area < min_cells:
            break
        left[i0:i1 + 1, j0:j1 + 1] = False
        out.append([round(float(lo[0] + j0 * cell_cm)), round(float(lo[1] + i0 * cell_cm)),
                    round(float(lo[0] + (j1 + 1) * cell_cm)), round(float(lo[1] + (i1 + 1) * cell_cm))])
    return out


def circle(x, y, r, n=16):
    """A round outline (plan metres) - the area round a place."""
    return [[x + r * math.cos(2 * math.pi * k / n), y + r * math.sin(2 * math.pi * k / n)] for k in range(n)]

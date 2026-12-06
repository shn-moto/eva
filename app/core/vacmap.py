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


def floor_points(d, most=3000):
    """The floor the robot has seen (driven or scanned), pixel centres in cm, at most `most`."""
    px = d["px"]
    a = np.array([((x + k) * px + px / 2, y * px + px / 2) for x, y, n in d["floor"] for k in range(n)], float).reshape(-1, 2)
    if len(a) > most:
        a = a[np.linspace(0, len(a) - 1, most).astype(int)]
    return a


def _rot(deg):
    r = math.radians(deg)
    return np.array([[math.cos(r), -math.sin(r)], [math.sin(r), math.cos(r)]])


def _share(grid, x0, y0, q, outside):
    """The share of points on true cells of a boolean grid; points off the grid count as `outside`."""
    ix = ((q[:, 0] - x0) / CELL).astype(int)
    iy = ((q[:, 1] - y0) / CELL).astype(int)
    ok = (ix >= 0) & (iy >= 0) & (ix < grid.shape[1]) & (iy < grid.shape[0])
    b = np.full(len(q), outside, bool)
    b[ok] = grid[iy[ok], ix[ok]]
    return float(b.mean()) if len(q) else 0.0


def register(home, d, step_deg=2.0):
    """The robot's map onto the plan -> {"align", "fit", "on_walls", "floor_bad", "margin", ...} or None.

    on_walls: the share of the robot's wall pixels within NEAR of a plan wall - furniture lowers it;
    floor_bad: the share of the floor it saw that lands on a plan wall or outside the home - a wrong pose
    raises it; fit = on_walls - 3 * floor_bad; margin: fit over the best other pose's (one putting the walls
    0.6 m away on average; 1 = two poses as good). 2026-12-06, the first half-run: the right pose 44 % on walls, a pose
    turned 100° 43 % - but 1 % against 14 % of the floor on walls, so the floor decides."""
    v = wall_points(d) / 100.0                       # robot metres
    if len(v) < 150:
        return None
    mean = v.mean(0)
    vc = v - mean
    fc = floor_points(d) / 100.0 - mean
    mask, x0, y0 = plan_walls(home)
    inside = np.zeros(mask.shape, bool)
    for q in home.get("outline") or []:
        inside |= _fill(mask, q["o"], x0, y0)
    if not inside.any():
        inside[:] = True
    solid = mask.copy()                              # the walls less a cell: floor right at a wall is fine
    solid[1:] &= mask[:-1]; solid[:-1] &= mask[1:]; solid[:, 1:] &= mask[:, :-1]; solid[:, :-1] &= mask[:, 1:]
    bad = solid | ~inside
    near = near_field(mask, int(NEAR / CELL)) > 0
    field = near_field(mask, int(0.25 / CELL))
    H, W = mask.shape
    F = np.fft.rfft2(field, s=(2 * H, 2 * W))
    k = int(0.6 / CELL)

    def place(mirror, deg, shift, pts):
        return (pts * ([1, -1] if mirror else [1, 1])) @ _rot(deg).T + shift

    def judge(mirror, deg, shift):
        on = _share(near, x0, y0, place(mirror, deg, shift, vc), False)
        fb = _share(bad, x0, y0, place(mirror, deg, shift, fc), True) if len(fc) else 0.0
        return on - 3 * fb, on, fb

    # coarse: every turn (and mirrored), the shift from a cross-correlation, three peaks per turn
    cands = []
    for mirror in (False, True):
        q0 = vc * ([1, -1] if mirror else [1, 1])
        for deg in np.arange(0, 360, step_deg):
            q = q0 @ _rot(deg).T
            lo = q.min(0)
            ij = ((q - lo) / CELL).astype(int)
            hh, ww = ij[:, 1].max() + 1, ij[:, 0].max() + 1
            if hh >= H or ww >= W:
                continue
            P = np.zeros((hh, ww), np.float32)
            np.add.at(P, (ij[:, 1], ij[:, 0]), 1)
            c = np.fft.irfft2(F * np.conj(np.fft.rfft2(P, s=(2 * H, 2 * W))), s=(2 * H, 2 * W))[:H, :W]
            for _ in range(3):
                sy, sx = divmod(int(np.argmax(c)), W)
                cands.append((c[sy, sx] / len(q), mirror, float(deg), np.array([x0 + sx * CELL, y0 + sy * CELL]) - lo))
                c[max(0, sy - k):sy + k + 1, max(0, sx - k):sx + k + 1] = -1
    if not cands:
        return None
    cands.sort(key=lambda c: -c[0])
    # each of the best few nudged a little, then judged by walls and floor
    judged = []
    for _, mirror, deg, shift in cands[:30]:
        top = (-9, None)
        for dd in (-2, -1, 0, 1, 2):
            q = place(mirror, deg + dd, shift, vc)
            for dx in np.arange(-.1, .101, .05):
                for dy in np.arange(-.1, .101, .05):
                    s = _score(field, x0, y0, q + (dx, dy))
                    if s > top[0]:
                        top = (s, (deg + dd, shift + (dx, dy)))
        dg, sh = top[1]
        judged.append((judge(mirror, dg, sh), mirror, dg, sh))
    judged.sort(key=lambda j: -j[0][0])
    (_, _, _), mirror, deg, shift = judged[0]
    # fine: turn ±2.5° by 0.25°, shift ±15 cm by 2.5 cm, on the smooth field
    top = (-1, None)
    for dd in np.arange(-2.5, 2.51, .25):
        q = place(mirror, deg + dd, shift, vc)
        for dx in np.arange(-.15, .151, .025):
            for dy in np.arange(-.15, .151, .025):
                s = _score(field, x0, y0, q + (dx, dy))
                if s > top[0]:
                    top = (s, (deg + dd, shift + (dx, dy)))
    deg, shift = top[1]
    fit, on, fb = judge(mirror, deg, shift)
    # another pose = the robot's walls put elsewhere (0.6 m apart on average), not the same one turned a little
    here = place(mirror, deg, shift, vc)
    other = max([j[0][0] for j in judged[1:]
                 if np.sqrt(((place(j[1], j[2], j[3], vc) - here) ** 2).sum(1).mean()) > 0.6] + [0.0])
    # plan = rot @ (S @ (robot_m - mean)) + shift  ->  robot_cm = 100 * (S @ rot.T @ (plan - shift)) + 100 * mean
    S = np.diag([1, -1]) if mirror else np.eye(2)
    m = 100 * S @ _rot(deg).T
    t = 100 * mean - m @ shift
    return {"align": {"m": [float(x) for x in m.ravel()], "t": [float(x) for x in t]},
            "score": round(top[0], 3), "fit": round(fit, 3), "on_walls": round(on, 3), "floor_bad": round(fb, 3),
            "margin": round(fit / other, 2) if other > 0.01 else 9.0, "mirror": bool(mirror), "deg": round(float(deg), 2)}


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

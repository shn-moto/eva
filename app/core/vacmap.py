"""The vacuum's map against the home's plan: geometry only, numpy only (no paid API, no scipy in the image).

Two frames:
    the plan   metres, the home's clean model (wifi-sense /home: rooms, walls), y down as drawn
    the robot  Valetudo's centimetres; on a robot without persistent maps (the first Roborock) every run
               draws a new map from its dock, so the frame moves with the dock

    align = {"m": [a, b, c, d], "t": [tx, ty]}      robot = M @ plan + t   (cm from m: |M| ~ 100)

register() finds the align itself: the robot's wall pixels laid on the plan's walls, turned so its straight walls run along the plan's (one of four ways, and
mirrored) with the shift from a cross-correlation, then refined on a fine grid. So the dock may be moved:
after the next run the new map lands on the plan again (user, 2026-12-06: «крутнулся и понял, где он»).

rects(poly) turns an outline (a room, a circle round a table) into up to 5 axis-aligned rectangles of the
robot's frame - what Valetudo's zone cleaning takes."""
import math

import numpy as np

CELL = 0.05                    # m, the plan's raster for matching
NEAR = 0.12                    # m, a wall pixel this close to a plan wall counts as on it
SCALE_MARGIN = 0.01    # how much better (fit) another scale must be than the plan's own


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
    "robot": [x, y, angle] or None, "dock": [x, y] or None, "zones": the zones it cleans now as the robot has
    them ([[x, y]...] cm each), "default": the placeholder map, "nonce"}."""
    px = m.get("pixelSize", 5)
    out = {"px": px, "walls": [], "floor": [], "path": [], "robot": None, "dock": None, "zones": [],
           "default": bool((m.get("metaData") or {}).get("defaultMap")),
           # the map's id: Valetudo's nonce is new on every request, vendorMapId stays for a run (2026-12-06)
           "nonce": (m.get("metaData") or {}).get("vendorMapId") or (m.get("metaData") or {}).get("nonce")}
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
        elif e.get("type") == "active_zone" and len(pts) >= 6:
            out["zones"].append([pts[i:i + 2] for i in range(0, len(pts) - 1, 2)])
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


def plan_walls(home, pad=1.0, builtins=False):
    """-> (wall mask, x0, y0): the plan's walls rasterised at CELL, with a margin round the home; with what the
    robot sees as walls too if asked: built-in furniture (a wardrobe's front) and doors kept shut (2026-12-06)."""
    w, h = home["size"]
    x0, y0 = -pad, -pad
    mask = np.zeros((int((h + 2 * pad) / CELL), int((w + 2 * pad) / CELL)), bool)
    # a window is wall below its sill to the robot (the living room's curve is all windows, 2026-12-06)
    for q in (home.get("walls") or []) + (home.get("windows") or []):
        m = _fill(mask, q["o"], x0, y0)
        for hole in q.get("h") or []:
            m &= ~_fill(mask, hole, x0, y0)
        mask |= m
    if builtins:
        for b in home.get("builtins") or []:
            mask |= _fill(mask, b["poly"], x0, y0)
        for dr in home.get("doors") or []:
            # a door kept shut (the entrance) is a wall to the robot: the plan's corners there are its anchors
            if dr.get("closed"):
                a, b = np.array(dr["a"], float), np.array(dr["b"], float)
                n = np.array([a[1] - b[1], b[0] - a[0]]) / max(np.hypot(*(b - a)), 1e-9) * 0.09    # half an outer wall (18 cm)
                mask |= _fill(mask, [a + n, b + n, b - n, a - n], x0, y0)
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


def dominant(pts_cm):
    """The direction of the straight walls among points (cm), mod 90°: the turn whose lines and their
    perpendiculars pile up sharpest. Furniture and round walls barely count - a long wall piles high."""
    ths = np.arange(0, 180, .25)
    best = []
    for t in np.radians(ths):
        p = pts_cm @ np.array([math.cos(t), math.sin(t)])
        c = np.bincount(((p - p.min()) / 5).astype(int)).astype(float)
        best.append((c * c).sum())
    best = np.array(best)
    both = best[:360] + best[360:]
    return float(ths[int(np.argmax(both))])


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


def register(home, d, scales=(0.94, 1.08), fixed=None):
    """The robot's map onto the plan at the scale that fits best: a plan from a phone's scan came out 3.5 %
    smaller than the robot's lidar sees it - 30-40 cm across the living room (2026-12-06). -> as _register,
    plus "scale" (the robot's metres per plan metre); the align carries it."""
    def at(sc):
        r = _register(home, dict(d, px=d["px"] / sc))        # the robot's map shrunk by sc, laid as it is
        if r:
            r["align"] = {"m": [v * sc for v in r["align"]["m"]], "t": [v * sc for v in r["align"]["t"]]}
            r["scale"] = round(float(sc), 4)
            # then shifted so the anchors sit on the plan's corners: the walls overall are pulled by furniture,
            # the corners are exact (2026-12-06: the corridor 15 cm off, «сдвигать вверх, смотри по коридору»)
            try:
                anc = anchors(home, d, r["align"], plan_c=pc)
                if len(anc) >= 2:
                    t0 = r["align"]["t"]
                    r["align"], _ = local(r["align"], anc, [[-99, -99], [99, 99]], near=0)
                    r["anchors"] = len(anc)
                    r["shift_cm"] = [round(float(v), 1) for v in np.subtract(r["align"]["t"], t0)]
            except Exception:
                pass
        return r
    pc = corners_plan(home)
    if fixed:
        # the scale set once for this home (profile tuning vacuum.scale): a fit on part of a map must not
        # re-guess it - an edit of the plan made it jump 1.04 -> 1.00 and the whole map shrank (2026-12-06)
        return at(fixed)
    tried = {}
    for sc in np.arange(scales[0], scales[1] + 1e-9, .02):
        tried[round(float(sc), 4)] = at(sc)
    best = max((r for r in tried.values() if r), key=lambda r: r["fit"], default=None)
    if not best:
        return None
    for sc in (best["scale"] - .01, best["scale"] - .005, best["scale"] + .005, best["scale"] + .01):
        r = at(sc)
        if r and r["fit"] > best["fit"]:
            best = r
    # the plan's own scale unless another is clearly better: a flat top (1.00-1.03 all alike on a half-map)
    # made the scale jump, and a wall drawn 25 cm off had passed for 3.5 % (the balcony door, 2026-12-06)
    one = tried.get(1.0)
    if one and best["fit"] - one["fit"] < SCALE_MARGIN:
        best = one
    return best


def _register(home, d):
    """The robot's map onto the plan at the plan's scale -> {"align", "fit", "on_walls", "floor_bad", "margin", ...} or None.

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
    walls, x0, y0 = plan_walls(home)
    mask = plan_walls(home, builtins=True)[0]        # what the robot sees as a wall: walls and the built-ins
    inside = np.zeros(mask.shape, bool)
    for q in home.get("outline") or []:
        inside |= _fill(mask, q["o"], x0, y0)
    if not inside.any():
        inside[:] = True
    solid = walls.copy()                             # floor is judged by the walls only: under a bed is floor                              # the walls less a cell: floor right at a wall is fine
    solid[1:] &= walls[:-1]; solid[:-1] &= walls[1:]; solid[:, 1:] &= walls[:, :-1]; solid[:, :-1] &= walls[:, 1:]
    bad = solid | ~inside
    near = near_field(mask, int(NEAR / CELL)) > 0
    # the search runs on the walls' faces to the rooms, all the robot can see: on whole walls a thick outer wall
    # outweighed the rooms and a pose turned 90° won (2026-12-07, outer walls drawn 30 cm)
    room = inside & ~mask
    face = np.zeros_like(mask)
    face[1:] |= room[:-1]; face[:-1] |= room[1:]; face[:, 1:] |= room[:, :-1]; face[:, :-1] |= room[:, 1:]
    face &= mask
    field = near_field(face, int(0.25 / CELL))
    H, W = mask.shape
    F = np.fft.rfft2(field, s=(2 * H, 2 * W))
    k = int(0.6 / CELL)

    def place(mirror, deg, shift, pts):
        return (pts * ([1, -1] if mirror else [1, 1])) @ _rot(deg).T + shift

    def judge(mirror, deg, shift):
        on = _share(near, x0, y0, place(mirror, deg, shift, vc), False)
        fb = _share(bad, x0, y0, place(mirror, deg, shift, fc), True) if len(fc) else 0.0
        return on - 3 * fb, on, fb

    # the turn is set by the straight walls: the robot's put along the plan's, one of four ways (and mirrored),
    # ±0.25° at most - the free search took 4° on the first run, a mean of the walls (0.75°) and a sofa at 7°,
    # and any freedom to turn lets the furniture pull it again (2026-12-06)
    wd, pd = dominant(wall_points(d, most=6000)), dominant(np.argwhere(mask)[:, ::-1] * CELL * 100.0)
    cands = []
    for mirror in (False, True):
        q0 = vc * ([1, -1] if mirror else [1, 1])
        base = pd + wd if mirror else pd - wd
        for deg in [base + k * 90 for k in range(4)]:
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
        for dd in (0,):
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
    # fine: turn ±0.25°, shift ±15 cm by 2.5 cm, on the smooth field
    top = (-1, None)
    for dd in (-.25, 0, .25):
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


# ---- anchors: corners where two straight walls meet, matched between the robot's map and the plan ----
# The plan is drawn by hand and the robot sees furniture: one rigid fit is off by 20-40 cm here and there
# (2026-12-06). Corners seen on this very map and found on the plan pull a zone to where it really is
# (local()) and show on the admin page where the plan is off (user: «узнавать зацепки в каждом месте и сводить
# координаты к единой по этим точкам»).

def _segments(grid, min_len, gap=2):
    """Axis-aligned straight runs of a boolean raster -> [(axis, pos, a, b)] in cells; axis "h" runs along x."""
    out = []
    for axis, g in (("h", grid), ("v", grid.T)):
        raw = []
        for i, row in enumerate(g):
            idx = np.flatnonzero(row)
            if not len(idx):
                continue
            cut = np.flatnonzero(np.diff(idx) > gap + 1)
            for s_, e_ in zip(np.r_[0, cut + 1], np.r_[cut, len(idx) - 1]):
                if idx[e_] - idx[s_] + 1 >= min_len:
                    raw.append((i, idx[s_], idx[e_]))
        groups = []                                  # a wall 2-3 cells thick: runs on next rows that overlap
        for i, a, b in raw:
            for gr in groups:
                if i - gr[1] <= 1 and min(b, gr[3]) > max(a, gr[2]):
                    gr[0].append(i); gr[1] = i; gr[2] = min(a, gr[2]); gr[3] = max(b, gr[3])
                    break
            else:
                groups.append([[i], i, a, b])
        out += [(axis, float(np.mean(rows)), a, b + 1) for rows, _, a, b in groups]
    return out


def _corners(segs, reach=3):
    """Where an "h" and a "v" segment end at each other -> [(x, y, sx, sy)] in cells; sx, sy: where the arms go."""
    out = []
    H = [q for q in segs if q[0] == "h"]
    V = [q for q in segs if q[0] == "v"]
    for _, y, a, b in H:
        for _, x, c, d in V:
            if not (a - reach <= x <= b + reach and c - reach <= y <= d + reach):
                continue
            ex = min(abs(x - a), abs(x - b)) <= reach
            ey = min(abs(y - c), abs(y - d)) <= reach
            if ex and ey:
                out.append((x, y, 1 if abs(x - a) <= reach else -1, 1 if abs(y - c) <= reach else -1))
    return out


def corners_plan(home):
    """-> [(x, y, sx, sy)] in plan metres: the corners of the wall faces (walls and built-ins) inside the home."""
    mask, x0, y0 = plan_walls(home, builtins=True)
    inside = np.zeros(mask.shape, bool)
    for q in home.get("outline") or []:
        inside |= _fill(mask, q["o"], x0, y0)
    free = inside & ~mask
    face = mask & (np.roll(free, 1, 0) | np.roll(free, -1, 0) | np.roll(free, 1, 1) | np.roll(free, -1, 1))
    return [(x0 + (x + .5) * CELL, y0 + (y + .5) * CELL, sx, sy) for x, y, sx, sy in _corners(_segments(face, 8))]


def corners_robot(d):
    """-> [(x, y, (ax, ay), (bx, by))] in robot cm: corners of its straight walls and their arms' directions.
    Arms of at least 60 cm: a round wall drawn in pixels makes steps, not corners."""
    v = wall_points(d, most=100000)
    if len(v) < 50:
        return []
    wd = dominant(v[np.linspace(0, len(v) - 1, min(len(v), 6000)).astype(int)])
    r = _rot(wd)
    q = v @ r                                        # turned so its walls run along the axes (r.T applied)
    lo = q.min(0)
    ij = ((q - lo) / 5).astype(int)
    g = np.zeros(ij.max(0)[::-1] + 1, bool)
    g[ij[:, 1], ij[:, 0]] = True
    out = []
    for x, y, sx, sy in _corners(_segments(g, 12)):
        p = r @ (lo + (np.array([x, y]) + .5) * 5)
        out.append((float(p[0]), float(p[1]), tuple((r @ [sx, 0]).round(3)), tuple((r @ [0, sy]).round(3))))
    return out


def anchors(home, d, align, reach=0.4, plan_c=None):
    """The robot's corners matched to the plan's under a fit: same kind of corner, the nearest within `reach`
    m, one to one -> [{"plan": [x, y] m, "seen": [x, y] m (where it really is, on the plan), "robot": [x, y] cm}]."""
    pc = plan_c if plan_c is not None else corners_plan(home)
    if not pc:
        return []
    m = np.array(align["m"], float).reshape(2, 2)
    mi = np.linalg.inv(m)
    P = np.array([[x, y] for x, y, _, _ in pc])
    kinds = [(sx, sy) for _, _, sx, sy in pc]
    pairs = []
    for x, y, a, b in corners_robot(d):
        seen = inverse(align, [[x, y]])[0]
        da, db = mi @ a, mi @ b                      # the arms on the plan
        k = (int(np.sign(round(da[0] + db[0], 3))), int(np.sign(round(da[1] + db[1], 3))))
        dist = np.hypot(*(P - seen).T)
        for j in np.argsort(dist):
            if dist[j] > reach:
                break
            if kinds[j] == k:
                pairs.append((dist[j], j, seen, [x, y]))
                break
    pairs.sort(key=lambda p: p[0])
    used, out = set(), []
    for dd, j, seen, rb in pairs:
        if j not in used:
            used.add(j)
            out.append({"plan": [round(float(P[j][0]), 3), round(float(P[j][1]), 3)],
                        "seen": [round(float(seen[0]), 3), round(float(seen[1]), 3)],
                        "robot": [round(rb[0]), round(rb[1])], "d": round(float(dd), 3)})
    return out


def local(align, anc, poly, near=1.0):
    """The fit pulled by the anchors round an outline (within `near` m of its box): the plan's corners there
    moved to where the robot sees them. -> (align, how many anchors pulled it)."""
    p = np.asarray(poly, float)
    lo, hi = p.min(0) - near, p.max(0) + near
    sel = [a for a in anc if lo[0] <= a["plan"][0] <= hi[0] and lo[1] <= a["plan"][1] <= hi[1]]
    if not sel:
        return align, 0
    delta = np.median(np.array([np.subtract(a["seen"], a["plan"]) for a in sel]), axis=0)
    m = np.array(align["m"], float).reshape(2, 2)
    # robot = M (plan + delta) + t: the room's outline put where its corners are really seen
    return {"m": align["m"], "t": [float(v) for v in np.array(align["t"], float) + m @ delta]}, len(sel)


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


def _inside(p, gx, gy):
    """Grid points (gx, gy) inside the polygon p (N x 2), even-odd."""
    out = np.zeros(gx.shape, bool)
    for (x1, y1), (x2, y2) in zip(p, np.roll(p, -1, 0)):
        if y1 != y2:
            out ^= ((y1 > gy) != (y2 > gy)) & (gx < (x2 - x1) * (gy - y1) / (y2 - y1) + x1)
    return out


def overlap_m2(a, b, step=0.05):
    """Shared floor of two outlines in plan metres, m2 (a grid of `step`)."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    lo, hi = np.maximum(a.min(0), b.min(0)), np.minimum(a.max(0), b.max(0))
    if (hi <= lo).any():
        return 0.0
    gx, gy = np.meshgrid(np.arange(lo[0] + step / 2, hi[0], step), np.arange(lo[1] + step / 2, hi[1], step))
    return float((_inside(a, gx, gy) & _inside(b, gx, gy)).sum()) * step * step


def inside(poly, x, y):
    """One point inside an outline."""
    return bool(_inside(np.asarray(poly, float), np.array([[x]]), np.array([[y]]))[0, 0])


def _near(p, gx, gy, d):
    """Grid points within d of the polygon p's edges."""
    out = np.zeros(gx.shape, bool)
    for (x1, y1), (x2, y2) in zip(p, np.roll(p, -1, 0)):
        ex, ey = x2 - x1, y2 - y1
        k = np.clip(((gx - x1) * ex + (gy - y1) * ey) / max(ex * ex + ey * ey, 1e-9), 0, 1)
        out |= (gx - x1 - k * ex) ** 2 + (gy - y1 - k * ey) ** 2 <= d * d
    return out


def rects(poly_plan, align, most=5, cover=0.98, min_m2=0.2, cell_cm=5, holes=(), margin_m=0.0, min_side_cm=30, cuts=(),
          reach_cm=20):
    """An outline in plan metres -> up to `most` rectangles [x1, y1, x2, y2] in robot cm, axis-aligned in the
    robot's frame, inside the outline, greedily largest first until `cover` of it is taken. `holes` (outlines in
    plan metres: the built-ins) are left out with `margin_m` round them - the zone stops short of a cabinet the
    robot can drive into (2026-12-07: the corridor's zone took the shoe cabinet in, and he went for it). A strip
    narrower than `min_side_cm` is not a zone (the robot is 35 cm wide) when it runs along a rectangle already taken
    (within `reach_cm`: the robot's body sweeps it from there) - a passage of its own between two built-ins is
    (2026-12-17: the bedroom's strip between the bed and the wardrobes, the margins leave its centre 17 cm, was
    dropped and the room's zone was one strip by the east wall). Cover 98 %: at 92 the corridor's niche
    by the bathroom (8 % of it) was left out (2026-12-07). Cells of 5 cm: with 10 the cabinet's
    margin grew to 25 cm on a map turned half a degree. `cuts`: outlines taken out as they are, no margin -
    floor that belongs to another zone."""
    p = apply(align, poly_plan)
    lo, hi = p.min(0), p.max(0)
    w, h = int((hi[0] - lo[0]) / cell_cm) + 1, int((hi[1] - lo[1]) / cell_cm) + 1
    xs = lo[0] + (np.arange(w) + .5) * cell_cm
    ys = lo[1] + (np.arange(h) + .5) * cell_cm
    gx, gy = np.meshgrid(xs, ys)
    inside = _inside(p, gx, gy)
    # a cell is out when its edge comes within the margin: its centre within margin + half a cell
    pad = margin_m * float(np.hypot(align["m"][0], align["m"][2])) + cell_cm * .5
    for hole in holes:
        q = apply(align, hole)
        if (q.max(0) < lo - pad).any() or (q.min(0) > hi + pad).any():
            continue
        inside &= ~(_inside(q, gx, gy) | _near(q, gx, gy, pad))
    for cut in cuts:
        inside &= ~_inside(apply(align, cut), gx, gy)
    total, left, out = inside.sum(), inside.copy(), []
    min_cells = min_m2 * 1e4 / cell_cm ** 2
    while len(out) < most and left.sum() > (1 - cover) * total:
        area, i0, j0, i1, j1 = _largest(left)
        if area < min_cells:
            break
        left[i0:i1 + 1, j0:j1 + 1] = False
        if min(i1 - i0 + 1, j1 - j0 + 1) * cell_cm < min_side_cm:
            r = int(reach_cm / cell_cm)
            near = np.zeros_like(left)
            for x1, y1, x2, y2 in out:
                a, b = int(round((y1 - lo[1]) / cell_cm)), int(round((x1 - lo[0]) / cell_cm))
                c, d = int(round((y2 - lo[1]) / cell_cm)), int(round((x2 - lo[0]) / cell_cm))
                near[max(0, a - r):c + r, max(0, b - r):d + r] = True
            if near[i0:i1 + 1, j0:j1 + 1].mean() > 0.5:
                continue
        out.append([round(float(lo[0] + j0 * cell_cm)), round(float(lo[1] + i0 * cell_cm)),
                    round(float(lo[0] + (j1 + 1) * cell_cm)), round(float(lo[1] + (i1 + 1) * cell_cm))])
    return out


def left_rects(rects, path, swept_cm=16, cell_cm=5, most=5, min_m2=0.25, min_side_cm=30, done=0.9):
    """Zones (robot cm) -> the rectangles of them its path has not swept yet, or [] when `done` of them is.
    (2026-12-09: after a way out the robot resumed the hall's zone from its beginning - the firmware drops a zone's
    progress after manual control - and went over the whole hall a second time.) `swept_cm`: half the swath its
    brush takes round the path."""
    if not rects:
        return []
    r = np.asarray(rects, float)
    lo, hi = r[:, :2].min(0), r[:, 2:].max(0)
    w, h = int((hi[0] - lo[0]) / cell_cm) + 1, int((hi[1] - lo[1]) / cell_cm) + 1
    xs = lo[0] + (np.arange(w) + .5) * cell_cm
    ys = lo[1] + (np.arange(h) + .5) * cell_cm
    gx, gy = np.meshgrid(xs, ys)
    inside = np.zeros(gx.shape, bool)
    for x1, y1, x2, y2 in r:
        inside |= (gx >= x1) & (gx < x2) & (gy >= y1) & (gy < y2)
    swept = np.zeros(gx.shape, bool)
    pts = np.asarray(path, float).reshape(-1, 2)
    k = int(swept_cm / cell_cm) + 1
    for a, b in zip(pts[:-1], pts[1:]) if len(pts) > 1 else [(pts[0], pts[0])] if len(pts) else []:
        n = max(1, int(np.hypot(*(b - a)) / cell_cm))
        for t in np.linspace(0, 1, n + 1):
            x, y = a + (b - a) * t
            j, i = int((x - lo[0]) / cell_cm), int((y - lo[1]) / cell_cm)
            if -k <= i < h + k and -k <= j < w + k:
                i0, i1, j0, j1 = max(0, i - k), min(h, i + k + 1), max(0, j - k), min(w, j + k + 1)
                if i0 < i1 and j0 < j1:
                    swept[i0:i1, j0:j1] |= (gx[i0:i1, j0:j1] - x) ** 2 + (gy[i0:i1, j0:j1] - y) ** 2 <= swept_cm ** 2
    left = inside & ~swept
    if not inside.sum() or left.sum() <= (1 - done) * inside.sum():
        return []
    out, min_cells = [], min_m2 * 1e4 / cell_cm ** 2
    while len(out) < most:
        area, i0, j0, i1, j1 = _largest(left)
        if area < min_cells:
            break
        left[i0:i1 + 1, j0:j1 + 1] = False
        if min(i1 - i0 + 1, j1 - j0 + 1) * cell_cm < min_side_cm:
            continue
        out.append([round(float(lo[0] + j0 * cell_cm)), round(float(lo[1] + i0 * cell_cm)),
                    round(float(lo[0] + (j1 + 1) * cell_cm)), round(float(lo[1] + (i1 + 1) * cell_cm))])
    return out


def circle(x, y, r, n=16):
    """A round outline (plan metres) - the area round a place."""
    return [[x + r * math.cos(2 * math.pi * k / n), y + r * math.sin(2 * math.pi * k / n)] for k in range(n)]

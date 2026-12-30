"""The robot vacuum spinning its wheels in one place: Eva notices and drives it out (user, 2026-12-07).

(2026-12-07: on the carpet's edge by a chair's leg it stood for minutes, wheels turning, «cleaning» - its firmware
knows a stuck robot only by the bumper or a wheel motor's load; a wheel without grip has neither. Its lidar saw
it stand still, but nothing compares the two. Backing off and going on sent it into the same leg; a turn of 70°
and 35 cm aside got it out, and from there it went on.)

Watch: while it cleans or drives, every few s its SLAM pose (lidar) and its wheel odometry from the live logs on
the robot (/run/shm/SLAM_fprintf.log, PLAYER_fprintf.log). The wheels covering ground while the lidar pose stays
within a few cm for `vacuum.slip_s` = slipping.

Way out, each step checked by the lidar pose:
  1. pause, take manual control, back off 20 cm (the cliff sensors are in front);
  2. the ways out in order: straight across the edge of the zone it stands at (a carpet's edge taken at a slant:
     one wheel up, one down - it hangs on it), then along the walls' axes, then plain turns of 60°..180° - each
     group ranked on its own map by how far it runs free at its width, away from where it was caught before;
  3. turn to the best, drive 35-45 cm; no progress - back a little, the next one;
  4. hand it back: the part of its zone its path has not swept yet, without a square round every spot it was
     caught at in this run (its route would lead it back in); a whole-home run is resumed.
Nothing worked `vacuum.slip_max` times in a run: it says it gives up and the family gets the Telegram line.
A command from anybody ends a way out at once.
"""
import math
import os
import random
import threading
import time
import urllib.request
import json

from core import profile, vacvoice
from core.util import log

SLIP_S = profile.tune("vacuum.slip_s", 45)          # s the wheels turn while the lidar pose stays put
SLIP_MAX = profile.tune("vacuum.slip_max", 4)       # ways out tried in one run before it gives up
STILL_M = 0.06
ACTIVE = ("cleaning", "returning", "moving")
TURNS = (60, -60, 100, -100, 140, -140, 180)        # degrees from its heading
_st = {"thread": None, "traps": [], "fails": 0, "zone": None, "busy": False, "run": None}
# the zone and an escape in progress survive a restart of the brain (2026-12-07: a deploy killed an escape right
# after its pause - the robot stood paused mid-carpet until somebody noticed)
DISK = "/var/lib/eva/vacslip.json"


def _disk(**kw):
    try:
        with open(DISK, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    if kw:
        d.update(kw)
        try:
            with open(DISK + ".tmp", "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(DISK + ".tmp", DISK)
        except OSError as e:
            log(f"vacuum slip: {e}")
    return d


_st["zone"], _st["zone_name"], _st["zone_at"] = _disk().get("zone"), _disk().get("zone_name") or "", _disk().get("zone_at") or 0
if _st["zone"] and not _st["zone_at"]:          # written before zone_at existed: the file's time
    try:
        _st["zone_at"] = os.path.getmtime(DISK)
    except OSError:
        pass


def recover(status):
    """From vacuum.watch()'s first poll: the brain died during an escape (a deploy, a crash) - the robot is handed
    back as the escape would have done it. -> what was done, or None."""
    esc = _disk().get("escape")
    if not esc:
        return None
    _disk(escape=None)
    age = time.time() - esc.get("at", 0)
    if age > 900 or status not in ("paused", "manual_control", "idle"):
        return None
    try:
        if status == "manual_control":
            _put({"action": "disable"})
            time.sleep(2)
        how = _resume(esc.get("was"))
    except Exception as e:
        how = f"failed: {e}"
    log(f"vacuum slip: the brain restarted in the middle of an escape {int(age)} s ago, robot {status} - {how}")
    return how


def _vac():
    from core import vacuum
    return vacuum


def _rescue():
    from core import vacrescue
    return vacrescue


def zone(rects, name=""):
    """vacuum.act started these zones (Valetudo cm; None - the whole home): a repeated trap restarts them
    without the spot. The name goes with them to the admin page, which draws the zone being cleaned."""
    _st["zone"] = [list(map(float, r)) for r in rects] if rects else None
    _st["zone_name"] = name if rects else ""
    _st["zone_at"] = time.time()
    _st["traps"], _st["fails"] = [], 0
    _disk(zone=_st["zone"], zone_name=_st["zone_name"], zone_at=_st["zone_at"])


def _ang(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def poses():
    """-> ((x, y, yaw) lidar m, (x, y, yaw) wheels m or None) from the robot's live logs, or None."""
    out = vacvoice.ssh("tail -n 30 /run/shm/SLAM_fprintf.log | grep estimate | tail -1; echo --; "
                       "tail -n 60 /run/shm/PLAYER_fprintf.log | grep 'position3d 04' | tail -1", timeout=8)
    try:
        a, b = (out or "").split("--")
        a, b = a.split(), b.split()
        return (float(a[2]), float(a[3]), float(a[4])), ((float(b[7]), float(b[8]), float(b[9])) if len(b) > 9 else None)
    except (ValueError, IndexError):
        return None


def slipping(hist, now):
    """hist: [(t, lidar, wheels)]. The last SLIP_S s: the lidar pose within STILL_M and its heading within 0.25 rad,
    the wheels driving or turning (> 0.3 m of their own path, a turn counted at the robot's radius)."""
    win = [h for h in hist if now - h[0] <= SLIP_S + 2 and h[2]]
    if not win or now - win[0][0] < SLIP_S - 2:
        return False
    lx = [h[1][0] for h in win]
    ly = [h[1][1] for h in win]
    if max(lx) - min(lx) > STILL_M or max(ly) - min(ly) > STILL_M:
        return False
    if max(abs(_ang(h[1][2] - win[0][1][2])) for h in win) > 0.25:
        return False
    path = sum(math.hypot(b[2][0] - a[2][0], b[2][1] - a[2][1]) + 0.17 * abs(_ang(b[2][2] - a[2][2]))
               for a, b in zip(win, win[1:]))
    return path > 0.3


def ensure(status):
    """vacuum.watch calls this every minute: the watch runs while the robot is busy."""
    if status in ACTIVE and not (_st["thread"] and _st["thread"].is_alive()):
        _st["thread"] = threading.Thread(target=_watch, daemon=True, name="vacuum-slip")
        _st["thread"].start()
    if status == "docked":
        _st["traps"], _st["fails"] = [], 0


def _status():
    try:
        return next((a.get("value") for a in _vac()._call("/state/attributes", timeout=4)
                     if a.get("__class") == "StatusStateAttribute"), None)
    except Exception:
        return None


def _watch():
    from core import vacdock
    hist, idle_since, st, st_at, homing = [], None, _status(), time.time(), False
    while True:
        now = time.time()
        if now - st_at > 5:                     # the hall is ~15 s from the dock: round its corner in time
            was, (st, st_at) = st, (_status(), now)
            if was == "returning" and st == "idle":
                _rescue().check(was, st)        # gave up at the dock: at once, not at the minute's poll
        if st in ("docked", "cleaning"):
            homing = False
        if st == "returning" and not homing:
            homing = True                       # once a way home
            try:
                if vacdock.round_corner(now):
                    hist, st, st_at = [], _status(), time.time()
            except Exception as e:
                log(f"vacuum dock: round the corner: {e}")
        if st not in ACTIVE:
            idle_since = idle_since or now
            if now - idle_since > 60:
                return
            hist = []
            time.sleep(5)
            continue
        idle_since = None
        p = poses()
        if p:
            hist = [h for h in hist if now - h[0] < SLIP_S + 10] + [(now, p[0], p[1])]
            if slipping(hist, now):
                log(f"vacuum slip: wheels turning, lidar still at {p[0][0]:.2f},{p[0][1]:.2f} for {SLIP_S} s ({st})")
                escape(st)
                hist, st, st_at = [], _status(), time.time()
        time.sleep(4)


# ---- driving it by hand (Valetudo's manual control), checked by the lidar ----

def _put(body):
    """One manual-control call; a failed one is not the end of a way out (Valetudo answered 500 once mid-run,
    2026-12-07): logged, and control taken again."""
    def call(b):
        req = urllib.request.Request(_vac().url() + "/api/v2/robot/capabilities/HighResolutionManualControlCapability",
                                     data=json.dumps(b).encode(), method="PUT", headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    try:
        call(body)
    except Exception as e:
        log(f"vacuum slip: manual control {body.get('action')}: {e}")
        if body.get("action") == "move":
            try:
                call({"action": "enable"})
            except Exception:
                pass


_live = {"p": None, "at": 0.0, "proc": None}


def _stream_start():
    """The lidar pose as the robot writes it (a line every 0.2 s while it moves): polling it between driving
    commands made the drive jerk - the wake-up zero moves stopped it each time (2026-12-07)."""
    import subprocess
    cmd = vacvoice.ssh_cmd("tail -n 1 -F /run/shm/SLAM_fprintf.log | grep --line-buffered estimate")
    if not cmd:
        return
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
    _live.update(p=None, at=0.0, proc=proc)

    def read():
        for ln in proc.stdout:
            f = ln.split()
            try:
                _live["p"], _live["at"] = (float(f[2]), float(f[3]), float(f[4])), time.time()
            except (ValueError, IndexError):
                pass
    threading.Thread(target=read, daemon=True).start()


def _stream_stop():
    if _live["proc"]:
        _live["proc"].kill()
        _live["proc"] = None


def _pose(wait=3.0, wake=True):
    """The lidar pose, at most 1.5 s old. In manual control its SLAM stops while nothing moves: with `wake` a zero
    move starts it (never while driving - it would stop the drive)."""
    t0 = time.time()
    while time.time() - t0 < wait:
        if _live["p"] and time.time() - _live["at"] < 1.5:
            return _live["p"]
        if wake:
            _put({"action": "move", "vector": {"velocity": 0, "angle": 0}})
        time.sleep(0.3)
    if not _live["proc"]:                         # no stream (a test, no ssh): the logs' last line
        p = poses()
        return p[0] if p else None
    return _live["p"]


def _cancelled(t0):
    return _rescue()._job["cmd_at"] > t0


def _drive(t0, heading=None, dist=0.0, back=False, limit=12.0):
    """Turn to `heading` (rad, the lidar's frame) and/or drive `dist` m (backwards with `back`).
    -> metres actually covered by the lidar pose."""
    p0 = _pose()
    if not p0:
        return 0.0
    start, tend = p0, time.time() + limit
    if heading is not None:
        while time.time() < tend and not _cancelled(t0):
            p = _pose(1.0, wake=False) or p0
            err = _ang(heading - p[2])
            if abs(err) < 0.2:
                break
            _put({"action": "move", "vector": {"velocity": 0, "angle": -math.degrees(max(-1.2, min(1.2, 2 * err)))}})
            time.sleep(0.2)
    p, moved, stall = start, 0.0, []
    while dist and time.time() < tend and not _cancelled(t0):
        _put({"action": "move", "vector": {"velocity": -0.5 if back else 0.5, "angle": 0}})
        time.sleep(0.2)
        p = _pose(1.0, wake=False) or p
        moved = math.hypot(p[0] - start[0], p[1] - start[1])
        if moved >= dist:
            break
        stall = [s for s in stall if time.time() - s[0] < 3] + [(time.time(), moved)]
        if len(stall) > 8 and stall[-1][1] - stall[0][1] < 0.03:
            break                                         # pushes and goes nowhere
    return moved


def rank(d, robot_cm, yaw, avoid_cm=(), turns=TURNS):
    """The ways out on its map: [(degrees from its heading, free cm ahead)] best first. The map's y runs down,
    the lidar's up: a heading yaw points (cos, -sin) on the map."""
    px = d["px"]
    walls = {((x + k), y) for x, y, n in d["walls"] for k in range(n)}
    out = []
    for deg in turns:
        a = yaw + math.radians(deg)
        ux, uy = math.cos(a), -math.sin(a)
        free = 0
        for s in range(15, 65, 5):
            hit = False
            for lat in (-14, 0, 14):
                cx, cy = robot_cm[0] + ux * s - uy * lat, robot_cm[1] + uy * s + ux * lat
                i, j = int(cx // px), int(cy // px)
                if any((i + di, j + dj) in walls for di in (-1, 0, 1) for dj in (-1, 0, 1)):
                    hit = True
                    break
                if any(math.hypot(cx - ax, cy - ay) < 35 for ax, ay in avoid_cm):
                    hit = True
                    break
            if hit:
                break
            free = s
        out.append((deg, free))
    return sorted(out, key=lambda r: (-r[1], abs(abs(r[0]) - 100)))


def edge_normal(rects, c, near=35):
    """Standing within `near` cm of a zone's edge (a carpet's, as a rule): the heading straight into the zone across
    that edge, rad in the lidar's frame (map +x = yaw 0, map +y = yaw -90°); None elsewhere."""
    best = None
    for x1, y1, x2, y2 in rects or ():
        x1, x2, y1, y2 = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
        if not (x1 - near <= c[0] <= x2 + near and y1 - near <= c[1] <= y2 + near):
            continue
        for dist, yaw in ((abs(c[0] - x1), 0.0), (abs(c[0] - x2), math.pi), (abs(c[1] - y1), -math.pi / 2), (abs(c[1] - y2), math.pi / 2)):
            if dist <= near and (best is None or dist < best[0]):
                best = (dist, yaw)
    return best[1] if best else None


def plan_ways(d, robot_cm, yaw, rects=None, avoid_cm=()):
    """The order of headings to try, [(degrees from its heading, free cm)]: across the edge of the zone it stands at
    (a carpet's edge taken at a slant lifts one wheel - the user, 2026-12-07: «зависает на перепаде высоты с
    ковром, когда едет по диагонали»), then along the walls' axes (thresholds and carpets lie along the walls,
    and its lidar frame is square to them: the dock stands at a wall), then the plain turns - each group by
    how far it runs free on its map."""
    rel = lambda a: round(math.degrees(_ang(a - yaw)))
    first = []
    n = edge_normal(rects, robot_cm)
    if n is not None:
        first = rank(d, robot_cm, yaw, avoid_cm, turns=(rel(n),))
    axes = rank(d, robot_cm, yaw, avoid_cm, turns=tuple(rel(k * math.pi / 2) for k in range(4)))
    out = []
    for deg, free in first + axes + rank(d, robot_cm, yaw, avoid_cm):
        if abs(deg) >= 25 and all(abs(_ang(math.radians(deg - o))) > math.radians(20) for o, _ in out):
            out.append((deg, free))
    return out, n is not None


def _cut(rects, box):
    """Zones (cm) without the box [x1, y1, x2, y2]: each rect cut into up to four, strips under 30 cm dropped."""
    hx1, hy1, hx2, hy2 = box
    out = []
    for x1, y1, x2, y2 in rects:
        x1, x2, y1, y2 = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
        if hx1 >= x2 or hx2 <= x1 or hy1 >= y2 or hy2 <= y1:
            out.append([x1, y1, x2, y2])
            continue
        parts = [[x1, y1, x2, hy1], [x1, hy2, x2, y2], [x1, max(y1, hy1), hx1, min(y2, hy2)], [hx2, max(y1, hy1), x2, min(y2, hy2)]]
        out += [q for q in parts if q[2] - q[0] >= 30 and q[3] - q[1] >= 30]
    return out


def _holes(rects, spots, half=30, join=100):
    """Zones (cm) without a square of `half` cm round every spot it was caught at in this run; spots within `join` cm
    of each other make one box round them all - a rug is bigger than one square (2026-12-07: a kitchen mat, caught
    at its other side each time, as every restart cut only the last spot out of the whole zone). 5 largest kept."""
    boxes = []
    for c in spots:
        b = [c[0] - half, c[1] - half, c[0] + half, c[1] + half]
        for o in list(boxes):
            if b[0] - join + 2 * half <= o[2] and o[0] <= b[2] + join - 2 * half and                b[1] - join + 2 * half <= o[3] and o[1] <= b[3] + join - 2 * half:
                boxes.remove(o)
                b = [min(b[0], o[0]), min(b[1], o[1]), max(b[2], o[2]), max(b[3], o[3])]
        boxes.append(b)
    out = [list(r) for r in rects]
    for b in boxes:
        out = _cut(out, b)
    return sorted(out, key=lambda q: -(q[2] - q[0]) * (q[3] - q[1]))[:5]


def _resume(was):
    """Hand the robot back after manual control -> what was done. A zone is never resumed by the firmware: after
    manual control it starts the zone from its beginning (2026-12-09: the whole hall a second time) - the part its
    path has not swept yet is sent instead, nothing left = home (the room queue goes on from there, vacuum.chain).
    A whole-home run paused is resumed; from idle a plain start is a new run on a new map - the dock and the fit
    on the plan gone (2026-12-07: after a way out it said idle, «start» began a whole-home run from the carpet on
    map 3127), so with no zone known it is sent home."""
    from core import vacmap
    vac, st = _vac(), _status()
    if was == "cleaning" and _st["zone"]:
        z = _holes(_st["zone"], [t["at"] for t in _st["traps"]]) or _st["zone"]
        try:
            rest = vacmap.left_rects(z, vacmap.decode(vac._call("/state/map", timeout=10))["path"])
        except Exception as e:
            log(f"vacuum slip: the rest of the zone: {e}")
            rest = z
        if rest:
            vac._call("/capabilities/ZoneCleaningCapability", vac._zone_rects(rest))
            return f"the rest of the zone sent ({len(rest)} of {len(z)} rects: {rest})"
        vac.send_home()
        return "the zone was swept already - sent home"
    if st == "paused":
        vac._call("/capabilities/BasicControlCapability", {"action": "start"})
        return "resumed"
    vac.send_home()
    return f"sent home ({st}: a plain start would make a new map)"


def escape(was):
    """Drive it out of the spot (see the module's text); `was`: its status when it got caught."""
    from core import vacmap
    if _st["busy"]:
        return
    _st["busy"], t0 = True, time.time()
    _disk(escape={"at": t0, "was": was})
    vac = _vac()
    try:
        vac._call("/capabilities/BasicControlCapability", {"action": "pause"})
        time.sleep(2.5)
        d = vacmap.decode(vac._call("/state/map", timeout=10))
        robot_cm = d["robot"][:2] if d["robot"] else None
        retry, _ = _rescue()._phrases()
        if retry:
            threading.Thread(target=_rescue()._speak, args=(random.choice(retry),), daemon=True).start()
        _put({"action": "disable"})
        time.sleep(1)
        _put({"action": "enable"})
        time.sleep(1)
        _stream_start()
        here = _pose()
        if not here or robot_cm is None:
            log("vacuum slip: no pose / no map - left paused")
            return
        near = lambda t: math.hypot(t["at"][0] - robot_cm[0], t["at"][1] - robot_cm[1]) < 50
        again = [t for t in _st["traps"] if near(t)]
        trap = {"at": tuple(robot_cm), "out": None}
        _st["traps"].append(trap)
        _drive(t0, dist=0.2, back=True, limit=6)
        here = _pose() or here
        # other spots it was caught at are kept away from; here, what got it out before is tried first
        ways, at_edge = plan_ways(d, robot_cm, here[2], _st["zone"], avoid_cm=[t["at"] for t in _st["traps"] if not near(t)])
        worked = [t["out"] for t in again if t["out"] is not None]
        if worked:
            ways = sorted(ways, key=lambda w: abs(_ang(math.radians(w[0] - worked[-1]))))
        log(f"vacuum slip: ways out (deg from heading, free cm): {ways}")
        out = None
        for deg, free in ways:
            if _cancelled(t0) or free < 20:
                break
            moved = _drive(t0, heading=here[2] + math.radians(deg), dist=0.45 if at_edge else 0.35)
            log(f"vacuum slip: tried {deg:+d}°: {moved:.2f} m")
            if moved >= 0.2:
                out = trap["out"] = deg
                break
            _drive(t0, dist=0.08, back=True, limit=4)
            here = _pose() or here
        _put({"action": "disable"})
        time.sleep(1)
        if _cancelled(t0):
            log("vacuum slip: a person took over")
            return
        if out is None:
            _st["fails"] += 1
            if _st["fails"] >= SLIP_MAX:
                _gave_up()
            else:
                log(f"vacuum slip: no way out found ({_st['fails']}/{SLIP_MAX}) - {_resume(was)}, it may free itself")
            return
        if was == "cleaning":       # caught here before: _resume leaves the spot out (_holes)
            how = _resume(was)
        else:
            vac.send_home()
            how = "sent home"
        log(f"vacuum slip: out by a turn of {out:+d}°, {how}")
        _rescue()._note(f"[пылесос: буксовал на месте, Ева вывела его поворотом на {out:+d}° и отъездом; {how}]")
    except Exception as e:
        log(f"vacuum slip: {e}")
        try:
            _put({"action": "disable"})
        except Exception:
            pass
    finally:
        _stream_stop()
        _st["busy"] = False
        _disk(escape=None)


def _gave_up():
    r = _rescue()
    _, give = r._phrases()
    if give:
        r._speak(random.choice(give))
    where = ""
    try:
        where = r._where()[2] or ""
    except Exception:
        pass
    name = _vac().conf().get("name") or "Пылесос"
    r._tell(f"{name} застрял{f' ({where})' if where else ''}: колёса крутятся на месте, выехать не смог. Нужна помощь.")
    r._note(f"[пылесос: буксует на месте, {r._tries(SLIP_MAX)} вывести не помогли, семье написано]")
    log("vacuum slip: gave up")

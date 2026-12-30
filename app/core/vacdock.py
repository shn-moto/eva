"""The robot vacuum put onto its dock by hand (Valetudo's manual control), without its own navigation.

Why (2026-12-19): on the first start after a boot the robot looks for itself on its map and may take a place 30-40 cm
and 7-12 degrees off (core/vacmapbak.py relocation). From then on its map is turned against the room: «home» plans
round walls that are not there, stops ~25 cm in front of the dock, turns on the spot for half a minute and gives up
(«back_dock_nearby»); sent home again it does exactly the same. Its own moves stay right relative to each other, and
it writes where the dock is in that same turned frame as it leaves it (ChargerPos.data) - so the dock's place is known
to a centimetre in the frame the lidar pose is given in, whatever the map says.

The robot stands on the dock tail in: the contacts are behind, the heading on the dock points into the room. So:
to a point in front of the dock, turn to the dock's heading, back in with the sideways error steered out, stop on the
contact. The walls of its map are looked at first (2026-12-26, the user: «Ева ломится напролом вместо того чтобы
проехать дальше в коридор»): the partition's end stands 15 cm from the dock's middle, and backing in along the dock's
own heading scraped along it - so the way in is a line with room for its body (lead()), reached by a route off the
walls (route()). The dock itself is in the way too, but for the last stretch, tail first. Where it runs into something
the map does not show it stops pushing within a second, backs off, remembers the place and plans the route again.
A miss: out again and in from another distance / a little to the side (WAYS)."""
import heapq
import math
import re
import subprocess
import threading
import time

from core import vacvoice
from core.util import log

R = "/mnt/data/rockrobo"
BEHIND = 0.175                  # m from the robot's centre on the dock back to the place ChargerPos.data holds
WAYS = ((0.45, 0.0), (0.60, 0.0), (0.45, 0.03), (0.45, -0.03), (0.75, 0.0), (0.60, 0.05), (0.60, -0.05))
BUMPS = 6                       # so many things run into on one way in, then the next way


BODY = 0.175                    # m, its radius
CELL = 0.05


def walls():
    """[(x, y)] of its map's walls, m in the frame of its lidar pose; [] when they cannot be trusted: a start that took
    a false place (the dock then lies far from where it was at the boot) has the walls of the map beside the real ones."""
    from core import vacmap
    try:
        out = vacvoice.ssh("grep -a ' set_pose ' /run/shm/SLAM_fprintf.log | tail -1", timeout=8) or ""
        boot, d = [float(v) for v in out.split()[2:4]], dock_pose()
        if not d or math.hypot(d[0] - boot[0], d[1] - boot[1]) > 0.10:
            log("vacuum dock: its map is off the room, the walls are not used")
            return []
        m = vacmap.decode(_vac()._call("/state/map", timeout=8))
        px = m["px"]
        # Valetudo's cm: 2560 is the frame's zero, y turned over (its zones on the robot, 2026-12-26: 2113 -> -4470 mm)
        return [(((x + i + .5) * px - 2560) / 100, (2560 - (y + .5) * px) / 100) for x, y, n in m["walls"] for i in range(n)]
    except Exception as e:
        log(f"vacuum dock: no walls: {e}")
        return []


def _room(w, x, y):
    return min((math.hypot(x - a, y - b) for a, b in w), default=9.0)


def lead(w, dock, far=0.6):
    """The angle (rad, off the dock's heading) of the line it backs in along: the nearest to the dock's own heading
    that leaves its body as much room as the dock itself does. A map's wall is a cell wide, so the dock's own room is
    the measure, not the body's radius alone."""
    x, y, yaw = dock
    w = [q for q in w if math.hypot(q[0] - x, q[1] - y) < far + 0.5]
    if not w:
        return 0.0
    need = min(_room(w, x, y) + 0.01, BODY + 0.03)         # its steering wanders by a centimetre

    def tight(deg):
        a = yaw + math.radians(deg)
        return min(_room(w, x + r * math.cos(a), y + r * math.sin(a)) for r in [0.04 * i for i in range(2, int(far / 0.04) + 1)])
    ways = sorted(range(-40, 41, 5), key=abs)
    room = {d: tight(d) for d in ways}
    good = [d for d in ways if room[d] >= need - 0.005] or [max(ways, key=lambda d: room[d] - 0.001 * abs(d))]
    d = good[0]
    more = d + (5 if d > 0 else -5)
    if d and room.get(more, 0) >= room[d]:            # a little more room on the same side
        d = more
    return math.radians(d)


def route(w, a, b):
    """The points to go through from a to b, b the last: straight where its body has room, else round the walls and
    well off them. None when there is no way."""
    near = [q for q in w if min(a[0], b[0]) - 1.5 < q[0] < max(a[0], b[0]) + 1.5 and min(a[1], b[1]) - 1.5 < q[1] < max(a[1], b[1]) + 1.5]
    if not near:
        return [b]
    seen = {}

    def room(c):
        if c not in seen:
            seen[c] = _room(near, a[0] + c[0] * CELL, a[1] + c[1] * CELL)
        return seen[c]

    def clear(p, q):
        n = max(1, int(math.hypot(q[0] - p[0], q[1] - p[1]) / 0.03))
        r = [_room(near, p[0] + (q[0] - p[0]) * i / n, p[1] + (q[1] - p[1]) * i / n) for i in range(n + 1)]
        # it may stand close to a wall now: enough that the way leads off it
        return all(v >= BODY + 0.03 or (i * 0.03 < 0.15 and v >= r[0] - 0.005) for i, v in enumerate(r))
    if clear(a, b):
        return [b]
    goal = (round((b[0] - a[0]) / CELL), round((b[1] - a[1]) / CELL))
    lim = [(min(0, goal[i]) - 25, max(0, goal[i]) + 25) for i in (0, 1)]
    dist, prev, q = {(0, 0): 0.0}, {}, [(0.0, (0, 0))]
    while q:
        d, c = heapq.heappop(q)
        if c == goal:
            break
        if d > dist[c]:
            continue
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            n = (c[0] + dx, c[1] + dy)
            if not all(lim[i][0] <= n[i] <= lim[i][1] for i in (0, 1)):
                continue
            r = room(n)
            if r < BODY - 0.02 and r < room(c):       # through a wall's margin only on the way out of it
                continue
            nd = d + math.hypot(dx, dy) * (1 + 40 * max(0.0, BODY + 0.10 - r))
            if nd < dist.get(n, 1e9):
                dist[n], prev[n] = nd, c
                heapq.heappush(q, (nd, n))
    if goal not in prev:
        return None
    path = [goal]
    while path[-1] != (0, 0):
        path.append(prev[path[-1]])
    pts = [(a[0] + x * CELL, a[1] + y * CELL) for x, y in reversed(path)]
    pts[-1] = b
    out, i = [], 0
    while i < len(pts) - 1:
        j = next((k for k in range(len(pts) - 1, i + 1, -1) if clear(pts[i], pts[k])), i + 1)
        out.append(pts[j])
        i = j
    return [p for k, p in enumerate(out) if k == len(out) - 1 or math.hypot(p[0] - a[0], p[1] - a[1]) > 0.08]


def _ang(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def _vac():
    from core import vacuum
    return vacuum


def carry(dock, before, after):
    """The frame jumped while the robot stood still (a relocation): its pose was `before`, is `after` -> the dock's
    pose in the new frame."""
    turn = after[2] - before[2]
    dx, dy = dock[0] - before[0], dock[1] - before[1]
    c, s = math.cos(turn), math.sin(turn)
    return after[0] + c * dx - s * dy, after[1] + s * dx + c * dy, _ang(dock[2] + turn)


def dock_pose(text=None):
    """(x, y, yaw) of the robot standing on its dock, in the frame its lidar pose is in now; None without ssh."""
    out = text if text is not None else vacvoice.ssh(
        f"echo $(( $(date +%s) - $(stat -c %Y {R}/ChargerPos.data) )); cut -d' ' -f1 /proc/uptime; "
        f"tr '\\n' ' ' < {R}/ChargerPos.data; echo; "
        "awk '$2==\"estimate\"{e=$0} $2==\"relocate\"{p=e} $2==\"relocate_result\"{print p; print}' /run/shm/SLAM_fprintf.log",
        timeout=15)
    try:
        lines = [ln for ln in (out or "").split("\n") if ln.strip()]
        left = float(lines[1]) - float(lines[0])                # when it left the dock, on the log's clock
        v = dict(re.findall(r"(x|y|angle)\s*=\s*(-?[\d.]+)", lines[2]))
        yaw = float(v["angle"])
        d = (float(v["x"]) / 1000 + BEHIND * math.cos(yaw), float(v["y"]) / 1000 + BEHIND * math.sin(yaw), yaw)
        was = None
        for f in (ln.split() for ln in lines[3:]):
            if f[1] == "estimate":
                was = f
            elif was and float(f[0]) > left + 1 and f[2] == "1":
                d = carry(d, tuple(map(float, was[2:5])), tuple(map(float, f[3:6])))
        return d
    except (ValueError, IndexError, KeyError):
        return None


class Live:
    """The robot's logs as they are written: its lidar pose (every 0.2 s), the dock's contact, its brakes off."""

    def __init__(self):
        self.p, self.at, self.contact, self.unlocked, self.proc = None, 0.0, None, False, None
        self.jump = None                # called with (pose before, after) when it relocates on the way
        cmd = vacvoice.ssh_cmd("tail -q -n 0 -F /run/shm/SLAM_fprintf.log /run/shm/EVENTTASK_normal.log | "
                               "grep -a --line-buffered -E ' estimate | relocate_result 1 | lock| unlock|Listener push event.*Mcu_Dock(Dis)?[Cc]onnected'")
        if not cmd:
            return
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for ln in self.proc.stdout:
            f = ln.split()
            if "Mcu_Dock" in ln:
                self.contact = "DockConnected" in ln
            elif len(f) > 4 and f[1] == "estimate":
                try:
                    self.p, self.at = (float(f[2]), float(f[3]), float(f[4])), time.time()
                except ValueError:
                    pass
            elif len(f) > 5 and f[1] == "relocate_result":
                new = tuple(map(float, f[3:6]))
                if self.p and self.jump:
                    self.jump(self.p, new)
                self.p, self.at = new, time.time()
            elif len(f) == 2 and f[1] in ("lock", "unlock"):
                self.unlocked = f[1] == "unlock"

    def close(self):
        if self.proc:
            self.proc.kill()


class Drive:
    """The moves, each checked by the lidar pose; `stop()` true = somebody else took the robot over."""

    def __init__(self, live, put, dock, stop=lambda: False):
        self.live, self.put, self.dock, self.stop = live, put, dock, stop
        self.walls, self.bumps = [], []     # [(x, y)]: of its map; of what it ran into
        live.jump = self._jump

    def _jump(self, before, after):
        self.dock = carry(self.dock, before, after)
        self.walls, self.bumps = ([carry((x, y, 0.0), before, after)[:2] for x, y in q] for q in (self.walls, self.bumps))
        log(f"vacuum dock: it relocated on the way, the dock carried to {self.dock[0]:.2f},{self.dock[1]:.2f}")

    def move(self, v, turn=0.0):
        """v: -1..1 forward; turn: rad/s, left (the pose's yaw up) positive."""
        self.put({"action": "move", "vector": {"velocity": v, "angle": -math.degrees(turn)}})

    def halt(self):
        self.move(0)
        time.sleep(0.5)

    def rel(self, lead=0.0):
        """The robot seen from the dock: (m in front of its place on it, m to the left, rad off its heading); `lead`:
        along a line that much (rad) off the dock's heading."""
        (x, y, yaw), (dx, dy, dyaw) = self.live.p, self.dock
        dyaw += lead
        c, s = math.cos(dyaw), math.sin(dyaw)
        return (x - dx) * c + (y - dy) * s, -(x - dx) * s + (y - dy) * c, _ang(yaw - dyaw)

    def turn_to(self, yaw, close=0.05, limit=9.0):
        end = time.time() + limit
        while time.time() < end and not self.stop():
            err = _ang(yaw - self.live.p[2])
            if abs(err) < close:
                self.halt()
                if abs(_ang(yaw - self.live.p[2])) < close * 1.6:      # it coasts a little
                    return True
                continue
            self.move(0, math.copysign(max(0.25, min(1.2, 1.6 * abs(err))), err))
            time.sleep(0.15)
        self.halt()
        return False

    def straight(self, x, y, dist=None, back=False, limit=10.0):
        """Towards (x, y), steering; `dist`: no further than that. -> True when there, False when it gets nowhere."""
        end, p0, prog = time.time() + limit, self.live.p, []
        while time.time() < end and not self.stop():
            p = self.live.p
            d, gone = math.hypot(x - p[0], y - p[1]), math.hypot(p[0] - p0[0], p[1] - p0[1])
            if d < 0.04 or (dist and gone >= dist):
                self.halt()
                return True
            err = _ang(math.atan2(y - p[1], x - p[0]) + (math.pi if back else 0) - p[2])
            if abs(err) > 1.2:                                  # went past it
                self.halt()
                return d < 0.08
            self.move((-1 if back else 1) * (0.5 if d > 0.15 else 0.3), max(-0.8, min(0.8, 2 * err)))
            time.sleep(0.15)
            prog = [q for q in prog if time.time() - q[0] < 1.2] + [(time.time(), gone)]
            if time.time() - prog[0][0] > 0.9 and prog[-1][1] - prog[0][1] < 0.02:
                break                                               # no pushing on
        self.halt()
        return False

    def bump(self, back=False):
        """It ran into something: the edge of its body there goes on the map."""
        x, y, yaw = self.live.p
        for deg in (-30, -15, 0, 15, 30):
            a = yaw + math.radians(deg) + (math.pi if back else 0)
            self.bumps.append((x + BODY * math.cos(a), y + BODY * math.sin(a)))

    def around(self):
        """What a route keeps off: the walls, what it ran into, the dock's own body (never driven over from aside)."""
        x, y, yaw = self.dock
        c, s = math.cos(yaw), math.sin(yaw)
        return self.walls + self.bumps + [(x + a * c - b * s, y + a * s + b * c) for a in (0.0, -0.08, -0.16) for b in (-0.07, 0.0, 0.07)]

    def go(self, x, y):
        """To (x, y) by a route off the walls; run into something: 12 cm back and a new route round it."""
        hit = 0
        while hit <= BUMPS and not self.stop():
            p = self.live.p
            if math.hypot(x - p[0], y - p[1]) < 0.05:
                return True
            legs = route(self.around(), p[:2], (x, y))
            if not legs:
                log("vacuum dock: no way there round what it knows of")
                return False
            for qx, qy in legs:
                p = self.live.p
                d, to = math.hypot(qx - p[0], qy - p[1]), math.atan2(qy - p[1], qx - p[0])
                if d < 0.05:
                    continue
                back = d < 0.35 and abs(_ang(to - p[2])) > math.pi / 2      # a short way behind it: no turning round
                self.turn_to(_ang(to + (math.pi if back else 0)), close=0.1)
                if self.straight(qx, qy, back=back):
                    continue
                if self.stop():
                    return False
                hit += 1
                self.bump(back)
                p = self.live.p
                a = p[2] + (0 if back else math.pi)                         # away from what stopped it
                self.straight(p[0] + 0.12 * math.cos(a), p[1] + 0.12 * math.sin(a), back=not back, limit=3)
                log(f"vacuum dock: ran into something ({hit}), a new way round it")
                break
        return math.hypot(x - self.live.p[0], y - self.live.p[1]) < 0.08

    def back_in(self, limit=14.0, lead=0.0):
        """Tail first up to the dock's back along the line `lead` off its heading, turned to the dock's own heading over
        the last 10 cm, the sideways error steered out on the way. -> True when it stands in the
        dock's place by its pose. The contacts say nothing while its motors are on: see by_hand."""
        end, prog = time.time() + limit, []
        while time.time() < end and not self.stop():
            ahead, left, off = self.rel(lead)
            if ahead < -0.04:                                   # the contacts answered at -2.6 .. -2.4 cm
                break
            if ahead < 0.10:
                off = _ang(off + lead)
            want = max(-0.25, min(0.25, 2.0 * left)) if ahead > 0.08 else 0.0
            self.move(-0.4 if ahead > 0.12 else -0.3, max(-0.7, min(0.7, 2.5 * _ang(want - off))))
            time.sleep(0.12)
            prog = [q for q in prog if time.time() - q[0] < 1.2] + [(time.time(), ahead)]
            if time.time() - prog[0][0] > 0.9 and prog[0][1] - prog[-1][1] < 0.01:
                if ahead > 0.08:                                # not the dock yet: a corner
                    self.bump(back=True)
                break                                           # pushes against the dock, or against something else
        self.move(0)
        ahead, left, off = self.rel()
        return ahead < 0.05 and abs(left) < 0.05 and abs(off) < 0.25


def way_in(dr, k):
    """The angle of the k-th way in: the line with room, then a wider one, then the dock's own heading (its map may be
    wrong there); what it ran into meanwhile counts."""
    best = lead(dr.walls + dr.bumps, dr.dock)
    return best + math.copysign(math.radians(10), best) * (k % 3 == 2) if best and k % 3 else 0.0


def _take(dr):
    """Manual control: its lidar starts ~3 s later, the wheels are let go after ~6 s."""
    live = dr.live
    live.unlocked = False
    dr.put({"action": "enable"})
    t0 = time.time()
    while time.time() - t0 < 15 and not (live.unlocked and live.p and live.at > t0):
        dr.move(0)
        time.sleep(0.4)
    return bool(live.p) and live.unlocked


def open_place(w, dock):
    """[(x, y)] in the open in front of the dock, on the side away from the corner by it, the best first: from there
    it sees the dock and parks itself."""
    x, y, yaw = dock
    side = lead(w, dock)
    out = []
    for far, deg in ((0.9, 45), (0.9, 30), (0.7, 45), (0.7, 30), (0.9, 0), (0.7, 0)):
        a = yaw + math.copysign(math.radians(deg), side) * (1 if side else 0)
        q = (x + far * math.cos(a), y + far * math.sin(a))
        if _room(w, *q) >= BODY + 0.10 and q not in out:
            out.append(q)
    return out


def round_corner(t0):
    """On its way home from the corner's side: first to the open place in front of the dock, from there it parks itself
    (2026-12-30, the user: «проезд до коридора и только потом паркинг, долбим и без толку»; from the hall it came along
    the wardrobe, stopped 18 cm short, turned for half a minute and gave up). By its own navigation, whoever sent it
    home. `t0`: a person's command after it ends this. -> True when it has been sent home from there."""
    from core import vacrescue, vacslip
    v = _vac()
    mine = lambda: vacrescue._job["cmd_at"] <= t0
    if v.chain_busy():                          # the next room is about to be sent from where it is
        return False
    if (v.state().get("battery") or 0) < 30:    # home to charge in the middle of a run: it goes on after it by itself
        return False
    d, p = dock_pose(), vacslip.poses()
    if not d or not p:
        return False
    dx, dy = p[0][0] - d[0], p[0][1] - d[1]
    ahead, aside = dx * math.cos(d[2]) + dy * math.sin(d[2]), dy * math.cos(d[2]) - dx * math.sin(d[2])
    if math.hypot(ahead, aside) < 0.6:          # parking already: the rescue is for that
        return False
    w = walls()
    side = lead(w, d) if w else 0
    if not side or aside * side > 0 and abs(aside) > 0.3:       # no corner, or it comes from the open side anyway
        return False
    q = next(iter(open_place(w, d)), None)
    if not q or not mine():
        return False
    before, vacrescue.HOLD[0] = vacrescue.HOLD[0], object()     # the minute's watch: this is no end of a run
    hold = vacrescue.HOLD[0]
    try:
        if v._pause_then("returning") not in ("paused", "idle"):        # on the dock by now, or an error
            return False
        if not mine():
            return False
        try:
            v._call("/capabilities/GoToLocationCapability", {"action": "goto", "coordinates": {
                "x": round(2560 + 100 * q[0]), "y": round(2560 - 100 * q[1])}})
            t, went = time.time(), False
            while time.time() - t < 90 and mine():
                time.sleep(1.5)
                st = vacslip._status()
                went = went or st == "moving"
                if st not in ("moving", None) and (went or time.time() - t > 8):
                    break
        except Exception as e:
            log(f"vacuum dock: round the corner: {e}")
        if not mine():
            return False
        p = vacslip.poses()
        log("vacuum dock: home round the corner: " + (f"{math.hypot(p[0][0] - q[0], p[0][1] - q[1]) * 100:.0f} cm from the open place" if p else "its place not told"))
        v.send_home()
        return True
    finally:
        if vacrescue.HOLD[0] is hold:
            vacrescue.HOLD[0] = before


def out_of_corner(stop=lambda: False, limit=90):
    """Stuck by the dock's corner: out into the open by hand, no more - «home» from there it does itself (2026-12-26,
    the user: «завести его в коридор немного и отпустить дальше самому парковаться»). -> True when it stands there;
    False also when its map is off the room: «home» on such a map stops short of the dock, by_hand is for that."""
    from core import vacslip
    until, asked_off = time.time() + limit, stop
    stop = lambda: asked_off() or time.time() > until
    d, w = dock_pose(), walls()
    if not d or not w:
        return False
    vacslip._st["busy"] = True
    live = Live()
    dr = Drive(live, vacslip._put, d, stop)
    dr.walls = w
    try:
        vacslip._put({"action": "disable"})
        time.sleep(2)
        if not _take(dr):
            log("vacuum dock: manual control did not start")
            return False
        a, l, _ = dr.rel()
        if math.hypot(a, l) > 2.5:
            return False
        for q in open_place(dr.walls, dr.dock):
            if dr.go(*q):
                log(f"vacuum dock: out of the corner, from {a * 100:.0f} cm in front, {l * 100:+.0f} cm aside to "
                    "{:.0f}, {:+.0f}".format(*(v * 100 for v in dr.rel()[:2])))
                return True
            if stop():
                break
        log("vacuum dock: not out of the corner")
        return False
    finally:
        vacslip._put({"action": "disable"})
        live.close()
        vacslip._st["busy"] = False


def by_hand(stop=lambda: False, ways=WAYS, limit=300):
    """Put it on the dock from where it stands near it, `limit` s at most. -> True on the dock.
    Whether it touches the contacts it tells only once its wheels are locked (2026-12-19: seven times in place to
    2 mm, no word of it, and driven out again): so after each way in manual control is let go, and taken again for
    the next way when the dock did not answer."""
    from core import vacslip
    until, asked_off = time.time() + limit, stop
    stop = lambda: asked_off() or time.time() > until
    v = _vac()

    def docked():
        try:
            return v.state().get("status") == "docked"
        except Exception:
            return False
    if docked():
        return True
    d = dock_pose()
    if not d:
        log("vacuum dock: the dock's place is not known")
        return False
    vacslip._st["busy"] = True          # a deploy waits (vacuum.busy), no way out of a slip starts over it
    live = Live()
    dr = Drive(live, vacslip._put, d, stop)

    def let_go():
        """-> True when the dock answered."""
        live.contact = None
        vacslip._put({"action": "disable"})
        t0 = time.time()
        while time.time() - t0 < 6:
            time.sleep(0.5)
            if live.contact or docked():
                return True
            if live.contact is False and time.time() - t0 > 2:
                return False
        return False
    try:
        time.sleep(1)
        vacslip._put({"action": "disable"})
        time.sleep(1)
        for k, (far, aside) in enumerate(ways, 1):
            if stop():
                return False
            if not _take(dr):
                log("vacuum dock: manual control did not start")
                return False
            if k == 1:
                a, l, o = dr.rel()
                log(f"vacuum dock: by hand from {a * 100:.0f} cm in front, {l * 100:+.0f} cm aside, {math.degrees(o):+.0f}°")
                if math.hypot(a, l) > 2.5:
                    log("vacuum dock: too far to drive it by hand")
                    return False
                dr.walls = walls()
            side = way_in(dr, k)
            if side:
                far = max(far, 0.6)             # past the corner first, then in
                log(f"vacuum dock: in from {math.degrees(side):+.0f}° off its heading, past the corner")
            x, y, yaw = dr.dock
            yaw += side
            goal = (x + far * math.cos(yaw) - aside * math.sin(yaw), y + far * math.sin(yaw) + aside * math.cos(yaw))
            there = dr.go(*goal)
            before = None
            if there:
                dr.turn_to(_ang(dr.dock[2] + side))
                before = dr.rel(side)
            seated = there and dr.back_in(lead=side)
            a, l, o = dr.rel()
            hit = seated and let_go()
            log(f"vacuum dock: way {k} ({far * 100:.0f} cm, {aside * 100:+.0f}): " + (
                f"lined up {before[1] * 100:+.1f} cm {math.degrees(before[2]):+.0f}°, " if before else "not reached, ")
                + f"{'on the contacts' if hit else 'in place, no contact' if seated else 'not in place'} at {a * 100:.1f} cm, {l * 100:+.1f} cm, {math.degrees(o):+.0f}°")
            if hit:
                break
        else:
            return False
    finally:
        vacslip._put({"action": "disable"})
        live.close()
        vacslip._st["busy"] = False
    for act in (None, "home"):          # on the contacts, yet its own state may still say «paused»
        if act:
            v._call(v.BASIC, {"action": act})
        t0 = time.time()
        while time.time() - t0 < (12 if not act else 25):
            if docked():
                return True
            time.sleep(1.5)
    return False

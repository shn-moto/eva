"""The robot vacuum put onto its dock by hand (Valetudo's manual control), without its own navigation.

Why (2026-12-19): on the first start after a boot the robot looks for itself on its map and may take a place 30-40 cm
and 7-12 degrees off (core/vacmapbak.py relocation). From then on its map is turned against the room: «home» plans
round walls that are not there, stops ~25 cm in front of the dock, turns on the spot for half a minute and gives up
(«back_dock_nearby»); sent home again it does exactly the same. Its own moves stay right relative to each other, and
it writes where the dock is in that same turned frame as it leaves it (ChargerPos.data) - so the dock's place is known
to a centimetre in the frame the lidar pose is given in, whatever the map says.

The robot stands on the dock tail in: the contacts are behind, the heading on the dock points into the room. So:
to a point in front of the dock, turn to the dock's heading, back in with the sideways error steered out, stop on the
contact. A leg that gets nowhere (a wardrobe's corner, a chair): back off and round it at other angles; a miss: out
again and in from another distance / a little to the side (WAYS)."""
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
ROUND = (50, -50, 85, -85, 125, -125)          # degrees off the way to the point, tried when a leg gets nowhere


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
        cmd = vacvoice.ssh_cmd("tail -q -n 0 -f /run/shm/SLAM_fprintf.log /run/shm/EVENTTASK_normal.log | "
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
        live.jump = self._jump

    def _jump(self, before, after):
        self.dock = carry(self.dock, before, after)
        log(f"vacuum dock: it relocated on the way, the dock carried to {self.dock[0]:.2f},{self.dock[1]:.2f}")

    def move(self, v, turn=0.0):
        """v: -1..1 forward; turn: rad/s, left (the pose's yaw up) positive."""
        self.put({"action": "move", "vector": {"velocity": v, "angle": -math.degrees(turn)}})

    def halt(self):
        self.move(0)
        time.sleep(0.5)

    def rel(self):
        """The robot seen from the dock: (m in front of its place on it, m to the left, rad off its heading)."""
        (x, y, yaw), (dx, dy, dyaw) = self.live.p, self.dock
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
            prog = [q for q in prog if time.time() - q[0] < 2.0] + [(time.time(), gone)]
            if time.time() - prog[0][0] > 1.6 and prog[-1][1] - prog[0][1] < 0.03:
                break
        self.halt()
        return False

    def go(self, x, y, legs=8):
        """To (x, y), round what is in the way: a leg that gets nowhere - 10 cm back, then 25 cm at another angle."""
        tried = 0
        for _ in range(legs):
            if self.stop():
                return False
            p = self.live.p
            d, to = math.hypot(x - p[0], y - p[1]), math.atan2(y - p[1], x - p[0])
            if d < 0.05:
                return True
            back = d < 0.35 and abs(_ang(to - p[2])) > math.pi / 2          # a short way behind it: no turning round
            self.turn_to(_ang(to + (math.pi if back else 0)), close=0.1)
            if self.straight(x, y, back=back):
                continue
            if tried >= len(ROUND):
                return False
            p, side = self.live.p, ROUND[tried]
            tried += 1
            a = p[2] + (0 if back else math.pi)                              # away from what stopped it
            self.straight(p[0] + 0.1 * math.cos(a), p[1] + 0.1 * math.sin(a), back=not back, limit=3)
            h = to + math.radians(side)
            self.turn_to(_ang(h), close=0.15)
            p = self.live.p
            ok = self.straight(p[0] + 0.25 * math.cos(h), p[1] + 0.25 * math.sin(h), limit=5)
            log(f"vacuum dock: something in the way, round it at {side:+d}°: {'out' if ok else 'no'}")
        return math.hypot(x - self.live.p[0], y - self.live.p[1]) < 0.08

    def back_in(self, limit=14.0):
        """Tail first up to the dock's back, the sideways error steered out on the way. -> True when it stands in the
        dock's place by its pose. The contacts say nothing while its motors are on: see by_hand."""
        end, prog = time.time() + limit, []
        while time.time() < end and not self.stop():
            ahead, left, off = self.rel()
            if ahead < -0.06:
                break
            want = max(-0.25, min(0.25, 2.0 * left)) if ahead > 0.08 else 0.0
            self.move(-0.4 if ahead > 0.12 else -0.3, max(-0.7, min(0.7, 2.5 * _ang(want - off))))
            time.sleep(0.12)
            prog = [q for q in prog if time.time() - q[0] < 1.6] + [(time.time(), ahead)]
            if time.time() - prog[0][0] > 1.3 and prog[0][1] - prog[-1][1] < 0.01:
                break                                           # pushes against the dock, or against something else
        self.move(0)
        ahead, left, off = self.rel()
        return ahead < 0.05 and abs(left) < 0.05 and abs(off) < 0.25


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

    def take():
        """Manual control: its lidar starts ~3 s later, the wheels are let go after ~6 s."""
        live.unlocked = False
        vacslip._put({"action": "enable"})
        t0 = time.time()
        while time.time() - t0 < 15 and not (live.unlocked and live.p and live.at > t0):
            dr.move(0)
            time.sleep(0.4)
        return bool(live.p) and live.unlocked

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
            if not take():
                log("vacuum dock: manual control did not start")
                return False
            if k == 1:
                a, l, o = dr.rel()
                log(f"vacuum dock: by hand from {a * 100:.0f} cm in front, {l * 100:+.0f} cm aside, {math.degrees(o):+.0f}°")
                if math.hypot(a, l) > 2.5:
                    log("vacuum dock: too far to drive it by hand")
                    return False
            x, y, yaw = dr.dock
            there = dr.go(x + far * math.cos(yaw) - aside * math.sin(yaw), y + far * math.sin(yaw) + aside * math.cos(yaw))
            before = None
            if there:
                dr.turn_to(dr.dock[2])
                before = dr.rel()
            seated = there and dr.back_in()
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

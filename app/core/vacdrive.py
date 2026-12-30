"""The robot vacuum driven by hand from the admin page, seen from its own place (user, 2026-12-29: «режим от первого
лица на основании его положения в плане дома, и накладывать картинку лидара»).

Its player writes every lidar scan into PLAYER_fprintf.log: 360 rays, 5 a second (range m, bearing rad off its
heading, intensity; 32768 = no return), the lidar 10 cm behind its middle. Laid on its own map by its SLAM pose,
94 % of the rays fell within 6 cm of a wall (20 s of a clean, 2026-12-29). Both go to the page in plan metres.

Driving = Valetudo's manual control, repeated every 0.15 s while a button is held:
  - no word from the page for 0.6 s - it stands still; for GONE s - it is let go and sent home;
  - `guard`: the scan slows it down before an obstacle and stops it 3 cm off (what is lower or higher than the
    lidar's plane it does not see: a threshold, a carpet, a table's top);
  - a command to the robot from anybody else ends it.
One driver at a time.

Watching (user, 2026-12-29: «когда он просто убирает, можно включать вид от первого лица»): the same picture, nothing
sent to the robot; all who watch share one stream, it ends WATCH s after the last look.
"""
import math
import secrets
import subprocess
import threading
import time

import numpy as np

from core import vacmap, vacsee, vacvoice
from core.util import log

BODY = 0.175            # m, its radius
LDS_X = -0.10           # m, the lidar from its middle (Nav.cfg LDS x)
GRAZE = 0.15            # m aside: past this a thing is only brushed, the round body slides off it
SPEED = 0.3             # m/s at velocity 1
WATCH = 15              # s without a look: the watching ends
GONE = 60               # s without the page: home
# -F: the robot starts a new log file every few minutes, -f stays with the old one and goes blind (live, 2026-12-29)
CMD = ("tail -q -n 0 -F /run/shm/SLAM_fprintf.log /run/shm/PLAYER_fprintf.log | "
       "grep -a --line-buffered -E ' estimate | laser |relocate_result 1| unlock'")

_lock = threading.Lock()
_new = threading.Condition()
_s = None               # the session: a dict, or None
_w = None               # the watching one


def _vac():
    from core import vacuum
    return vacuum


def _fresh(al):
    return {"sid": secrets.token_hex(6), "on": True, "al": al, "t0": time.time(), "seen": time.time(), "cmd": (0.0, 0.0),
            "cmd_at": 0.0, "guard": True, "poses": [], "scan": None, "scan_at": 0.0, "n": 0, "ready": False,
            "held": False, "proc": None, "why": "", "wait": [], "pts": None, "pose": None}


# ---- what it sees ----

def feed(s, ln):
    """One line of its logs into the session."""
    f = ln.split()
    try:
        if len(f) == 5 and f[1] == "estimate":
            s["poses"] = s["poses"][-15:] + [(float(f[0]), float(f[2]), float(f[3]), float(f[4]))]
            _settle(s)
        elif len(f) == 6 and f[1] == "relocate_result":
            s["poses"] = [(float(f[0]), float(f[3]), float(f[4]), float(f[5]))]
        elif len(f) == 2 and f[1] == "unlock":
            s["ready"] = True
        elif len(f) == 1090 and f[3] == "laser":
            v = [float(q) for q in f[10:]]
            pts = [(LDS_X + v[i] * math.cos(v[i + 1]), v[i] * math.sin(v[i + 1]))
                   for i in range(0, len(v), 3) if 0.13 < v[i] < 5.9 and v[i + 2] != 32768]
            s["scan"], s["scan_at"] = pts, time.time()      # the guard's: at once
            s["wait"] = s["wait"][-7:] + [(float(f[0]), pts, time.time())]
            _settle(s)
    except ValueError:                              # two logs in one stream: now and then a torn line
        pass


def _settle(s):
    """The scans whose pose is known now -> onto the grid and to the page. A scan comes ~0.1 s before the pose of its
    moment; laid at the pose before it, it was 11 degrees off in a turn, 16 at most - the picture a mess (the user's drive
    of 2026-12-29, measured 12-30). No pose for 0.7 s (it stands): shown at the last one, not put into the grid."""
    while s["wait"] and s["poses"]:
        t, pts, came = s["wait"][0]
        known = s["poses"][-1][0] >= t >= s["poses"][0][0]
        if not known and time.time() - came < 0.7 and t > s["poses"][-1][0]:
            return
        s["wait"].pop(0)
        p = pose_at(s["poses"], t)
        if known:
            q = vacsee.SEEN.add(p, pts)
        else:
            q = p
        c, si = math.cos(q[2]), math.sin(q[2])
        plan = to_plan(s["al"], [(q[0] + x * c - y * si, q[1] + x * si + y * c) for x, y in pts])
        with _new:
            s["pts"], s["pose"] = [[round(x, 3), round(y, 3)] for x, y in plan], q
            s["n"] += 1
            _new.notify_all()


def _read(s):
    for ln in s["proc"].stdout:
        if not s["on"]:
            break
        feed(s, ln)


def pose_at(poses, t):
    """The pose at the log's time t: between the two around it, or the nearest."""
    if not poses:
        return None
    for a, b in zip(poses, poses[1:]):
        if a[0] <= t <= b[0] and b[0] > a[0]:
            k = (t - a[0]) / (b[0] - a[0])
            turn = (b[3] - a[3] + math.pi) % (2 * math.pi) - math.pi
            return a[1] + k * (b[1] - a[1]), a[2] + k * (b[2] - a[2]), a[3] + k * turn
    return min(poses, key=lambda p: abs(p[0] - t))[1:]


def to_plan(al, pts):
    """Metres in the frame of its lidar pose -> plan metres."""
    return vacmap.inverse(al, [(2560 + 100 * x, 2560 - 100 * y) for x, y in pts]).tolist() if pts else []


def _place(al, p):
    (x, y), (hx, hy) = to_plan(al, [p[:2], (p[0] + math.cos(p[2]), p[1] + math.sin(p[2]))])
    n = math.hypot(hx - x, hy - y) or 1.0
    return [round(x, 3), round(y, 3), round((hx - x) / n, 4), round((hy - y) / n, 4)]


def free_way(pts, back=False):
    """How far its body runs straight before it touches a point of the scan, m."""
    best = 9.0
    for x, y in pts or []:
        if back:
            x = -x
        if x <= 0 or abs(y) >= GRAZE:               # behind it, beside it
            continue
        # touching it already: only what is straight ahead stops it. The wardrobe by the dock stands right at its
        # side - it could never have left the dock (simulated, 2026-12-29)
        if math.hypot(x, y) < BODY + 0.01 and abs(y) > 0.10:
            continue
        best = min(best, x - math.sqrt(BODY * BODY - y * y))
    return max(0.0, best)


def guarded(v, pts, age):
    """The speed the scan allows. ~0.5 s go by from a wall seen to the wheels stopped."""
    if not v:
        return 0.0
    if pts is None or age > 1.0:                    # blind: a crawl
        return math.copysign(min(abs(v), 0.25), v)
    free = free_way(pts, back=v < 0) - 0.03
    if free <= 0:
        return 0.0
    return math.copysign(min(abs(v), max(0.15, free / (SPEED * 0.6))), v)


# ---- driving ----

def _drive(s):
    from core import vacrescue, vacslip
    last, sent_at = None, 0.0
    try:
        while s["on"]:
            now = time.time()
            if vacrescue._job["cmd_at"] > s["t0"]:
                s["why"] = "роботу пришла другая команда"
                break
            if now - s["seen"] > GONE:
                s.update(why="страница закрыта, отправила его домой", home=True)
                break
            if not s["ready"] and now - s["t0"] > 12 and s["poses"]:
                s["ready"] = True                   # its wheels were free already: no line about it
            v, w = s["cmd"] if now - s["cmd_at"] < 0.6 else (0.0, 0.0)
            want = v
            if s["guard"]:
                v = guarded(v, s["scan"], now - s["scan_at"])
            s["held"] = abs(v) < abs(want) - 0.01
            # standing: a zero now and then keeps its lidar turning (vacslip._pose, 2026-12-07)
            if v or w or last != (0.0, 0.0) or now - sent_at > 0.5:
                vacslip._put({"action": "move", "vector": {"velocity": round(v, 2), "angle": round(-math.degrees(w))}})
                last, sent_at = (v, w), now
            time.sleep(0.15)
    except Exception as e:
        s["why"] = f"сбой: {e}"
        log(f"vacuum drive: {e}")
    finally:
        _end(s)


def _end(s):
    """Stopped, let go, home if asked."""
    global _s
    from core import vacslip
    s["on"] = False
    for a in ({"action": "move", "vector": {"velocity": 0, "angle": 0}}, {"action": "disable"}):
        try:
            vacslip._put(a)
        except Exception as e:
            log(f"vacuum drive: {e}")
    if s["proc"]:
        s["proc"].kill()
    vacslip._st["busy"] = False
    log(f"vacuum drive: over after {time.time() - s['t0']:.0f} s" + (f" ({s['why']})" if s["why"] else "") + (", home" if s.get("home") else ""))
    if s.get("home"):
        time.sleep(2)
        try:
            _vac().send_home()
        except Exception as e:
            log(f"vacuum drive: home: {e}")
    with _new:
        _new.notify_all()
    with _lock:
        if _s is s:
            _s = None


def watch():
    """-> (session id, None) or (None, why not). Only reads the robot's logs."""
    global _w
    with _lock:
        if _w and _w["on"]:
            _w["seen"] = time.time()
            return _w["sid"], None
        al, cmd = _vac().align(), vacvoice.ssh_cmd(CMD)
        if not al:
            return None, "Его карта не совмещена с планом."
        if not cmd:
            return None, "Нет доступа к логам робота, лидар не увидеть."
        s = _w = _fresh(al)
        vacsee.SEEN.start()
        s["ready"] = True
        s["proc"] = _popen(cmd)

    def run():
        while s["on"] and time.time() - s["seen"] < WATCH and s["proc"].poll() is None:
            time.sleep(1)
        if s["proc"].poll() is not None:
            s["why"] = "Связь с роботом прервалась."
        with _new:
            s["on"] = False
            _new.notify_all()
        s["proc"].kill()
    threading.Thread(target=_read, args=(s,), daemon=True, name="vacuum-eyes").start()
    threading.Thread(target=run, daemon=True, name="vacuum-watching").start()
    return s["sid"], None


def _popen(cmd):
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True, errors="replace")


def _by(sid):
    return next((s for s in (_s, _w) if s and s["sid"] == sid), None)


def start():
    """-> (session id, None) or (None, why not)."""
    global _s
    from core import vacrescue, vacslip
    v = _vac()
    with _lock:
        if _s and _s["on"] and time.time() - _s["seen"] > 4:        # the page was reloaded: the same session goes on
            _s["seen"] = time.time()
            return _s["sid"], None
        if _s:
            return None, "Им уже кто-то управляет."
        if v.busy():
            return None, "Робот сейчас занят: Ева перезагружает его или вытаскивает. Попробуй через пару минут."
        st = v.state().get("status")
        if st in ("cleaning", "returning", "moving"):
            return None, "Он сейчас едет сам. Сначала останови его."
        al = v.align()
        if not al:
            return None, "Его карта не совмещена с планом."
        cmd = vacvoice.ssh_cmd(CMD)
        if not cmd:
            return None, "Нет доступа к логам робота, лидар не увидеть."
        vacrescue.cancel()
        s = _fresh(al)
        s["proc"] = _popen(cmd)
        vacsee.SEEN.start()
        s["t0"] = time.time() + 0.01                # after cancel()'s own mark
        vacslip._st["busy"] = True                  # a deploy waits, no way out of a slip starts
        _s = s
    threading.Thread(target=_read, args=(s,), daemon=True, name="vacuum-eyes").start()
    vacslip._put({"action": "enable"})
    threading.Thread(target=_drive, args=(s,), daemon=True, name="vacuum-drive").start()
    log(f"vacuum drive: by hand from the page (was {st})")
    return s["sid"], None


def command(req):
    """POST /vacuum/drive -> (http code, answer)."""
    op = req.get("op")
    if op in ("on", "watch"):
        sid, why = start() if op == "on" else watch()
        return (200, {"sid": sid}) if sid else (409, {"detail": why})
    s = _s
    if not s or s["sid"] != req.get("sid"):
        return 410, {"detail": "Управление закончилось."}
    s["seen"] = time.time()
    if op == "move":
        v, w = (max(-1.0, min(1.0, float(req.get(k) or 0))) for k in ("v", "w"))
        s["guard"] = req.get("guard") is not False
        s["cmd"], s["cmd_at"] = (v, w * 1.2), time.time()
        return 200, {"held": s["held"]}
    if op == "off":
        s.update(home=bool(req.get("home")), on=False)
        return 200, {"ok": True}
    return 400, {"detail": "не понимаю"}


def look(sid, n, wait=1.0, grid=None):
    """GET /vacuum/drive: the scan after the n-th, waited for up to `wait` s -> (http code, answer). `grid`: the version
    of the put-together picture the page has; a second newer - the whole of it, [x cm, y cm, sure 3-10, ...] on the plan."""
    s = _by(sid)
    if not s:
        return 410, {"detail": "Управление закончилось."}
    s["seen"] = time.time()
    with _new:
        _new.wait_for(lambda: s["n"] > n or not s["on"], timeout=wait)
        pts, pose, k = s["pts"], s["pose"], s["n"]
    if not s["on"]:
        return 410, {"detail": s["why"] or "Управление закончилось."}
    if not pose and s["poses"]:
        pose = s["poses"][-1][1:]
    out = {"n": k, "ready": s["ready"] and bool(s["poses"]), "held": s["held"], "age": round(time.time() - s["scan_at"], 2) if s["scan"] else None,
           "pose": _place(s["al"], pose) if pose else None, "pts": pts if k > n else None}
    seen = vacsee.SEEN
    if grid is not None and not 0 <= seen.n - grid < 5:
        out["grid"] = seen.n
        xy, sure = seen.cells()
        if len(xy):
            cm = np.rint(np.asarray(to_plan(s["al"], xy.tolist())) * 100).astype(int)
            out["cells"] = np.c_[cm, np.rint(sure * 10).astype(int)].ravel().tolist()
        else:
            out["cells"] = []
    return 200, out

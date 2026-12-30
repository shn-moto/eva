"""The robot vacuum stuck away from its dock: Eva takes it over (user, 2026-12-07).

Stuck = it was going home and stopped off the dock saying it could not get there (its own sounds return_no /
return_yes / back_dock_nearby, read from its live event log), or it stopped with an error a new try may get it out
of (bumper, wheel blocked, stuck). Then every `vacuum.retry_every` s it says a new phrase and Eva sends it home again,
from the second try through a detour she picks on the home's plan: a waypoint on a route to the dock that keeps
away from where it got stuck before. Within `vacuum.near_dock` m of the dock «home» from where it stands does the same
thing each time (2026-12-19), so there (core/vacdock.py) Eva drives it out of the corner into the open and lets it park
itself, and the try after that puts it on the dock by hand (at once when its map is off the room). After `vacuum.retry_max` tries it says it gives up and Eva writes to the
profile's vacuum.notify in Telegram. Any command to the robot, or the robot docked or cleaning, ends it.

(2026-12-07: its first trip to the carpet - the carpet's dark border read as a cliff, it said "couldn't return"
and stood there until somebody came; a blocked door or a chair would end the same way.)

The private profile:

    "vacuum": {"name": "Пылесос",               what the family calls it (the Telegram line)
               "notify": "Иван",                who gets the Telegram line when it gives up
               "ssh": "root@192.168.0.40"}      the rooted robot, key /var/lib/eva/vacuum_key (0600)

Its phrases live on the robot: /mnt/data/voice/say/retry_N.wav, giveup_N.wav and /mnt/data/voice/say.sh, which
points findme.wav at one; Valetudo's Locate then plays it (the robot's player plays nothing from a shell).
Without ssh it neither speaks nor reads its log: only the error cases get the tries then."""
import heapq
import math
import random
import threading
import time

import numpy as np

from core import profile, vacmap, vacvoice
from core.util import log

EVERY = profile.tune("vacuum.retry_every", 180)        # s between tries
TRIES = profile.tune("vacuum.retry_max", 5)
ZONE_TRIES = profile.tune("vacuum.zone_retries", 3)      # zone_failed: sent again this many times
ZONE_WATCH = profile.tune("vacuum.zone_watch", 120)      # s past the first look to wait for its zone_failed
# its dock this far off the reference's at a start = lost. The false places were 31-42 cm off, the good starts within
# 7 cm; at 10 cm one of 11 cm and 9 degrees was paused and the robot rebooted for nothing (2026-12-29 20:43)
OFF_CM = profile.tune("vacuum.start_off_cm", 20)
# the angle alone tells little: every false place so far was 32-42 cm off as well, while it stands on the dock a few
# degrees askew after some dockings (2026-12-24 23:34: 2 cm and 7-8 degrees three times running - three good starts
# paused and the robot rebooted at night; two starts of 12-19 at 5 degrees cleaned with their map right on the plan)
OFF_DEG = profile.tune("vacuum.start_off_deg", 20)
START_TRIES = profile.tune("vacuum.start_tries", 6)        # misplaced starts in a row before it stays on the dock: by chance, 3 of 6 in a test
NEAR_DOCK = profile.tune("vacuum.near_dock", 2.0)          # m from the dock: the rescue drives it on by hand
# Roborock codes a new try can help with: bumper stuck, wheel blocked, stuck among obstacles; a lifted robot,
# a full bin or a wound brush need hands (error3, 9, 5...)
RETRY_ERRORS = {"2", "7", "8"}
GAVE_UP_SOUNDS = ("return_no.wav", "return_yes.wav", "back_dock_nearby.wav")
_job = {"thread": None, "cmd_at": 0.0, "armed": True}
_checking = threading.Lock()
HOLD = [False]          # a misplaced start is being done again: the rooms waiting (vacuum.chain) and a deploy wait too


def _tries(n):
    return f"{n} " + ("попытка" if n % 10 == 1 and n % 100 != 11 else "попытки" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "попыток")


def _vac():
    from core import vacuum
    return vacuum


def _ssh(cmd, timeout=12):
    """-> the command's output on the robot, or None (core/vacvoice.py: one kept connection for both)."""
    return vacvoice.ssh(cmd, timeout=timeout)


def _said(n):
    """-> its uptime, then the last `n` things it said, as its event log has them; None without ssh. With its sound off
    it writes no DoSpeaker line at all (2026-12-30: muted, it gave up at the dock's corner and nobody came), so the
    same is read from what it does: its way back ended off the dock, its last relocation failed, a zone it could not
    reach (incident 26; a zone done is 25, both seen muted on 2026-12-30)."""
    return _ssh("cut -d' ' -f1 /proc/uptime; { grep -a DoSpeaker /run/shm/EVENTTASK_normal.log | tail -n %d; "
                "awk '/Pop event.*RE_Nav_BackComplete/{b=$1} /State transit from .BackToDock. to .Standby./ && b && $1-b<500"
                "{l=$1} END{if(l) print l, \"muted /back_dock_nearby.wav\"}' /run/shm/EVENTTASK_normal.log; "
                "awk '/Report Incident to AppProxy: id=26,/{l=$1} END{if(l) print l, \"muted /zone_failed.wav\"}' /run/shm/EVENTTASK_normal.log; "
                "awk '$2==\"relocate_result\"{r=$3; t=$1} END{if(t && r!=1) printf \"%%d muted /relocate_failed.wav\\n\", t*1000}'"
                " /run/shm/SLAM_fprintf.log; }" % n)


def _said_gave_up(within=300):
    """Did the robot itself give up on its dock in the last `within` s? What it said last against its uptime (the
    log's first column is ms since boot)."""
    out = _said(3)
    if not out:
        return False
    lines = out.split("\n")
    try:
        up = float(lines[0]) * 1000
    except ValueError:
        return False
    for ln in lines[1:]:
        f = ln.split()
        if f and f[0].isdigit() and up - int(f[0]) < within * 1000 and any(s in ln for s in GAVE_UP_SOUNDS):
            return True
    return False


def _phrases():
    out = _ssh("ls /mnt/data/voice/say") or ""
    names = [n[:-4] for n in out.split() if n.endswith(".wav")]
    return [n for n in names if n.startswith("retry_")], [n for n in names if n.startswith("giveup_")]


def _speak(name):
    with vacvoice.LOCK:                     # not over a sentence of Eva's it plays as a speaker
        if name and _ssh(f"/mnt/data/voice/say.sh {name}") is not None:
            try:
                _vac()._call("/capabilities/LocateCapability", {"action": "locate"})
                time.sleep(5)               # the phrases are 3-5 s; its player has no queue
            except Exception as e:
                log(f"vacuum rescue: locate: {e}")


def _attrs():
    out = {}
    for a in _vac()._call("/state/attributes"):
        if a.get("__class") == "StatusStateAttribute":
            out["status"] = a.get("value")
            out["code"] = str((a.get("error") or {}).get("vendorErrorCode") or "")
    return out


# ---- a detour on the plan ----

def _grow(mask, n):
    g = mask.copy()
    for _ in range(n):
        h = g.copy()
        h[1:] |= g[:-1]; h[:-1] |= g[1:]; h[:, 1:] |= g[:, :-1]; h[:, :-1] |= g[:, 1:]
        g = h
    return g


def detour(home, al, robot_cm, dock_cm, avoid_cm, far=1.5):
    """A waypoint (robot cm) `far` m along the cheapest route from the robot to its dock on the plan, the route kept
    off the places in avoid_cm (where it stuck or turned back: 0.6 m round each costs as much as 6 m of floor).
    None when the plan has no route (the robot outside it, a bad fit)."""
    walls, x0, y0 = vacmap.plan_walls(home, builtins=True)
    inside = np.zeros_like(walls)
    for q in home.get("outline") or []:
        inside |= vacmap._fill(walls, q["o"], x0, y0)
    blocked = _grow(walls, int(0.18 / vacmap.CELL)) | ~inside          # the robot's half width off every wall
    h, w = walls.shape
    cell = lambda p: (int((p[1] - y0) / vacmap.CELL), int((p[0] - x0) / vacmap.CELL))
    s, g = (cell(vacmap.inverse(al, [c])[0]) for c in (robot_cm, dock_cm))
    cost = np.ones(walls.shape)
    yy, xx = np.mgrid[0:h, 0:w]
    for a in avoid_cm:
        ay, ax = cell(vacmap.inverse(al, [a])[0])
        cost[(yy - ay) ** 2 + (xx - ax) ** 2 <= (0.6 / vacmap.CELL) ** 2] += 10
    for y, x in (s, g):                         # start and goal may sit in the wall margin (the dock against it)
        if 0 <= y < h and 0 <= x < w:
            blocked[max(0, y - 4):y + 5, max(0, x - 4):x + 5] = False
    if not all(0 <= y < h and 0 <= x < w for y, x in (s, g)):
        return None
    dist = {s: 0.0}
    prev = {}
    q = [(0.0, 0.0, s)]                         # (estimate, distance so far, cell): A*
    steps = [(dy, dx, math.hypot(dy, dx)) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    while q:
        _, d, c = heapq.heappop(q)
        if c == g:
            break
        if d > dist.get(c, 1e18):
            continue
        for dy, dx, l in steps:
            n = (c[0] + dy, c[1] + dx)
            if 0 <= n[0] < h and 0 <= n[1] < w and not blocked[n]:
                nd = d + l * cost[n]
                if nd < dist.get(n, 1e18):
                    dist[n], prev[n] = nd, c
                    heapq.heappush(q, (nd + math.hypot(g[0] - n[0], g[1] - n[1]), nd, n))
    if g not in prev:
        return None
    path = [g]
    while path[-1] != s:
        path.append(prev[path[-1]])
    path.reverse()
    walked, pick = 0.0, path[-1]
    for a, b in zip(path, path[1:]):
        walked += math.hypot(b[0] - a[0], b[1] - a[1]) * vacmap.CELL
        if walked >= far:
            pick = b
            break
    pm = [x0 + (pick[1] + .5) * vacmap.CELL, y0 + (pick[0] + .5) * vacmap.CELL]
    return [float(v) for v in vacmap.apply(al, [pm])[0]]


def _where():
    """-> (robot cm, dock cm, the plan's room it stands in) from the robot's map, any of them None."""
    v = _vac()
    try:
        d = vacmap.decode(v._call("/state/map", timeout=10))
    except Exception:
        return None, None, None
    room = None
    al, home = v.align(), v.home()
    if d["robot"] and al and home:
        p = vacmap.inverse(al, [d["robot"][:2]])[0]
        for r in home.get("rooms") or []:
            if vacmap._fill(np.zeros((1, 1), bool), r["poly"], p[0] - vacmap.CELL / 2, p[1] - vacmap.CELL / 2)[0, 0]:
                room = r["name"]
    return (d["robot"][:2] if d["robot"] else None), d["dock"], room


# ---- the job ----

def _note(text):
    """Evidence in her history: a robot driven without Claude must show in it, or she does it again (2026-11-26)."""
    try:
        import dialog
        dialog.history.append({"role": "assistant", "content": f"[пылесос: {text}]"})
        dialog.save_history()
    except Exception as e:
        log(f"vacuum rescue: history: {e}")


def _tell(text):
    who = _vac().conf().get("notify")
    if not who:
        return
    try:
        from core.identity import Person
        from skills.home import send
        log(f"vacuum rescue: telegram to {who}: {str(send({'name': who, 'text': text}, Person('Ева')))[:150]}")
    except Exception as e:
        log(f"vacuum rescue: telegram to {who}: {e}")


def cancel():
    """A command to the robot from anybody (vacuum.act): the rescue steps aside."""
    _job["cmd_at"] = time.time()


def _hands(code):
    """An error only hands can clear: the line to vacuum.notify, with the room it stands in."""
    v = _vac()
    _, _, room = _where()
    what = v.error_words(code)
    log(f"vacuum rescue: needs hands: {what}" + (f" in {room}" if room else ""))
    _note(f"встал с ошибкой: {what}{f' ({room})' if room else ''}; сам не выедет, написала об этом")
    _tell(f"{v.conf().get('name') or 'Пылесос'} встал{f' ({room})' if room else ''}: {what}. Сам не выедет, нужна помощь руками.")


def _run(why):
    v = _vac()
    t0 = time.time()
    retry, giveup = _phrases()
    random.shuffle(retry)
    avoid = []
    name = v.conf().get("name") or "Пылесос"
    log(f"vacuum rescue: stuck ({why}), {TRIES} tries every {EVERY} s, {len(retry)} phrases")
    _note(f"застрял ({why}); беру его на себя: {_tries(TRIES)} вернуть на базу")

    def wait(secs):
        """Sleep, False when the job is over: docked, cleaning, a command from anybody."""
        end = time.time() + secs
        while time.time() < end:
            time.sleep(5)
            if _job["cmd_at"] > t0:
                log("vacuum rescue: a command came - stepping aside")
                return False
            try:
                st = _attrs().get("status")
            except Exception:
                continue
            if st in ("docked", "cleaning"):
                log(f"vacuum rescue: {st} - done")
                _note(f"{'доехал до базы' if st == 'docked' else 'снова убирает'} - я его отпустила")
                return False
        return True

    by_hand = parked = False
    for k in range(1, TRIES + 1):
        if not wait(5 if k == 1 else 20 if by_hand else EVERY):
            return
        robot, dock, room = _where()
        if robot:
            avoid.append(robot)
        _speak(retry[(k - 1) % len(retry)] if retry else None)
        time.sleep(6)                                   # let the phrase play before it drives off
        how = "домой"
        near, by_hand = _near_dock(), False
        if near and not parked:
            from core import vacdock
            parked = True                               # the next one by hand
            try:
                out = vacdock.out_of_corner(stop=lambda: _job["cmd_at"] > t0)
                if out and _job["cmd_at"] <= t0:
                    time.sleep(2)                       # manual control let go
                    v.send_home()
            except Exception as e:
                log(f"vacuum rescue: try {k}: out of the corner: {e}")
                out = False
            if out:
                log(f"vacuum rescue: try {k}/{TRIES}: out of the corner, then home by itself")
                _note(f"попытка {k} из {TRIES}: вывела его из угла, дальше паркуется сам")
                by_hand = True                          # no long wait: below until it has parked or stopped again
                time.sleep(10)
                for _ in range(24):
                    if _status_now() not in ("returning", None):
                        break
                    time.sleep(5)
                continue
        if _job["cmd_at"] > t0:
            log("vacuum rescue: a command came - stepping aside")
            return
        if near:
            by_hand, parked = True, False
            from core import vacdock
            log(f"vacuum rescue: try {k}/{TRIES}: near the dock - onto it by hand")
            try:
                ok = vacdock.by_hand(stop=lambda: _job["cmd_at"] > t0)
            except Exception as e:
                log(f"vacuum rescue: try {k}: by hand: {e}")
                ok = False
            _note(f"попытка {k} из {TRIES}: {'завела его на базу сама' if ok else 'заводила на базу сама, не вышло'}")
            continue                                    # wait() above sees whether it is on the dock
        try:
            al, home = v.align(), v.home()
            wp = detour(home, al, robot, dock, avoid, far=0.5 + 0.5 * k) \
                if k > 1 and robot and dock and al and home else None
            if wp:
                v._call("/capabilities/GoToLocationCapability", {"action": "goto", "coordinates": {"x": round(wp[0]), "y": round(wp[1])}})
                how = f"в обход через точку {round(wp[0])},{round(wp[1])}, потом домой"
                for _ in range(24):                     # up to 2 min to get there
                    time.sleep(5)
                    if _attrs().get("status") != "moving":
                        break
            v.send_home()
        except Exception as e:
            log(f"vacuum rescue: try {k}: {e}")
        log(f"vacuum rescue: try {k}/{TRIES}: {how}" + (f" (in {room})" if room else ""))
        _note(f"попытка {k} из {TRIES}: отправила {how}")
    if not wait(EVERY):
        return
    _speak(random.choice(giveup) if giveup else None)
    robot, dock, room = _where()
    line = f"{name} застрял{f' ({room})' if room else ''} и без помощи не выедет: {_tries(TRIES)} вернуться на базу не помогли."
    _job["armed"] = False               # not again until it has been docked or cleaning
    log(f"vacuum rescue: gave up{f' in {room}' if room else ''}")
    _note(f"сдался, {_tries(TRIES)} не помогли{f' ({room})' if room else ''}; написала об этом")
    _tell(line)


def _near_dock():
    from core import vacdock, vacslip
    d, p = vacdock.dock_pose(), vacslip.poses()
    return bool(d and p) and math.hypot(p[0][0] - d[0], p[0][1] - d[1]) < NEAR_DOCK


# what the robot's own sound at a failed start means, for the family's line
WHY_NOT = {"relocate_failed": "не понял, где он: его карта сбилась, поможет полная уборка от базы",
           "zone_failed": "не смог доехать до зоны",
           "restart_clean": "не понял, где он, и начал заново", "no_power": "мало заряда",
           "error4": "датчики обрыва (ошибка 4)", "error8": "застрял (ошибка 8)", "error2": "бампер зажат (ошибка 2)",
           "error3": "колёса в воздухе (ошибка 3)", "error9": "нет контейнера (ошибка 9)", "error5": "щётка (ошибка 5)"}


def _misplaced(asked, after):
    """Watches the first seconds of a start from the dock -> ((cm, degrees), paused already) when the robot placed
    itself wrong on the reference map, None when right, not told or a command came. Its relocation line first
    (vacmapbak.relocation: ~8 s in, paused before it leaves the dock), else the dock's place it writes as it leaves
    the dock (vacmapbak.start_off, ~9 s in, once it moved)."""
    from core import vacmapbak
    rel = vacmapbak.relocation(time.time() - asked, max(8.0, after - 12), OFF_CM, OFF_DEG)
    if rel:
        off, _, paused = rel
        log(f"vacuum: at the start it took itself {off[0]:.0f} cm, {off[1]:.0f}° off its place on the dock")
        return (off, paused) if off[0] > OFF_CM or off[1] > OFF_DEG else None
    while time.time() - asked < after - 4:
        time.sleep(2)
        if _job["cmd_at"] > asked:
            return None
        off = vacmapbak.start_off(time.time() - asked)
        if off:
            log(f"vacuum: at the start its dock is {off[0]:.0f} cm, {off[1]:.0f}° off the reference's")
            return (off, False) if off[0] > OFF_CM or off[1] > OFF_DEG else None
    return None


def _ref_ready(asked):
    """On the dock after a refused / misplaced start: waits for the run's end there (the run kept, the reference map
    back in its head after a reboot: core/vacmapbak.py). -> None when ready to go, else why not."""
    from core import vacmapbak
    time.sleep(40)                      # the watch notices the dock within its minute, after_run starts then
    t0 = time.time()
    while time.time() - t0 < 360 and (vacmapbak.AFTER[0] or vacmapbak.RESTORING[0] or vacmapbak.in_head() is False):
        if vacmapbak.in_head() is False and time.time() - t0 > 60 and not (vacmapbak.AFTER[0] or vacmapbak.RESTORING[0]):
            break                       # a trip too short for the watch's minute poll: nobody else puts it back
        time.sleep(5)
    try:
        st = _attrs().get("status")
    except Exception:
        return "no answer"
    if _job["cmd_at"] > asked:
        return "a command came"
    if st != "docked":
        return st
    if vacmapbak.in_head() is not True and not vacmapbak.restore():
        return "the reference map is not in its head"
    return "a command came" if _job["cmd_at"] > asked else None


def _status_now():
    try:
        return _attrs().get("status")
    except Exception:
        return None


_waking = threading.Lock()


def _wake_once(asked):
    """Manual control on for ~9 s without a move, then off: its SLAM wakes and relocates on the dock, no wheel turns.
    -> (cm, degrees) off its place there, "lost" when it did not find itself, None when it cannot be told."""
    from core import vacmapbak, vacslip
    got = []

    def look():
        try:
            got.append(vacmapbak.relocation(0, 18, 999, 999))       # only told: there is no start to pause
        except Exception as e:
            log(f"vacuum: wake: {e}")
            got.append(None)
    threading.Thread(target=look, daemon=True, name="vacuum-wake").start()
    t0, seen = time.time(), None
    try:
        vacslip._put({"action": "enable"})
        while time.time() - t0 < 20 and _job["cmd_at"] <= asked:
            if got:
                seen = seen or time.time()
                if time.time() - seen > 1 and time.time() - t0 > 9:
                    break
            vacslip._put({"action": "move", "vector": {"velocity": 0, "angle": 0}})
            time.sleep(0.5)
    finally:
        vacslip._put({"action": "disable"})
    time.sleep(3)                       # a zone right after it was not tried closer (wake.py, 2026-12-29)
    if got and got[0]:
        return got[0][0]
    f = (_ssh("grep -a ' relocate_result ' /run/shm/SLAM_fprintf.log | tail -1; true") or "").split()
    return "lost" if len(f) > 2 and f[2] != "1" else None


def wake(what, asked, tries=START_TRIES):
    """Before a start from the dock (user, 2026-12-29: «сначала запустить в ручном режиме, чтоб он увидел где он, и
    сравнил с картой, и потом только его куда-то отправлять»): the reference in its head, woken by manual control on the
    dock, the place it took compared with the dock's. The firmware relocates once a boot, at the first `resume`, and
    may throw a right place away by chance (most plain starts of 12-29 landed 31-34 cm off); done here, the start
    itself does not relocate (3 of 3, 2026-12-29). Off - a new boot and a new wake: it never leaves the dock lost.
    -> None: send it (also when its place cannot be told: verify_start looks again), else why not (the family told)."""
    from core import vacmapbak
    name = _vac().conf().get("name") or "Пылесос"
    with _waking:
        before, HOLD[0] = HOLD[0], object()
        mine, why = HOLD[0], None
        try:
            for n in range(tries):
                if _job["cmd_at"] > asked:
                    return "a command came"
                head = vacmapbak.in_head()
                if head is None:                    # no ssh: a start as it always was
                    return None
                if head is False and not vacmapbak.restore():
                    why = "его карта не загрузилась"
                    break
                if _job["cmd_at"] > asked:
                    return "a command came"
                if _status_now() != "docked":
                    why = "он не на базе"
                    break
                off = _wake_once(asked)
                if _job["cmd_at"] > asked:
                    return "a command came"
                if off is None:
                    log("vacuum: woken on the dock, its place not told")
                    return None
                if off != "lost":
                    log(f"vacuum: woken on the dock: {off[0]:.0f} cm, {off[1]:.0f}° off its place")
                    if off[0] <= OFF_CM and off[1] <= OFF_DEG:
                        return None
                else:
                    log("vacuum: woken on the dock: it did not find itself on its map")
                if not n and tries > 1:
                    _tell(f"{name} пока на базе: неверно понял, где он на карте. Перезапускаю его и сверю ещё раз, "
                          f"это минуты полторы на попытку. Потом поедет: {what}.")
            else:
                why = f"{_tries(tries)} подряд неверно понял, где он на карте"
        finally:
            if HOLD[0] is mine:
                HOLD[0] = before
    log(f"vacuum: {what} not started: {why}")
    _note(f"остался на базе, {what} не убрано: {why}")
    _tell(f"{name} остался на базе, {what} не убрано: {why}.")
    return why


def _onto_dock(asked):
    """Back onto the dock it stands on or has just left. Its map is turned in its head, so never by «home»: it
    looks for itself again, stops 25 cm before the dock and gives up (2026-12-17, 12-19). -> True when on the dock."""
    from core import vacdock
    for _ in range(4):                  # paused before it left: charging again within a second or two
        if _status_now() == "docked":
            return True
        time.sleep(1)
    return vacdock.by_hand(stop=lambda: _job["cmd_at"] > asked)


def _ref_now(asked):
    """On the dock after a misplaced start: the reference in its head by a new boot. -> None when ready, else why not."""
    from core import vacmapbak
    t0 = time.time()
    while vacmapbak.AFTER[0] and time.time() - t0 < 300:        # the watch was quicker: a run's end is being done
        time.sleep(2)
    if vacmapbak.in_head() is not True and not vacmapbak.restore():
        return "the reference map is not in its head"
    return "a command came" if _job["cmd_at"] > asked else None


def _replace(what, after, asked, again, off, n):
    """Misplaced on its map at the start (n: the starts misplaced before this one): paused, back onto the dock by
    hand if it left it, the reference map again by a new boot, the same start again - up to vacuum.start_tries
    times; then it stays on the dock and the family is told. Never left to clean on a turned map: it cleans the
    wrong rooms (2026-12-14, the kitchen for the hall). -> True when taken care of here."""
    (cm, deg), paused = off
    name = _vac().conf().get("name") or "Пылесос"
    times = f"{n + 1} {'раза' if 2 <= n + 1 <= 4 else 'раз'}"
    HOLD[0] = mine = object()
    try:
        if not paused:
            _vac()._call(_vac().BASIC, {"action": "pause"})
        log(f"vacuum: misplaced on its map ({cm:.0f} cm, {deg:.0f}°), {what} paused ({n + 1}/{START_TRIES})")
        if not n:                       # said «поехал», stopped, rebooted - five times over, nobody told why (2026-12-29)
            _tell(f"{name} при старте неверно понял, где он на карте. Сама перезапускаю его и снова отправлю: {what}. "
                  "Это минуты полторы на попытку, трогать его не надо.")
        if not _onto_dock(asked):
            if _job["cmd_at"] <= asked:
                log(f"vacuum: {what}: did not get back onto the dock")
                _note(f"неверно понял, где он на карте, и не смог вернуться на базу; {what} не убрано")
                _tell(f"{name} при старте неверно понял, где он на карте ({cm:.0f} см, {deg:.0f}°), и не смог заехать "
                      f"обратно на базу. Поставь его на базу, пожалуйста: {what} не убрано.")
            return True
        why = "gave up" if n + 1 >= START_TRIES else "a command came" if _job["cmd_at"] > asked else _ref_now(asked)
        if why:
            log(f"vacuum: {what} not started again: {why}")
            if why != "a command came":
                _note(f"{times} подряд неверно понял при старте, где он на карте; оставила на базе, {what} не убрано")
                _tell(f"{name} {times} подряд при старте неверно понял, где он на карте ({cm:.0f} см, {deg:.0f}°). "
                      f"Оставила его на базе, {what} не убрано.")
            return True
        if wake(what, asked, 2):
            return True
        again()
        log(f"vacuum: started again after a misplaced start ({n + 1}/{START_TRIES}): {what}")
        if not n:
            _note(f"при старте неверно понял, где он на карте ({cm:.0f} см, {deg:.0f}°); напомнила карту и запустила {what} снова")
        verify_start(what, after, again=again, replaced=n + 1)
        for _ in range(3):              # the rooms waiting see it cleaning, not docked
            time.sleep(2)
            if _status_now() in ("cleaning", "moving"):
                break
    except Exception as e:
        log(f"vacuum: a misplaced start: {e}")
    finally:
        if HOLD[0] is mine:             # not the next start's, misplaced in its turn
            HOLD[0] = False
    return True


def verify_start(what, after=30, again=None, n=0, replaced=0):
    """Eva said «поехал» right away; half a minute later she looks whether it did (2026-12-07: a zone from the dock,
    the robot lost in a map from an earlier boot said relocate_failed and was charging again in 10 s - and she had
    said it went). A failed start goes to vacuum.notify in Telegram, with the robot's own reason.
    `again`: the same start, sent once more when the robot lost its map at the dock and Eva gave it back its newest
    good copy (core/vacmapbak.py; user, 2026-12-07: «ева должна возвращать ему в голову самый свежий бэкап карты»),
    and up to vacuum.zone_retries times when it said zone_failed (`n`: the resends so far). Its route to a zone is
    not the same each time: 2026-12-11 21:57 it stood a minute in the nursery's doorway, a wall of the reference
    map (made with that door shut) in front of it, and gave up; sent again at 22:04 it took another way in
    (user: «сделай чтоб ева отправляла его несколько раз при фэйле»).
    With `again` the robot's place on the map is looked at first, ~8 s in (user, 2026-12-14): misplaced - paused
    on the dock, the map, the start again (`replaced`: the times so far; _replace)."""
    asked = time.time()

    def run():
        if again:
            try:
                off = _misplaced(asked, after)
                if off and _replace(what, after, asked, again, off, replaced):
                    return
            except Exception as e:
                log(f"vacuum: the place at the start: {e}")
        time.sleep(max(0.0, after - (time.time() - asked)))
        while HOLD[0] and time.time() - asked < 200:        # taken round the dock's corner on its way back
            time.sleep(2)
        try:
            st = _attrs()
        except Exception:
            return
        span, late = after, False       # span: how far back its own sounds belong to this start
        if st.get("status") in ("cleaning", "moving", "paused"):
            # it may try for a minute at a doorway first and give up then (2026-12-11 21:58: zone_failed at 61 s,
            # the 30 s look saw «cleaning» and nobody was told): watched a little longer, for its own sound
            t0 = time.time()
            while (st.get("status") in ("cleaning", "moving", "paused") or HOLD[0]) and time.time() - t0 < ZONE_WATCH:
                time.sleep(5)
                try:
                    st = _attrs()
                except Exception:
                    return
            if st.get("status") not in ("returning", "docked") or _job["cmd_at"] > asked:
                return
            span, late = after + time.time() - t0, True
        if st.get("status") == "returning":
            # no zone is done in half a minute: going home already is a refusal (2026-12-11: «канарейки», a zone
            # wholly outside its map - docked -> returning in 20 s, the check took it for a start, nobody was told)
            t0 = time.time()
            while (st.get("status") == "returning" or HOLD[0]) and time.time() - t0 < 150:  # HOLD: vacdock.round_corner
                time.sleep(5)
                try:
                    st = _attrs()
                except Exception:
                    return
            if st.get("status") != "docked" or _job["cmd_at"] > asked:     # sent home by somebody: not a refusal
                return
            span += time.time() - t0
        elif st.get("status") in ("cleaning", "moving", "paused"):
            return
        out = _said(4) or ""
        lines = out.split("\n")
        reason = ""
        try:
            up = float(lines[0]) * 1000
            for ln in lines[1:]:
                f = ln.split()
                if f and f[0].isdigit() and up - int(f[0]) < (span + 15) * 1000:
                    snd = ln.rsplit("/", 1)[-1].split(".wav")[0]
                    reason = WHY_NOT.get(snd, reason)
        except ValueError:
            pass
        if late and not reason:
            return                      # a small zone done in a minute or two: home with no word of failure
        if again and st.get("status") == "docked" and lost_map(lines, span):
            from core import vacmapbak
            name = vacmapbak.restore()
            if name:
                try:
                    if wake(what, asked):
                        return
                    again()
                    log(f"vacuum: started again on the map {name}")
                    _note(f"потерял карту у базы; вернула ему карту {name} и запустила {what} снова")
                    verify_start(what, after)
                    return
                except Exception as e:
                    log(f"vacuum: start again: {e}")
            reason = "не понял, где он; вернуть ему сохранённую карту не вышло, поможет полная уборка от базы"
        off = _off_map() if not reason or reason == WHY_NOT["zone_failed"] else None
        if again and reason == WHY_NOT["zone_failed"] and not off and n < ZONE_TRIES and _resend(what, asked, again, n):
            return
        reason = off or reason
        tries = f" ({_tries(n + 1)})" if n else ""
        line = f"{_vac().conf().get('name') or 'Пылесос'} не поехал убирать {what}: {reason or 'сразу вернулся'}{tries}."
        log(f"vacuum: start failed: {line}")
        _note(f"не поехал убирать {what}: {reason or 'сразу вернулся'}{tries}")
        _tell(line)
    threading.Thread(target=run, daemon=True, name="vacuum-verify").start()


def _resend(what, asked, again, n):
    """zone_failed: the same zone once more from the dock, when the run's end there is done (the run kept, the
    reference map back in its head after a reboot: core/vacmapbak.py) and nobody gave it a command meanwhile.
    Not while other rooms wait (vacuum.chain sends the next one). -> True when sent."""
    v = _vac()
    if v.chain_busy():
        return False
    why = _ref_ready(asked) or ("rooms wait" if v.chain_busy() else None)
    if why:
        log(f"vacuum: zone refused, not sent again ({why})")
        return False
    try:
        if wake(what, asked):           # a command came, or it stays on the dock and the family knows
            return True
        again()
    except Exception as e:
        log(f"vacuum: zone again: {e}")
        return False
    log(f"vacuum: zone refused (zone_failed), sent again {n + 1}/{ZONE_TRIES}: {what}")
    _note(f"не доехал до зоны «{what}»; отправила снова ({n + 1} из {ZONE_TRIES})")
    verify_start(what, again=again, n=n + 1)
    return True


def _off_map():
    """The zone just refused lies off the map in its head -> why, said plainly; else None. The reference map is the
    one it starts with (core/vacmapbak.py): a room it never saw there is unknown space, and a zone wholly in it it
    may refuse (2026-12-11: «канарейки» in the kids' room, the reference made with that door shut; on 12-08 a
    zone of the whole room, touching the corridor's floor, went)."""
    try:
        from core import vacslip
        rects = vacslip._st.get("zone")
        if not rects:
            return None
        d = vacmap.decode(_vac()._call("/state/map", timeout=10))
        px = d["px"]
        floor = {(x + k, y) for x, y, n in d["floor"] for k in range(n)}
        cells = seen = 0
        for x1, y1, x2, y2 in rects:
            for cx in range(int(min(x1, x2) // px), int(max(x1, x2) // px)):
                for cy in range(int(min(y1, y2) // px), int(max(y1, y2) // px)):
                    cells += 1
                    seen += (cx, cy) in floor
    except Exception as e:
        log(f"vacuum: zone on the map: {e}")
        return None
    if not cells or seen / cells > 0.05:
        return None
    log(f"vacuum: the refused zone is off its map ({seen} of {cells} cells on its floor)")
    return ("этого места нет на его карте — эталон снят, когда он туда не заезжал. Убери эту комнату целиком "
            "при открытой двери, а потом сделай ту карту эталоном (страница «Пылесос», список карт)")


def lost_map(lines, after):
    """Did the robot lose its map at this start? `lines`: its uptime, then its DoSpeaker lines. relocate_failed - yes;
    zone_failed - when its map in memory no longer lies on the plan (after a failed relocation SLAM starts an empty
    map and the next zone falls outside it: 2026-12-07 14:13); a zone behind a closed door keeps the map that fits."""
    try:
        up = float(lines[0]) * 1000
    except (ValueError, IndexError):
        return False
    said = [ln.rsplit("/", 1)[-1].split(".wav")[0] for ln in lines[1:]
            if ln.split() and ln.split()[0].isdigit() and up - int(ln.split()[0]) < (after + 15) * 1000]
    if "relocate_failed" in said:
        return True
    if "zone_failed" in said:
        try:
            res = _vac().fit_now(force=True)
        except Exception as e:
            log(f"vacuum: fit after zone_failed: {e}")
            return False
        return not (res and res.get("trusted"))
    return False


def check(prev, status):
    """From vacuum.watch() on every poll and from vacslip's watch as soon as a way home ends off the dock: start the
    job when the robot got stuck. -> True if it started."""
    with _checking:
        return _check(prev, status)


def _check(prev, status):
    if status in ("docked", "cleaning"):
        _job["armed"] = True
    if not _job["armed"] or (_job["thread"] and _job["thread"].is_alive()):
        return False
    why = None
    # the poll is a minute: a short trip home may fall between two polls, so any state but idle before counts
    if status == "idle" and prev not in ("idle", "error", None) and _said_gave_up():
        why = "не смог вернуться на базу"
    elif status == "error":
        code = _attrs().get("code")
        if code in RETRY_ERRORS and prev not in ("error", None):
            why = f"ошибка {code}"
        elif code and prev not in ("error", None):
            # hands needed (tilted on a rug, wound brush, lifted...): a new try cannot help - the family hears at
            # once (2026-12-07: wound into a shaggy kitchen rug, error 16, and the rescue said nothing)
            _job["armed"] = False           # not again until it has been docked or cleaning
            _job["thread"] = threading.Thread(target=_hands, args=(code,), daemon=True, name="vacuum-hands")
            _job["thread"].start()
            return True
    if not why:
        return False
    _job["thread"] = threading.Thread(target=_run, args=(why,), daemon=True, name="vacuum-rescue")
    _job["thread"].start()
    return True

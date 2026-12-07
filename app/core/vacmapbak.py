"""The robot vacuum's reference map: it always leaves the dock with it in its head (user, 2026-12-07).

The gen1 robot keeps one map. SLAM holds it in memory and saves it to /mnt/data/rockrobo/last_map during and after
each run; it reads that file only at boot ("load 1" in /run/shm/SLAM_fprintf.log), with its pose from slam_info.cfg
("set_pose"). Valetudo draws the map and the dock from appproxy.map, the app's snapshot. A zone from the dock
relocates in the map in memory; lost there (relocate_failed) SLAM starts an empty map and saves it over the good one.
Escapes under manual control (core/vacslip.py) let its pose drift: 2026-12-07 after six of them on the carpet it
docked 14 cm off and saved the dock and the map there - the page's dock moved right, rays and doubled walls at the
doors.

So the household keeps one reference: /mnt/data/eva-backup/<stamp>/ with `approved` - the files below, `md5` (of
last_map), `align.json` (its fit on the plan, the one the plan was checked against) and `ok` (a note). It is changed
only by hand (user: «перетирать бэкап только вручную»): approve() makes a run's copy the new reference, the old one
stays. Eva never deletes or edits an approved copy.
- after every run that ends on the dock: the run's files go to <stamp>-run (the newest 3 kept, for approve()), the
  reference is put back, the robot reboots on its dock (user: «с базы он должен всегда стартовать с эталонной картой
  в голове»), the reference fit is pinned on the page (vacuum.fit_now no longer replaces it);
- a start from the dock checks in_head() first and puts the reference back if it is not (vacuum.act);
- relocate_failed at the dock: the same, and the start is sent again once (core/vacrescue.py verify_start).
"""
import json
import time

from core.util import log

R = "/mnt/data/rockrobo"
B = "/mnt/data/eva-backup"
FILES = "last_map ChargerPos.data StartPos.data slam_info.cfg appproxy.map"
REF = f'G=$(ls -1d {B}/*/approved 2>/dev/null | sort | tail -1); G=${{G%/approved}}'   # shell: the reference's dir
RESTORING = [False]           # brain /health "busy": a deploy must not cut a reboot of the robot halfway


def _vac():
    from core import vacuum
    return vacuum


def _ssh(cmd, timeout=30):
    from core import vacvoice
    return vacvoice.ssh(cmd, timeout=timeout)


def coverage(d, align, home, share=0.3):
    """The robot's map d (vacmap.decode) on the plan: {"floor_m2", "rooms": the plan's rooms whose area it saw as
    floor for at least `share`} - a note for choosing a run to approve."""
    import numpy as np
    from core import vacmap
    px = d["px"]
    pts = np.array([((x + k) * px + px / 2, y * px + px / 2) for x, y, n in d["floor"] for k in range(n)], float).reshape(-1, 2)
    cell = (px / 100) ** 2
    out = {"floor_m2": round(len(pts) * cell, 1), "rooms": []}
    if not len(pts):
        return out
    plan = vacmap.inverse(align, pts)
    for r in (home or {}).get("rooms") or []:
        poly = np.array([p[:2] for p in r.get("poly") or []], float)
        if len(poly) < 3:
            continue
        area = 0.5 * abs(np.dot(poly[:, 0], np.roll(poly[:, 1], 1)) - np.dot(poly[:, 1], np.roll(poly[:, 0], 1)))
        x, y = plan[:, 0], plan[:, 1]
        inside = np.zeros(len(plan), bool)
        for (x1, y1), (x2, y2) in zip(poly, np.roll(poly, -1, 0)):     # even-odd ray casting
            c = (y1 > y) != (y2 > y)
            with np.errstate(divide="ignore", invalid="ignore"):
                inside ^= c & (x < (x2 - x1) * (y - y1) / (y2 - y1) + x1)
        if area > 0 and inside.sum() * cell / area >= share:
            out["rooms"].append(r.get("name"))
    return out


def in_head():
    """Is the reference what SLAM loaded at its last boot, with no run since? -> True / False / None (no answer).
    A run rewrites last_map and logs resume / relocate in the SLAM log (cleared at boot)."""
    out = _ssh(f"""{REF}; [ -n "$G" ] || {{ echo noref; exit 0; }}
[ "$(md5sum < {R}/last_map | cut -c1-32)" = "$(cat $G/md5)" ] || {{ echo no; exit 0; }}
grep -aq ' load 1' /run/shm/SLAM_fprintf.log || {{ echo no; exit 0; }}
grep -aqE ' (resume|relocate|reset)' /run/shm/SLAM_fprintf.log && {{ echo no; exit 0; }}; echo yes""", timeout=15)
    out = (out or "").strip()
    return True if out == "yes" else False if out in ("no", "noref") else None


def _stash(fit=None, cov=None):
    """The run's files as <stamp>-run with its fit and coverage (approve() can make it the reference)."""
    note = json.dumps(dict({k: (fit or {}).get(k) for k in ("on_walls", "deg", "score", "anchors", "shift_cm")}, **(cov or {})),
                      ensure_ascii=False).replace("'", "")
    al = json.dumps((fit or {}).get("align") or {})
    out = (_ssh(f"""set -e; D={B}/$(date +%Y%m%d-%H%M%S)-run; mkdir -p $D
for f in {FILES}; do [ -f {R}/$f ] && cp -p {R}/$f $D/; done
md5sum < $D/last_map | cut -c1-32 > $D/md5; echo '{note}' > $D/ok; echo '{al}' > $D/align.json; sync
ls -1d {B}/*-run | sort | head -n -3 | xargs -r rm -rf; echo $D""") or "").strip()
    return out.rsplit("/", 1)[-1] if out else None


def after_run():
    """From vacuum.watch() when a run ended on the dock: the run kept aside, the reference back in its head."""
    import threading

    def run():
        time.sleep(20)                  # its own SaveMap ~0.3 s after docking: ours come after it
        try:
            v = _vac()
            if v.state().get("status") != "docked":
                return
            res, cov = v.fit_now(force=True), None
            if res:
                from core import vacmap
                cov = coverage(vacmap.decode(v._call("/state/map", timeout=10)), res["align"], v.home())
            name = _stash(res, cov)
            log(f"vacuum map: the run kept as {name}" + (f" ({len(cov['rooms'])} rooms, {cov['floor_m2']} m2)" if cov else ""))
            if v.state().get("status") == "docked":
                restore()
        except Exception as e:
            log(f"vacuum map: after the run: {e}")
    threading.Thread(target=run, daemon=True, name="vacuum-mapbak").start()


def _up():
    try:
        return _vac().state().get("status")
    except Exception:
        return None


def pin(name, align):
    """The reference's fit on the page, pinned: vacuum.fit_now() keeps it."""
    v = _vac()
    old = v._jread(v.AUTO, {})
    res = dict({k: old.get(k) for k in ("score", "fit", "on_walls", "floor_bad", "margin", "mirror", "deg", "scale")},
               align=align, at=time.time(), trusted=True, pinned=True, reference=name)
    with open(v.AUTO + ".tmp", "w", encoding="utf-8") as f:
        json.dump(res, f)
    import os
    os.replace(v.AUTO + ".tmp", v.AUTO)


def restore():
    """Put the reference back and reboot the robot on its dock. -> the reference's name, or None."""
    RESTORING[0] = True
    try:
        return _restore()
    finally:
        RESTORING[0] = False


def _restore():
    out = (_ssh(f"""set -e; {REF}; [ -n "$G" ] || exit 4
L={B}/$(date +%Y%m%d-%H%M%S)-lost; mkdir -p $L
for f in {FILES}; do [ -f {R}/$f ] && cp -p {R}/$f $L/; done
for f in {FILES}; do [ -f $G/$f ] && cp -p $G/$f {R}/; done; sync
ls -1d {B}/*-lost | sort | head -n -3 | xargs -r rm -rf
[ "$(md5sum < {R}/last_map | cut -c1-32)" = "$(cat $G/md5)" ] && echo $G && cat $G/align.json""") or "").strip().split("\n")
    if not out[0]:
        log("vacuum map: restore failed: no reference on the robot, or ssh")
        return None
    name = out[0].rsplit("/", 1)[-1]
    log(f"vacuum map: the reference {name} put back, rebooting the robot on its dock")
    _ssh("(sleep 1; reboot) >/dev/null 2>&1 &", timeout=10)
    time.sleep(40)
    t0 = time.time()
    while time.time() - t0 < 240 and _up() is None:
        time.sleep(5)
    time.sleep(10)
    load = (_ssh("grep -a ' load ' /run/shm/SLAM_fprintf.log | tail -1") or "").split()
    if load[-1:] != ["1"]:
        log(f"vacuum map: after the reboot SLAM did not load the map ({' '.join(load) or 'no line'})")
        return None
    try:
        al = json.loads(out[1]) if len(out) > 1 else {}
        if al.get("m"):
            pin(name, al)
    except (ValueError, OSError) as e:
        log(f"vacuum map: the reference fit: {e}")
    log(f"vacuum map: the reference {name} loaded after the reboot")
    return name


def approve(src=None):
    """By hand only: a run's copy (`src`, default the newest <stamp>-run) becomes the new reference; the old one
    stays. In the brain: docker exec eva-brain python3 -c "from core import vacmapbak as m; print(m.approve())"
    -> the new reference's name, or None."""
    sel = f"S={B}/{src}" if src else f"S=$(ls -1d {B}/*-run 2>/dev/null | sort | tail -1)"
    out = (_ssh(f"""set -e; {sel}; [ -d "$S" ] || exit 4; D={B}/$(date +%Y%m%d-%H%M%S); cp -rp $S $D
echo "approved by hand from ${{S##*/}} (core/vacmapbak.approve)" > $D/approved; sync; echo $D""") or "").strip()
    if out:
        log(f"vacuum map: {out.rsplit('/', 1)[-1]} approved by hand as the reference")
    return out.rsplit("/", 1)[-1] if out else None

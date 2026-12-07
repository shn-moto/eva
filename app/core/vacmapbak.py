"""The robot vacuum's map, kept and given back (user, 2026-12-07).

The gen1 robot keeps one map. SLAM holds it in memory, saves it to /mnt/data/rockrobo/last_map (+ ChargerPos.data,
StartPos.data) at the end of each run and reads that file only at boot ("load 1" and "set_pose" on the dock in
/run/shm/SLAM_fprintf.log). A zone started from the dock relocates in the map in memory; when that fails
(relocate_failed) SLAM resets to a new empty map, the zone lies in unknown space and the end of that run saves the
empty map over the good one - the plan fit and every zone are gone.
(2026-12-07: a run under Eva's manual control left the robot lost; the zone from the dock said relocate_failed,
the next one zone_failed. The morning's copy put back by hand + a reboot on the dock: relocate_result 1, fit 59%.)

So:
- after a run that ended on the dock with its map on the plan (vacuum.trusted), the three files are copied to
  /mnt/data/eva-backup/<YYYYmmdd-HHMMSS>/ with `ok` (the fit) and `md5`; the newest vacuum.map_keep are kept;
- on relocate_failed at the dock (core/vacrescue.py verify_start) the newest good copy goes back (the lost files
  to <stamp>-lost), the robot reboots on its dock and the same start is sent again, once.
"""
import json
import time

from core import profile
from core.util import log

KEEP = int(profile.tune("vacuum.map_keep", 5))
R = "/mnt/data/rockrobo"
B = "/mnt/data/eva-backup"
FILES = "last_map ChargerPos.data StartPos.data"
RESTORING = [False]           # brain /health "busy": a deploy must not cut a reboot of the robot halfway


def _vac():
    from core import vacuum
    return vacuum


def _ssh(cmd, timeout=30):
    from core import vacvoice
    return vacvoice.ssh(cmd, timeout=timeout)


def save(fit):
    """Copy the robot's saved map when it differs from the newest good copy. `fit`: vacuum.fit_now()'s result.
    -> the copy's folder, "same", or None."""
    note = json.dumps({k: fit.get(k) for k in ("on_walls", "deg", "scale", "nonce", "walls", "at")}).replace("'", "")
    out = _ssh(f"""set -e; [ -s {R}/last_map ] || exit 3
new=$(md5sum < {R}/last_map | cut -c1-32)
last=$(ls -1d {B}/*/ok 2>/dev/null | sort | tail -1 || true)
if [ -n "$last" ] && [ "$(cat "${{last%/ok}}/md5" 2>/dev/null)" = "$new" ]; then echo same; exit 0; fi
D={B}/$(date +%Y%m%d-%H%M%S); mkdir -p $D
for f in {FILES}; do [ -f {R}/$f ] && cp -p {R}/$f $D/; done
echo $new > $D/md5; echo '{note}' > $D/ok; sync
ls -1d {B}/*/ok | sort | head -n -{KEEP} | sed 's#/ok$##' | xargs -r rm -rf
echo $D""")
    out = (out or "").strip()
    if out and out != "same":
        log(f"vacuum map: saved {out.rsplit('/', 1)[-1]} (fit {fit.get('on_walls', 0):.0%}, turn {fit.get('deg')}°)")
    elif not out:
        log("vacuum map: save failed (ssh)")
    return out or None


def after_run(full=True):
    """From vacuum.watch() when a run ended on the dock: the robot saves its map ~0.3 s after it docks; the map is
    fitted once more and kept when it holds - only after a whole-home run (user, 2026-12-07: «не надо делать бэкапы
    с уборки по секторам»: a zone run maps only its part)."""
    import threading

    def run():
        time.sleep(20)
        try:
            v = _vac()
            res = v.fit_now(force=True)
            if res and res.get("trusted") and full:
                save(res)
            elif not full:
                log("vacuum map: a zone run - no copy kept")
        except Exception as e:
            log(f"vacuum map: {e}")
    threading.Thread(target=run, daemon=True, name="vacuum-mapbak").start()


def _up():
    try:
        return _vac().state().get("status")
    except Exception:
        return None


def restore():
    """Put the newest good copy back and reboot the robot on its dock. -> the copy's name, or None."""
    RESTORING[0] = True
    try:
        return _restore()
    finally:
        RESTORING[0] = False


def _restore():
    out = (_ssh(f"""set -e; G=$(ls -1d {B}/*/ok 2>/dev/null | sort | tail -1 || true); [ -n "$G" ] || exit 4; G=${{G%/ok}}
L={B}/$(date +%Y%m%d-%H%M%S)-lost; mkdir -p $L
for f in {FILES}; do [ -f {R}/$f ] && cp -p {R}/$f $L/; done
cp -p $G/last_map {R}/; for f in ChargerPos.data StartPos.data; do [ -f $G/$f ] && cp -p $G/$f {R}/; done; sync
ls -1d {B}/*-lost | sort | head -n -3 | xargs -r rm -rf
[ "$(md5sum < {R}/last_map | cut -c1-32)" = "$(cat $G/md5)" ] && echo $G""") or "").strip()
    if not out:
        log("vacuum map: restore failed: no good copy on the robot or ssh")
        return None
    name = out.rsplit("/", 1)[-1]
    log(f"vacuum map: {name} put back, rebooting the robot on its dock")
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
    log(f"vacuum map: {name} loaded after the reboot")
    return name

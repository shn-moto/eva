"""The robot vacuum's reference map: it always leaves the dock with it in its head (user, 2026-12-07).

The gen1 robot keeps one map. SLAM holds it in memory and saves it to /mnt/data/rockrobo/last_map during and after
each run; it reads that file only at boot ("load 1" in /run/shm/SLAM_fprintf.log), with its pose from slam_info.cfg
("set_pose"). Valetudo draws the map and the dock from appproxy.map, the app's snapshot. A zone from the dock
relocates in the map in memory; lost there (relocate_failed) SLAM starts an empty map and saves it over the good one.
Escapes under manual control (core/vacslip.py) let its pose drift: 2026-12-07 after six of them on the carpet it
docked 14 cm off and saved the dock and the map there - the page's dock moved right, rays and doubled walls at the
doors.

So the household keeps one reference: /mnt/data/eva-backup/<stamp>/ with `approved` - the files below, `md5` (of
last_map), `align.json` (its fit on the plan, the one the plan was checked against), `ok` (a note) and
`valetudo_map.json` (Valetudo's map then: the admin page draws a copy from it, «Карты»). It is changed
only by hand (user: «перетирать бэкап только вручную»): approve() makes a run's copy the new reference, the old one
stays. Eva never deletes or edits an approved copy.
- after every run that ends on the dock: the run's files go to <stamp>-run (for approve(): the newest 3 kept, and up
  to 6 more that saw more than the reference - a room it lacks, 5 m2 more floor: _prune), the
  reference is put back, the robot reboots on its dock (user: «с базы он должен всегда стартовать с эталонной картой
  в голове»), the reference fit is pinned on the page (vacuum.fit_now no longer replaces it);
- a start from the dock checks in_head() first and puts the reference back if it is not (vacuum.act);
- relocate_failed at the dock: the same, and the start is sent again once; zone_failed: the zone sent again from the
  dock up to vacuum.zone_retries times once the reference is back (core/vacrescue.py verify_start);
- the right map and a wrong place on it: start_off() compares the dock's place it writes as it leaves the dock with
  the reference's, relocation() does it before it leaves; off - paused, the reference again, the start again
  (core/vacrescue.py verify_start).
"""
import json
import math
import re
import time

from core.util import log

R = "/mnt/data/rockrobo"
B = "/mnt/data/eva-backup"
FILES = "last_map ChargerPos.data StartPos.data slam_info.cfg appproxy.map"
REF = f'G=$(ls -1d {B}/*/approved 2>/dev/null | sort | tail -1); G=${{G%/approved}}'   # shell: the reference's dir
NAME = re.compile(r"^\d{8}-\d{4,6}(-(run|lost|zone))?$")
RESTORING = [False]           # brain /health "busy": a deploy must not cut a reboot of the robot halfway
AFTER = [False]               # ... nor the run's end on the dock before it (2026-12-11: a deploy 6 s after docking cut it)


def _vac():
    from core import vacuum
    return vacuum


def _ssh(cmd, timeout=30, data=None):
    from core import vacvoice
    return vacvoice.ssh(cmd, data=data, timeout=timeout)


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


def _pos(text):
    """A pose file of the robot («x = -7;\\ny = 259;\\nangle = -1.576;», mm and rad) -> (x, y, angle) or None."""
    v = dict(re.findall(r"(x|y|angle)\s*=\s*(-?[\d.]+(?:e-?\d+)?)", text or ""))
    try:
        return float(v["x"]), float(v["y"]), float(v["angle"])
    except (KeyError, ValueError):
        return None


def pose_off(text, ref):
    """Two pose files -> (cm apart, degrees apart) or None."""
    a, b = _pos(text), _pos(ref)
    if not a or not b:
        return None
    turn = math.degrees((a[2] - b[2] + math.pi) % (2 * math.pi) - math.pi)
    return math.hypot(a[0] - b[0], a[1] - b[1]) / 10, abs(turn)


def start_off(since):
    """Where it took its dock to be at the start `since` s ago against the reference: (cm, degrees), or None - not
    written yet, or no answer. ChargerPos.data is written 7-9 s after the command, as it leaves the dock. (2026-12-14:
    the reference in its head, yet it placed itself 44 cm and 12 degrees off on it, the dock had not moved: the
    hall's zone turned with its frame and its corner fell into the kitchen. Good starts: within 2 cm and 3 degrees.)"""
    out = _ssh(f"""{REF}; [ -n "$G" ] || exit 0; echo $(( $(date +%s) - $(stat -c %Y {R}/ChargerPos.data) ))
cat {R}/ChargerPos.data; echo ===; cat $G/ChargerPos.data""", timeout=8) or ""
    age, _, rest = out.partition("\n")
    try:
        if not -5 <= int(age) <= since + 1:         # the robot's own clock on both sides; the file of a run before
            return None
    except ValueError:
        return None
    mine, _, ref = rest.partition("===")
    return pose_off(mine, ref)


# Runs on the robot (perl is all it has): reads SLAM's log itself and gives the pause to its own Valetudo.
GUARD = r"""
use strict; use IO::Socket::INET; $|=1;
my ($since,$wait,$cm,$deg)=@ARGV;
sub up { open my $u,'<','/proc/uptime'; my $l=<$u>; (split ' ',$l)[0] }
my $from=up()-$since-2; my $end=up()+$wait; my (@boot,$buf); $buf='';
open F,'<','/run/shm/SLAM_fprintf.log' or die;
while (1) {
  while (defined(my $l=<F>)) {
    $buf.=$l; next unless $buf=~/\n$/; my @f=split ' ',$buf; $buf='';
    if (@f>1 and $f[1] eq 'resume' and $f[0]<=$from) { print "ran\n"; exit }
    next unless @f>4;
    @boot=@f[2..4] if $f[1] eq 'set_pose';
    next unless $f[1] eq 'relocate_result' and $f[0]>$from;
    if ($f[2] ne '1' or !@boot) { print "failed\n"; exit }
    my $d=100*sqrt(($f[3]-$boot[0])**2+($f[4]-$boot[1])**2);
    my $t=$f[5]-$boot[2]; $t-=6.2831853 while $t>3.1415927; $t+=6.2831853 while $t<-3.1415927;
    $t=abs($t)*57.29578; my $s='-';
    if ($d>$cm or $t>$deg) {
      my $b='{"action":"pause"}'; $s='no answer';
      my $c=IO::Socket::INET->new(PeerAddr=>'127.0.0.1:80',Timeout=>3);
      if ($c) { print $c "PUT /api/v2/robot/capabilities/BasicControlCapability HTTP/1.0\r\nHost: localhost\r\n".
        "Content-Type: application/json\r\nContent-Length: ".length($b)."\r\n\r\n$b"; $s=(split ' ',<$c>||'x x')[1]; } }
    printf "%.1f %.1f %s %s %s %s %.2f\n",$d,$t,@f[3..5],$s,up()-$f[0]; exit;
  }
  seek(F,0,1); last if up()>$end; select(undef,undef,undef,0.02);
}
"""


def relocation(since, wait, cm, deg):
    """Its own relocation at a start from the dock `since` s ago against the pose its boot gave it there (set_pose
    from slam_info.cfg: it stands on the dock) - both in SLAM's frame. More than `cm` or `deg` apart - the robot is
    paused on the spot, by a script on the robot itself: the line comes 0.25 s before its wheels are let go, and
    paused within that it has not left the dock. -> ((cm, degrees) apart, the pose it took (x, y, yaw m / rad),
    paused) or None: no line in `wait` s, a failed relocation (its own relocate_failed path), no ssh, or not the
    first start since its boot (it may stand anywhere then, the boot's pose says nothing).
    (2026-12-19: the same map, the same dock, the same command - 3 starts of 6 landed in one and the same false place,
    33-36 cm and 12 degrees off, the others within 7 cm. It is chance, so a new boot and a new start cure it. The line
    used to be watched from the hub through awk, which holds a pipe's lines back: 11 s late, 58 cm off the dock.)"""
    out = (_ssh(f"perl - {since:.1f} {wait:.0f} {cm} {deg}", timeout=wait + 12, data=GUARD.encode()) or "").split()
    try:
        d, turn, x, y, yaw = (float(q) for q in out[:5])
    except ValueError:
        return None
    if out[5] != "-":
        log(f"vacuum: misplaced start: paused {out[6]} s after its relocation (answer {out[5]})")
    return (d, turn), (x, y, yaw), out[5] == "200"


def _valetudo():
    """Valetudo's map now, as bytes for a copy, or None."""
    try:
        return json.dumps(_vac()._call("/state/map", timeout=10)).encode()
    except Exception as e:
        log(f"vacuum map: Valetudo's map: {e}")
        return None


def _stash(fit=None, cov=None):
    """The run's files as <stamp>-run with its fit and coverage (approve() can make it the reference)."""
    note = json.dumps(dict({k: (fit or {}).get(k) for k in ("on_walls", "deg", "score", "anchors", "shift_cm")}, **(cov or {})),
                      ensure_ascii=False).replace("'", "")
    try:                                # no fit of its own: the one in use (it was drawn with it)
        v = _vac()
        al = json.dumps((fit or {}).get("align") or v._jread(v.AUTO, {}).get("align") or v.align() or {})
    except Exception:
        al = "{}"
    out = (_ssh(f"""set -e; D={B}/$(date +%Y%m%d-%H%M%S)-run; mkdir -p $D
for f in {FILES}; do [ -f {R}/$f ] && cp -p {R}/$f $D/; done
md5sum < $D/last_map | cut -c1-32 > $D/md5; echo '{note}' > $D/ok; echo '{al}' > $D/align.json; sync
echo $D""") or "").strip()
    if out:
        vm = _valetudo()
        if vm:
            _ssh(f"cat > {out}/valetudo_map.json", data=vm)
        _prune()
    return out.rsplit("/", 1)[-1] if out else None


def _wider(note, ref):
    """Did a run see more than the reference: a room it lacks, or 5 m2 more floor?"""
    rooms, floor = set(note.get("rooms") or []), note.get("floor_m2") or 0
    return bool(rooms - set(ref.get("rooms") or [])) or floor > (ref.get("floor_m2") or 0) + 5


def _prune(keep=3, wide=6):
    """The run copies kept: the newest `keep`, and the newest `wide` of those that saw more than the reference.
    (2026-12-11: the one run that had the kids' room, 12-08, was pushed out by three ordinary runs before the user
    could make it the reference - only the newest 3 were kept.)"""
    out = _ssh(f"""{REF}; echo "REF|$(head -c 600 $G/ok 2>/dev/null | tr -d '\\n|')"
for d in $(ls -1d {B}/*-run 2>/dev/null | sort -r); do echo "${{d##*/}}|$(head -c 600 $d/ok 2>/dev/null | tr -d '\\n|')"; done""")
    if not out:
        return
    ref, runs = {}, []
    for ln in out.splitlines():
        name, _, note = ln.partition("|")
        try:
            note = json.loads(note) if note.startswith("{") else {}
        except ValueError:
            note = {}
        if name == "REF":
            ref = note
        elif NAME.match(name):
            runs.append((name, note))
    drop, wides = [], 0
    for i, (name, note) in enumerate(runs):            # newest first
        if i < keep:
            continue
        if _wider(note, ref) and wides < wide:
            wides += 1
            continue
        drop.append(name)
    if drop:
        _ssh("rm -rf " + " ".join(f"{B}/{n}" for n in drop))
        log(f"vacuum map: old run copies dropped: {', '.join(drop)}")


def after_run():
    """From vacuum.watch() when a run ended on the dock: the run kept aside, the reference back in its head."""
    import threading

    def run():
        AFTER[0] = True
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
        finally:
            AFTER[0] = False
    AFTER[0] = True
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


LOAD_FAILED = [False]           # the last _restore: the files are back, SLAM did not load them


def restore():
    """Put the reference back and reboot the robot on its dock. -> the reference's name, or None. One at a time:
    a start from the dock and after_run may both ask for it (2026-12-09) - the second waits for the first."""
    if RESTORING[0]:
        t0 = time.time()
        while RESTORING[0] and time.time() - t0 < 300:
            time.sleep(2)
        return RESTORING[1] if len(RESTORING) > 1 else None
    RESTORING[0] = True
    try:
        name = _restore()
        if not name and LOAD_FAILED[0]:         # moved or its bin out while it booted (2026-12-29 20:43): once more
            log("vacuum map: one more reboot for the map")
            name = _restore()
        RESTORING[1:] = [name]
        return name
    finally:
        RESTORING[0] = False


def _restore():
    LOAD_FAILED[0] = False
    vm = _valetudo()                    # the map being replaced, kept with it for the page's history
    try:                                # and the fit it was drawn with: it can be made the reference again
        v = _vac()
        al = json.dumps((v._jread(v.AUTO, {}).get("align") or v.align() or {}))
    except Exception:
        al = "{}"
    # the map replaced is kept as <stamp>-lost only when no copy has it: after a run it is that run's copy, saved
    # a second earlier (2026-12-11: every run listed twice on the page, «заезд» and «вытеснена», the same map)
    out = (_ssh(f"""set -e; {REF}; [ -n "$G" ] || exit 4
M=$(md5sum < {R}/last_map | cut -c1-32)
if cat {B}/*/md5 2>/dev/null | grep -qx "$M"; then cat > /dev/null; else
L={B}/$(date +%Y%m%d-%H%M%S)-lost; mkdir -p $L
cat > $L/valetudo_map.json; [ -s $L/valetudo_map.json ] || rm $L/valetudo_map.json
for f in {FILES}; do [ -f {R}/$f ] && cp -p {R}/$f $L/; done
echo '{al}' > $L/align.json; [ -s $L/last_map ] && md5sum < $L/last_map | cut -c1-32 > $L/md5
fi
for f in {FILES}; do [ -f $G/$f ] && cp -p $G/$f {R}/; done; sync
ls -1d {B}/*-lost | sort | head -n -3 | xargs -r rm -rf
[ "$(md5sum < {R}/last_map | cut -c1-32)" = "$(cat $G/md5)" ] && echo $G && cat $G/align.json""", data=vm or b"") or "").strip().split("\n")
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
        LOAD_FAILED[0] = True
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
    """By hand only (the admin page «Карты», or the shell): a copy (`src`: its name, default the newest <stamp>-run)
    becomes the new reference - copied under a new name, the old reference stays.
        docker exec eva-brain python3 -c "from core import vacmapbak as m; print(m.approve())"
    -> (the new reference's name, None) or (None, why)."""
    if src and not NAME.match(src):
        return None, "нет такой копии"
    sel = f"S={B}/{src}" if src else f"S=$(ls -1d {B}/*-run 2>/dev/null | sort | tail -1)"
    out = (_ssh(f"""{sel}; [ -s "$S/last_map" ] || {{ echo nomap; exit 0; }}
[ -s "$S/align.json" ] && grep -q '"m"' $S/align.json || {{ echo nofit; exit 0; }}
D={B}/$(date +%Y%m%d-%H%M%S); cp -rp $S $D && md5sum < $D/last_map | cut -c1-32 > $D/md5 && rm -f $D/approved
echo "approved by hand from ${{S##*/}} (core/vacmapbak.approve)" > $D/approved && sync && echo $D""") or "").strip()
    if out == "nomap":
        return None, "в копии нет карты"
    if out == "nofit":
        return None, "у копии нет совмещения с планом"
    if not out:
        return None, "робот не ответил"
    name = out.rsplit("/", 1)[-1]
    log(f"vacuum map: {name} approved by hand as the reference (from {src or 'the newest run'})")
    return name, None


def copies():
    """The copies on the robot the page can show, newest first: [{name, kind: reference / approved / run / lost /
    zone, map, fit: a fit kept (approve() needs it), rooms, floor_m2}]. Copies without a picture are left out."""
    out = _ssh(f"""{REF}; for d in $(ls -1d {B}/*/ | sort -r); do d=${{d%/}}; n=${{d##*/}}
k=other; [ -f $d/approved ] && k=approved; [ "$d" = "$G" ] && k=reference
case $n in *-run) k=run;; *-lost) k=lost;; *-zone) k=zone;; esac
m=0; [ -s $d/valetudo_map.json ] && m=1; f=0; [ -s $d/align.json ] && grep -q '"m"' $d/align.json && f=1
echo "$n|$k|$m|$f|$(head -c 600 $d/ok 2>/dev/null | tr -d '\n|')"; done""") or ""
    res = []
    for ln in out.splitlines():
        p = ln.split("|", 4)
        if len(p) < 5 or not NAME.match(p[0]) or p[2] != "1":
            continue                    # no picture: nothing to look at or choose (user, 2026-12-07)
        try:
            note = json.loads(p[4]) if p[4].startswith("{") else {}
        except ValueError:
            note = {}
        res.append({"name": p[0], "kind": p[1], "map": p[2] == "1", "fit": p[3] == "1",
                    "rooms": note.get("rooms"), "floor_m2": note.get("floor_m2")})
    return res


def copy_map(name):
    """A copy's Valetudo map and fit -> (map dict, align or None)."""
    if not NAME.match(name or ""):
        raise ValueError("нет такой копии")
    out = _ssh(f"cat {B}/{name}/valetudo_map.json && echo && echo ===FIT=== && cat {B}/{name}/align.json 2>/dev/null")
    if not out or "===FIT===" not in out:
        raise ValueError("у этой копии нет картинки карты")
    m, al = out.split("===FIT===", 1)
    try:
        al = json.loads(al.strip() or "{}")
    except ValueError:
        al = {}
    return json.loads(m), (al if al.get("m") else None)

"""The robot vacuum, through Valetudo's local REST API (a rooted robot, no vendor cloud).

The one exception to "no writes to the smart home" (user, 2026-12-06): the vacuum may be started,
paused, stopped, sent home and asked to call out - on a direct command (voice, Telegram, Claude's
tool) or a scenario. Nothing else in the house is driven.

The private profile:

    "services": {"vacuum": "http://192.168.0.40"}           Valetudo's address (no default)
    "vacuum": {"zones": {"зал": [[x1, y1, x2, y2]],          rooms as rectangles in Valetudo's map
                         "кухня": [[...], [...]]},           coordinates (cm), up to 5 per room
               "names": {"гостиная": "зал"}}                 what else a room is called

Rooms and places come from the home's plan (2026-12-06): the admin page «Пылесос» keeps
/var/lib/eva/vacuum.json - {"places": [{"name": "стол", "room": "зал", "x", "y", "r"}], "areas": [{"name":
"кухня", "poly": [[x, y], ...]}], "align": the manual fit, "names": {"гостиная": "зал"}} in plan metres; the
rooms of the plan itself (wifi-sense /home) count too. «пропылесось вокруг стола в зале» = a square round the
place, «убери зал» = the room's outline cut into rectangles (core/vacmap.py) - all local, no paid API.
The robot's map moves with its dock: watch() lays every new map on the plan by itself (vacuum-align.json).
Without a plan fit the profile's zones above (corners read off Valetudo's zone editor) still work. The voice (router intent vacuum), Telegram (commands.json
action "vacuum") and Claude (tool vacuum) all come here; each answer is one short line, the robot
itself speaks too."""
import json
import math
import os
import re
import threading
import time
import urllib.request

from core import profile, vacmapbak, vacrescue, vacslip, vacvoice
from core.util import log

ACTIONS = ("start", "pause", "stop", "home", "status", "locate")
STATUS = {"idle": "стоит без дела", "docked": "на базе", "cleaning": "убирает", "returning": "едет на базу",
          "paused": "на паузе", "error": "в ошибке", "manual_control": "на ручном управлении", "moving": "едет в точку"}
BATTERY = {"charging": "заряжается", "charged": "заряжен", "discharging": ""}
# Roborock's error codes in words: Valetudo gives this robot (gen1) no description, only the vendor code
# (2026-12-07: «cleaning -> error» in the journal and nobody knew it was 16, tilted on a thick rug)
ERRORS = {"1": "лидар не крутится", "2": "бампер зажат", "3": "колесо в воздухе: его подняли или оно висит",
          "4": "датчики обрыва: под ним тёмное или край", "5": "основная щётка: намоталось или застряла",
          "6": "боковая щётка: намоталось", "7": "колесо заклинило", "8": "застрял среди препятствий",
          "9": "нет контейнера", "10": "фильтр", "11": "магнитная лента", "12": "мало заряда",
          "13": "не заряжается", "14": "батарея", "15": "датчик стены грязный",
          "16": "стоит наклонно: наехал на что-то и перекосился", "17": "боковая щётка", "18": "вентилятор",
          "19": "база без питания", "21": "лидар зажат или закрыт", "22": "контакты базы грязные",
          "23": "не находит базу", "24": "запретная зона"}


def error_words(code):
    code = str(code or "")
    return f"{ERRORS[code]} (ошибка {code})" if code in ERRORS else f"ошибка {code}" if code else ""


def conf():
    return dict(getattr(profile, "_P", {}).get("vacuum") or {})


def url():
    try:
        return (profile.service("vacuum") or "").rstrip("/")
    except KeyError:
        return ""


def _call(path, body=None, timeout=6):
    req = urllib.request.Request(url() + "/api/v2/robot" + path, method="PUT" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError:
        return raw                  # PUTs answer a plain "OK"


def state():
    """-> {"status", "flag", "battery", "battery_flag", "error"} from the robot."""
    out = {}
    for a in _call("/state/attributes"):
        c = a.get("__class")
        if c == "StatusStateAttribute":
            out["status"], out["flag"] = a.get("value"), a.get("flag")
            md = a.get("metaData") or {}
            err = md.get("error") or {}
            out["error"] = md.get("error_description") or (err.get("message") if isinstance(err, dict) else err) or ""
            code = (a.get("error") or {}).get("vendorErrorCode") if isinstance(a.get("error"), dict) else None
            if out["status"] == "error" and code is not None:
                out["code"] = str(code)
                out["error"] = out["error"] or error_words(code)
        elif c == "BatteryStateAttribute":
            out["battery"], out["battery_flag"] = a.get("level"), a.get("flag")
    return out


BASIC = "/capabilities/BasicControlCapability"


def _pause_then(st):
    """Pause first where the firmware refuses the next command (gen1, seen in its state machine 2026-12-11):
    in Zoning it ignores Home («Invalid Event RE_App_Home for current state [Zoning]»), in BackToDock it ignores
    Stop - Pause is taken in both, and from Pause both a zone and Home are. -> the status after the pause."""
    if st not in ("cleaning", "moving", "returning"):
        return st
    _call(BASIC, {"action": "pause"})
    for _ in range(8):
        time.sleep(1)
        st = state().get("status")
        if st in ("paused", "idle", "docked", "error"):
            break
    return st


def send_home():
    """Home from any state: a zone ignores a bare Home and kept cleaning (2026-12-11, tried live) - paused first."""
    _pause_then(state().get("status"))
    _call(BASIC, {"action": "home"})
    vacslip.ensure("returning")             # its watch takes it round the dock's corner (vacdock.round_corner)


def _say_state(s):
    line = f"Пылесос {STATUS.get(s.get('status'), s.get('status') or 'молчит')}"
    if s.get("status") == "error" and s.get("error"):
        line += f": {s['error']}"
    if s.get("battery") is not None:
        b = BATTERY.get(s.get("battery_flag") or "", "")
        line += f", батарея {s['battery']}%" + (f", {b}" if b and s.get("status") == "docked" else "")
    if s.get("status") in ("cleaning", "paused"):
        try:
            st = {d["type"]: d["value"] for d in _call("/capabilities/CurrentStatisticsCapability")}
            if st.get("area"):
                line += f", убрал {st['area'] / 10000:.0f} м² за {st.get('time', 0) // 60} мин"
        except Exception:
            pass
    return line + "."


ENDING = re.compile(r"(?:иями|ями|ами|ого|его|ому|ему|ыми|ими|ая|яя|ую|юю|ой|ей|ий|ый|ое|ее|ые|ие|ом|ем|ам|ям|ах|ях"
                    r"|ов|ев|ых|их|ым|им|[аеиоуыэюяйь])$")


def _base(w):
    """A word without its case ending and the vowel that comes and goes: «ковра» / «ковёр» -> «ковр», «канареек» /
    «канарейки» -> «канарк», «столиком» / «стол» -> «стл», «Машиной» / «Маши» -> «маш»."""
    w = w.lower().replace("ё", "е")
    cut = ENDING.sub("", w)
    w = cut if len(cut) >= 3 else w
    for tail, left in (("ик", 4), ("ин", 3)):
        if w.endswith(tail) and len(w) - 2 >= left:
            w = w[:-2]
    return re.sub(r"[еойь]+(?=[^аеиоуыэюяйь]$)", "", w)


def _same_word(said, name):
    """`said` is a form of `name`. Not by the first four letters (2026-12-13: the ear wrote «столько нареек» for the
    canaries, «столько» was taken for the area «стол» and the robot went to the table)."""
    return len(said) >= 3 and _base(said) == _base(name)


def room(said):
    """A room as said («зал», «в зале», «на кухне») -> (its name, its rectangles) or (None, None)."""
    zones = {k.lower(): v for k, v in (conf().get("zones") or {}).items() if not k.startswith("_")}
    names = {k.lower(): v.lower() for k, v in (conf().get("names") or {}).items() if not k.startswith("_")}
    for w in re.findall(r"\w+", (said or "").lower()):
        for n in list(zones) + list(names):
            if _same_word(w, n):
                k = names.get(n, n)
                if k in zones:
                    return k, zones[k]
    return None, None


def _zone_body(rects):
    zones = []
    for x1, y1, x2, y2 in rects[:5]:
        x1, x2, y1, y2 = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
        zones.append({"points": {"pA": {"x": x1, "y": y1}, "pB": {"x": x2, "y": y1},
                                 "pC": {"x": x2, "y": y2}, "pD": {"x": x1, "y": y2}}})
    return {"action": "clean", "zones": zones, "iterations": 1}


PAGE = "/var/lib/eva/vacuum.json"          # the admin page's places, areas, manual fit
AUTO = "/var/lib/eva/vacuum-align.json"    # the fit found by watch()
GOOD = profile.tune("vacuum.good_fit", 0.55)   # (old fits) share of the robot's walls on the plan's walls


def trusted(r):
    """A fit found by itself to be used: walls on walls, hardly any floor on walls, and no other pose near as
    good (vacmap.register). Furniture keeps on_walls low (44 % on the first run, 2026-12-06) - not the test."""
    if "fit" not in r:
        return r.get("on_walls", 0) >= GOOD
    return (r["fit"] >= profile.tune("vacuum.fit_min", 0.3)
            and r.get("floor_bad", 1) <= profile.tune("vacuum.floor_bad_max", 0.04)
            and r.get("margin", 0) >= profile.tune("vacuum.fit_margin", 1.15))
_cache = {}


def _jread(path, default):
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return default
    hit = _cache.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
    except (OSError, ValueError):
        return default
    _cache[path] = (mt, v)
    return v


def page():
    return _jread(PAGE, {})


def home():
    """The home's plan (wifi-sense /home), kept 10 minutes."""
    hit = _cache.get("home")
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        with urllib.request.urlopen(profile.service("sense") + "/home", timeout=5) as r:
            h = json.loads(r.read())
    except Exception as e:
        log(f"vacuum: no plan: {e}")
        return hit[1] if hit else None
    _cache["home"] = (time.time(), h)
    return h


def align():
    """The fit robot <- plan in use: the newer of the manual one (page) and the found one (watch); a manual one
    made on this very map stays until the robot draws a new one (a new run: the dock may have moved)."""
    man, auto = page().get("align"), _jread(AUTO, {})
    fresh = not man or (auto.get("at", 0) > man.get("at", 0) and (not man.get("map") or auto.get("nonce") != man["map"]))
    if auto.get("align") and trusted(auto) and fresh:
        return auto["align"]
    return man if man and man.get("m") else None


def _stem_hit(words, name):
    """Every word of the name said, in any case: «зале» / «зал», «комнату Маши» / «комната Маши» (not any
    «комнату» alone)."""
    parts = re.findall(r"\w+", name.lower())
    return bool(parts) and all(any(_same_word(w, n) for w in words) for n in parts)


def _names():
    """Every name a person may say: the page's places and areas, the plan's rooms."""
    pg = page()
    out = [x["name"] for x in (pg.get("places") or []) + (pg.get("areas") or []) + ((home() or {}).get("rooms") or [])]
    return list(dict.fromkeys(out))


def _misheard(text):
    """The one long name the ear broke: «столько нареек» -> «канарейки». The letters of the phrase without its
    spaces against the name without its ending: one wrong letter in seven, two in eight. Short names are not
    guessed, nor a phrase near two of them. -> a name or ""."""
    words = re.findall(r"\w+", (text or "").lower().replace("ё", "е"))
    letters = "".join(words)
    hits = []
    for name in _names():
        n = ENDING.sub("", name.lower().replace("ё", "е"))
        if len(n) < 7 or not n.isalpha() or _stem_hit(words, name):     # said right: targets() had its reasons
            continue
        row = [0] * (len(letters) + 1)          # edit distance to the nearest piece of the phrase
        for i, a in enumerate(n, 1):
            prev, row[0] = row[0], i
            for j, b in enumerate(letters, 1):
                prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (a != b))
        if min(row) <= len(n) // 4:
            hits.append(name)
    return hits[0] if len(hits) == 1 else ""


START_WORDS = re.compile(r"пылес|убер|убир|уборк|чист|подмет|подмест|запус|старт|начн|начин|продолж|отправ|поезж|поехал")


def meant(text, r):
    """Is a phrase without her name, in a talk going on, a command to the robot? Only a start is doubted: it must
    have a word of cleaning, the robot's name or a place she knows. (2026-12-24 23:34, right after «отправь …
    убрать»: «сейчас взбесится собака», said to somebody else, came from the router as a start at «собака», and she
    read out the whole list of places at night.)"""
    if r.get("action") != "start":
        return True
    low = (text or "").lower().replace("ё", "е")
    name = (conf().get("name") or "").lower().replace("ё", "е")
    if START_WORDS.search(low) or len(name) >= 4 and re.search(r"\b" + re.escape(name[:5]), low):
        return True
    return bool(targets(low) or _misheard(low) or room(low)[1])


def _unknown(where):
    known = ", ".join(dict.fromkeys(_names() + [k for k in (conf().get("zones") or {}) if not k.startswith("_")]))
    return f"Не знаю, где у пылесоса «{where}»." + (f" Знаю: {known}." if known else " Могу убрать всю квартиру.")


def targets(where):
    """What to clean, by the plan, in the order said: «вокруг стола в зале» -> [the place], «коридор, зал, кухню»
    -> [three rooms] (2026-12-09: only the corridor was cleaned of three - the first hit was taken); each
    {"kind": place | area | room, "name", "poly" or "x", "y", "r", "room"}. An own area hides the plan's room of
    the same name."""
    words = re.findall(r"\w+", (where or "").lower())
    if not words:
        return []
    pg, h = page(), home() or {}
    names = {k.lower(): v.lower() for k, v in {**(conf().get("names") or {}), **(pg.get("names") or {})}.items()
             if not k.startswith("_")}
    words += [names[w] for w in list(words) if w in names]
    areas = [dict(a, kind="area") for a in pg.get("areas") or [] if a.get("poly")]
    taken = {a["name"].lower() for a in areas}
    rooms = [dict(r, kind="room") for r in h.get("rooms") or [] if r.get("poly") and r["name"].lower() not in taken]
    spaces = [a for a in areas + rooms if _stem_hit(words, a["name"])]
    places = [p for p in pg.get("places") or [] if _stem_hit(words, p["name"])]
    # the whole name and nothing else (a click on the page's plan, 2026-12-26): that one only, whatever other names
    # its words hold
    whole = (where or "").strip().lower()
    if not any(p["name"].lower() == whole for p in places):
        exact = [a for a in spaces if a["name"].lower() == whole]
        if exact:
            return [{"kind": exact[0]["kind"], "name": exact[0]["name"], "poly": exact[0]["poly"]}]
    else:
        places = [p for p in places if p["name"].lower() == whole]
    if places:
        # «стол в зале» when there is a table in the kitchen too: the room said picks it
        inroom = [p for p in places if any(_stem_hit([sp["name"].lower()], p.get("room") or "") for sp in spaces)]
        p = (inroom or places)[0]
        return [{"kind": "place", "name": p["name"], "room": p.get("room") or "", "x": p["x"], "y": p["y"],
                 "r": float(p.get("r") or 0.5)}]
    if any(w in ("вокруг", "около", "возле", "рядом") for w in words):
        # «возле канареек»: an area of its own name drawn there; with none marked not the whole room round it -
        # said back instead
        own = {r["name"].lower() for r in h.get("rooms") or []}
        spaces = [a for a in spaces if a["kind"] == "area" and a["name"].lower() not in own]

    def said_at(name):
        n = re.findall(r"\w+", name.lower())[0]
        return min((i for i, w in enumerate(words) if _same_word(w, n)), default=len(words))
    return [{"kind": sp["kind"], "name": sp["name"], "poly": sp["poly"]} for sp in sorted(spaces, key=lambda a: said_at(a["name"]))]


def target(where):
    """The first of targets() or None."""
    t = targets(where)
    return t[0] if t else None


def zones_for(t, al, anc=()):
    """A target -> rectangles in the robot's cm; the fit pulled locally by the anchors near it (vacmap.local)."""
    from core import vacmap
    box = [[t["x"] - t["r"], t["y"] - t["r"]], [t["x"] + t["r"], t["y"] + t["r"]]] if t["kind"] == "place" else t["poly"]
    al, t["anchors"] = vacmap.local(al, list(anc), box)
    if t["kind"] == "place":
        # a square round the place, as wide as the place itself plus the robot's reach round it
        cx, cy = vacmap.apply(al, [[t["x"], t["y"]]])[0]
        half = (t["r"] + 0.45) * abs(al["m"][0] ** 2 + al["m"][2] ** 2) ** .5
        return [[round(cx - half), round(cy - half), round(cx + half), round(cy + half)]]
    # the plan's built-ins are not floor: the zone stops `vacuum.builtin_margin` m short of them (2026-12-07: he
    # drove into the corridor's shoe cabinet - its floor is open under the doors). The zone's edge holds the
    # robot's centre, so its radius comes on top (2026-12-09: the centre ran along the edge 10 cm off the cabinet,
    # the body 7 cm under it, poking at it again and again)
    return vacmap.rects(t["poly"], al, holes=_builtins_of(t["poly"]), margin_m=profile.tune("vacuum.builtin_margin", 0.10)
                        + profile.tune("vacuum.radius", 0.175), cuts=[a["poly"] for a in _room_areas() if a["name"] != t["name"]])


def _builtins_of(poly):
    """The plan's built-ins on this side of the walls: in the target's outline or in a plan room it shares floor
    with. The margin reaches through a wall otherwise (2026-12-09: the nursery's wardrobe, 15 cm behind the
    corridor's wall, cut 15 cm off the corridor along the dock's line)."""
    from core import vacmap
    h = home() or {}
    near = [r["poly"] for r in h.get("rooms") or [] if r.get("poly") and vacmap.overlap_m2(r["poly"], poly) > 0.1]
    out = []
    for b in h.get("builtins") or []:
        if not b.get("poly"):
            continue
        cx, cy = (sum(x for x, _ in b["poly"]) / len(b["poly"]), sum(y for _, y in b["poly"]) / len(b["poly"]))
        if vacmap.inside(poly, cx, cy) or any(vacmap.inside(r, cx, cy) for r in near):
            out.append(b["poly"])
    return out


def _room_areas():
    """The page's areas that replace a plan room of the same name: their floor is theirs alone - the other rooms
    leave it out (2026-12-09: «зал» of the plan reaches into the corridor by the dock, and a run of the hall
    cleaned the corridor again). An area of its own name (a carpet) stays part of the room round it."""
    rooms = {r["name"].lower() for r in (home() or {}).get("rooms") or []}
    return [a for a in page().get("areas") or [] if a.get("poly") and a["name"].lower() in rooms]


def plan_jobs(where):
    """-> (targets, jobs [(name said, rectangles)], a line why not) for «what to clean». The robot takes at most
    `MAX_ZONES` rectangles at a time: rooms that fit go together, the rest one after another (chain())."""
    ts = targets(where)
    if not ts:
        return [], [], ""
    al = align()
    if not al:
        return ts, [], "Карта пылесоса ещё не совмещена с планом: пусть он сначала раз уберёт всю квартиру."
    try:
        from core import vacmap
        anc = vacmap.anchors(home(), vacmap.decode(_call("/state/map", timeout=8)), al)
    except Exception as e:
        log(f"vacuum: anchors: {e}")
        anc = []
    jobs = []
    for t in ts:
        z = zones_for(t, al, anc)
        if not z:
            return ts, [], f"Не получилось построить зону для «{t['name']}»."
        for i in range(0, len(z), MAX_ZONES):
            part = z[i:i + MAX_ZONES]
            if jobs and len(jobs[-1][1]) + len(part) <= MAX_ZONES and i == 0:
                jobs[-1] = (jobs[-1][0] + ", " + _said(t), jobs[-1][1] + part)
            else:
                jobs.append((_said(t), part))
    return ts, jobs, ""


def plan_zones(where):
    """-> (the first target, all rectangles, a line why not): the admin page's preview."""
    ts, jobs, why = plan_jobs(where)
    return (ts[0] if ts else None), [r for _, z in jobs for r in z], why


def all_zones():
    """-> ([{"name", "kind": area | room, "rects"}], a line why not): every zone a room's name would give, for the
    admin page to draw them all (user, 2026-12-07: «зоны где-то в json, на странице их не видно»). An own area
    hides the plan's room of the same name, as in target()."""
    al = align()
    if not al:
        return [], "Карта пылесоса ещё не совмещена с планом."
    from core import vacmap
    try:
        anc = vacmap.anchors(home(), vacmap.decode(_call("/state/map", timeout=8)), al)
    except Exception as e:
        log(f"vacuum: anchors: {e}")
        anc = []
    areas = [dict(a, kind="area") for a in page().get("areas") or [] if a.get("poly")]
    taken = {a["name"].lower() for a in areas}
    rooms = [dict(r, kind="room") for r in (home() or {}).get("rooms") or [] if r.get("poly") and r["name"].lower() not in taken]
    out = []
    for t in areas + rooms:
        t = {"kind": t["kind"], "name": t["name"], "poly": t["poly"]}
        out.append({"name": t["name"], "kind": t["kind"], "rects": zones_for(t, al, anc)})
    return out, ""


MAX_ZONES = 5          # Valetudo ZoneCleaningCapability/properties: zoneCount max 5 (rockrobo v1)


def _zone_rects(rects):
    return {"action": "clean", "iterations": 1, "zones": [
        {"points": {"pA": {"x": x1, "y": y1}, "pB": {"x": x2, "y": y1}, "pC": {"x": x2, "y": y2}, "pD": {"x": x1, "y": y2}}}
        for x1, y1, x2, y2 in rects[:5]]}


def _said(t):
    return (f"вокруг места «{t['name']}»" + (f" ({t['room']})" if t.get("room") else "")) if t["kind"] == "place" \
        else t["name"]


# ---- the fit found by itself: every new map of the robot laid on the plan ----
_watch = {"started": False, "nonce": None, "walls": 0, "last": None}


def fit_now(force=False, grow=50):
    """Lay the robot's current map on the plan; saved when it holds (an untrusted one leaves the last good fit
    in use: the dock most likely stayed). `grow`: wall pixels the same map must gain to be fitted again.
    -> the result or None."""
    from core import vacmap
    h = home()
    if not h or not url():
        return None
    d = vacmap.decode(_call("/state/map", timeout=10))
    n = sum(r[2] for r in d["walls"])
    if d["default"] or n < 150:
        return None
    if not force and d["nonce"] == _watch["nonce"] and n - _watch["walls"] < grow:
        return None
    t0 = time.time()
    res = vacmap.register(h, d, fixed=profile.tune("vacuum.scale", 0.0) or None)
    _watch.update(nonce=d["nonce"], walls=n)
    if not res:
        return None
    res.update(at=time.time(), nonce=d["nonce"], walls=n, secs=round(time.time() - t0, 1))
    res["trusted"] = trusted(res)
    _watch["last"] = res
    log(f"vacuum: map fit on the plan: {res['on_walls']:.0%} of {n} wall pixels on walls, floor on walls "
        f"{res['floor_bad']:.0%}, margin {res['margin']}, scale {res.get('scale', 1)}, turn {res['deg']}°{' mirrored' if res['mirror'] else ''}, "
        f"{res['secs']} s" + ("" if res["trusted"] else " - not trusted"))
    old, keep = _jread(AUTO, {}), True       # res["trusted"]: its quality; keep: whether it replaces the fit in use
    if res["trusted"] and old.get("pinned"):
        # the reference's fit stays: the robot always leaves the dock with the reference map (core/vacmapbak.py);
        # a fit of the map as it grows only tells how far it would move the plan
        import numpy as np
        dx, dy = np.subtract(res["align"]["t"], old["align"]["t"])
        log(f"vacuum: map fit not used: the reference fit is pinned (this one is {math.hypot(dx, dy):.0f} cm off it)")
        keep = False
    elif res["trusted"] and old.get("nonce") == res["nonce"] and old.get("score", 0) > res.get("score", 0):
        # the same map fitted again came out worse: the better fit stays (2026-12-07: after the carpet a refit of
        # the same map slid 12 cm sideways on 3 anchors, score 0.485 against 0.521, and replaced the good one)
        log(f"vacuum: map fit kept: the same map fitted worse ({res.get('score')} < {old.get('score')})")
        keep = False
    if res["trusted"] and keep:
        try:
            with open(AUTO + ".tmp", "w", encoding="utf-8") as f:
                json.dump(res, f)
            os.replace(AUTO + ".tmp", AUTO)
        except OSError as e:
            log(f"vacuum: {e}")
    return res


def watch():
    """Background: the map is fitted again as it grows during a run (by a quarter) and after it (back on the
    dock) - the dock may have been moved, and the robot's frame with it."""
    if _watch["started"] or not url():
        return
    _watch["started"] = True

    def run():
        last, stood = None, None
        while True:
            try:
                s = state()
                st = s.get("status")
                if last is None:
                    log(f"vacuum: status at the brain's start: {st}" + (f" ({s['flag']})" if s.get("flag") not in (None, "none") else "")
                        + f", battery {s.get('battery')}%")
                    vacslip.recover(st)
                    chain_resume(st)
                    if st == "docked" and vacmapbak.in_head() is False:
                        # came home while the brain was down (a deploy): the run's end on the dock was never done
                        # - the reference map would not be in its head at the next start (2026-12-11)
                        log("vacuum: docked without the reference map at the brain's start - the run's end done now")
                        vacmapbak.after_run()
                # paused / idle off its dock with nobody's command: a red line on the page (2026-12-07: a brain
                # deploy left it paused mid-carpet and the journal said nothing)
                if st in ("paused", "idle"):
                    stood = stood or time.time()
                    if stood > 0 and time.time() - stood > 180 and vacrescue._job["cmd_at"] < stood:
                        log(f"vacuum: left standing off the dock ({st}) for {int((time.time() - stood) / 60)} min, nobody stopped it")
                        stood = -1
                else:
                    stood = None
                if st != last and last is not None:      # the page's journal (admin «Пылесос»: eva_log)
                    log(f"vacuum: status {last} -> {st}" + (f" ({s['flag']})" if s.get("flag") not in (None, "none") else "")
                        + f", battery {s.get('battery')}%" + (f", error: {s['error']}" if s.get("error") else ""))
                if vacrescue.HOLD[0]:           # a start's wake, or a misplaced one done again: its map, its dock are there
                    last = "docked" if st == "manual_control" else st       # else its dock after it looks like a run's end
                    time.sleep(20)
                    continue
                # idle -> docked: put there by hand, or by the rescue between two polls (2026-12-19: the run's
                # turned map stayed in its head)
                if st == "docked" and (last not in (None, "docked", "idle") or last == "idle" and vacmapbak.in_head() is False):
                    vacmapbak.after_run()       # the run kept aside, the reference map back in its head
                elif st == "idle" and last not in (None, "docked", "idle"):
                    fit_now()
                elif last is None:
                    fit_now()
                elif st == "cleaning":
                    fit_now(grow=max(150, _watch["walls"] // 4))
                vacrescue.check(last, st)       # stuck off its dock: Eva takes it over (core/vacrescue.py)
                vacslip.ensure(st)              # wheels spinning in one place: Eva drives it out (core/vacslip.py)
                vacvoice.keep_mute()
                last = st
            except Exception as e:
                last = None if last is None else last
                if "timed out" not in str(e):
                    log(f"vacuum watch: {e}")
            time.sleep(60)
    threading.Thread(target=run, daemon=True, name="vacuum-watch").start()


def busy():
    """Eva drives the robot now (out of a slip) or reboots it with its map put back: brain /health "busy", so a
    deploy waits (2026-12-07: a brain deploy cut an escape off the carpet halfway, the robot left paused)."""
    return bool(vacslip._st.get("busy") or vacmapbak.RESTORING[0] or vacmapbak.AFTER[0] or vacrescue.HOLD[0])


def _from_dock(st, what, go):
    """Run go() - a start - with the reference map in its head when it leaves the dock (core/vacmapbak.py; user,
    2026-12-07: «с базы он должен всегда стартовать с эталонной картой в голове») and its place on it checked
    (vacrescue.wake, ~15 s). Not in its head: the reference goes back first (a reboot, ~2 min). -> the line for the person."""
    if st == "docked":
        asked, head = time.time(), vacmapbak.in_head()

        def later():
            try:
                if not vacrescue.wake(what, asked):
                    go()
            except Exception as e:
                log(f"vacuum: start from the dock: {e}")
                vacrescue._tell(f"{conf().get('name') or 'Пылесос'} не поехал убирать {what}: не отвечает.")
        threading.Thread(target=later, daemon=True, name="vacuum-dock-start").start()
        if head is False:
            return f"Пылесос сначала вспомнит карту, это минуты две, и поедет убирать: {what}."
        return f"Пылесос сверится с картой и секунд через двадцать поедет убирать: {what}."
    go()
    return f"Пылесос поехал убирать: {what}."


_chain = {"jobs": [], "at": 0.0, "thread": None, "ended": None}     # ended: (when, [rooms left undone])
CHAIN = "/var/lib/eva/vacuum-chain.json"    # the rooms still to go: a brain restart mid-run keeps them


def _chain_save():
    try:
        with open(CHAIN + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"jobs": _chain["jobs"], "at": _chain["at"]}, f, ensure_ascii=False)
        os.replace(CHAIN + ".tmp", CHAIN)
    except OSError as e:
        log(f"vacuum: {e}")


def chain_busy():
    """Rooms still to go, or the chain deciding on the next one (core/cmdplan.py waits for the run's end)."""
    return bool(_chain["jobs"]) or bool(_chain["thread"] and _chain["thread"].is_alive()) or vacrescue.HOLD[0]


def _chain_go():
    if _chain["jobs"] and not (_chain["thread"] and _chain["thread"].is_alive()):
        _chain["thread"] = threading.Thread(target=chain, daemon=True, name="vacuum-chain")
        _chain["thread"].start()


def chain_resume(status):
    """At the brain's start: rooms left waiting by the brain before (a deploy mid-run, 2026-12-09) go on while the
    robot is still at its zones."""
    d = _jread(CHAIN, {})
    if d.get("jobs") and status in ("cleaning", "moving", "returning") and time.time() - d.get("at", 0) < 3 * 3600:
        _chain.update(jobs=[(n, z) for n, z in d["jobs"]], at=time.time())
        log(f"vacuum: rooms still to go after a restart: {', '.join(n for n, _ in _chain['jobs'])}")
        _chain_go()


def _job_start(jobs, verify=True):
    """Send the first of `jobs` [(name, rects)] to the robot, the rest wait for chain(). verify: the 30 s check
    with its Telegram line - off where chain() checks the start itself and has a way on after a failure."""
    name, z = jobs[0]
    body = _zone_rects(z)
    _call("/capabilities/ZoneCleaningCapability", body)
    vacslip.zone(z, name)
    log(f"vacuum: zones for {name}: {z}" + (f"; then {', '.join(n for n, _ in jobs[1:])}" if jobs[1:] else ""))
    if verify:
        vacrescue.verify_start(name, again=lambda: _call("/capabilities/ZoneCleaningCapability", body))
    _chain.update(jobs=list(jobs[1:]), at=time.time())
    _chain_save()
    _chain_go()


def _next_room(jobs, st):
    """Send the next room while the robot heads home: the firmware refuses a zone in BackToDock and Valetudo still
    says ok (2026-12-09: «Invalid Event RE_App_ZonedClean for current state [BackToDock]», the kitchen never
    started). It is paused first - Stop is refused in BackToDock too (2026-12-10: the hall never started after
    the corridor, the stop did nothing), Pause is taken and a zone from Pause starts (tried live 2026-12-11).
    -> True when it cleans; the start is checked here, so the 30 s check only from the dock."""
    for _ in range(2):
        st = _pause_then(st)
        if st == "docked" and vacrescue.wake(jobs[0][0], time.time()):
            return False
        _job_start(jobs, verify=st == "docked")
        for _ in range(10):
            time.sleep(2)
            st = state().get("status")
            if st in ("cleaning", "moving"):
                return True
        log(f"vacuum: next room {jobs[0][0]} did not start ({st})")
    return False


def chain():
    """Background, while rooms wait: the robot heads home when its zones are done - the next room is sent then,
    from where it is (the watch's minute poll is too slow: from the corridor it would be docked already). Docked
    after all: the next room after the reference map is back (vacmapbak.after_run). Dropped on anybody's command
    (vacrescue.cancel), a low battery (it went to charge), the robot standing idle / in error for long, or after
    an error: a trip home then is the rescue's, not the room's end."""
    bad, stood, from_dock = False, None, False
    while _chain["jobs"]:
        time.sleep(2)
        left = ", ".join(n for n, _ in _chain["jobs"])
        if vacrescue._job["cmd_at"] > _chain["at"]:
            log(f"vacuum: rooms left undone after a command: {left}")
            break
        if vacrescue.HOLD[0]:           # this room's start is being done again (a misplaced robot): not its end
            stood = None
            continue
        try:
            s = state()
        except Exception:
            continue
        st = s.get("status")
        if st in ("returning", "docked"):
            if bad:
                log(f"vacuum: rooms left undone, it went home after an error: {left}")
                break
            if (s.get("battery") or 0) < profile.tune("vacuum.chain_battery", 30):
                log(f"vacuum: rooms left undone, battery {s.get('battery')}%: {left}")
                break
            if st == "returning" and from_dock:
                continue                # sent home for the next room: it starts from the dock
            if st == "docked":
                # after_run keeps the run and puts the reference back (a reboot): the next room waits for it
                time.sleep(40)
                t0 = time.time()
                while time.time() - t0 < 300 and (vacmapbak.RESTORING[0] or vacmapbak.in_head() is False):
                    time.sleep(5)
                if vacrescue._job["cmd_at"] > _chain["at"] or state().get("status") != "docked":
                    log(f"vacuum: rooms left undone, it did not stay on the dock: {left}")
                    break
            jobs = list(_chain["jobs"])
            try:
                ok = _next_room(jobs, st)
            except Exception as e:
                log(f"vacuum: next room {jobs[0][0]}: {e}")
                ok = False
            if not ok and st != "docked" and not from_dock:
                # not taken on its way: home, and the room from the dock once the reference map is back in its
                # head - one way more before giving up (2026-12-10: the hall dropped at the first refusal)
                _chain.update(jobs=jobs)
                _chain_save()
                from_dock = True
                try:
                    send_home()
                    log(f"vacuum: next room {jobs[0][0]} from the dock instead")
                    continue
                except Exception as e:
                    log(f"vacuum: home for the next room: {e}")
            if not ok:
                vacrescue._tell(f"{conf().get('name') or 'Пылесос'} не поехал убирать {left}.")
                break
            bad, stood, from_dock = False, None, False
            continue
        if st in ("idle", "error", "paused"):
            # idle in the middle: a way out (vacslip) hands it back in seconds; error: the rescue's
            bad = bad or st == "error"
            stood = stood or time.time()
            if time.time() - stood > 900:
                log(f"vacuum: rooms left undone, standing {st}: {left}")
                break
        else:
            stood = None
    _chain["ended"] = (time.time(), [n for n, _ in _chain["jobs"]])
    _chain["jobs"] = []
    _chain_save()


def _after_map(where):
    """A start asked while the robot gets its reference map back after a run (a reboot, ~1.5 min): kept and done
    when the map is in - not refused (2026-12-11: «пропылесось ковер» 4 s before the map loaded got «через пару минут
    можно» and was lost). The zones are planned then, on the loaded map; any command meanwhile drops it."""
    if where and not targets(where) and not room(where)[1]:
        return _unknown(where)
    vacrescue.cancel()
    asked = time.time()

    def later():
        t0 = time.time()
        while (vacmapbak.RESTORING[0] or vacmapbak.AFTER[0]) and time.time() - t0 < 360:
            time.sleep(2)
        time.sleep(3)
        if vacrescue._job["cmd_at"] > asked:
            log(f"vacuum: the start asked while it recalled its map dropped: another command since")
            return
        log(f"vacuum: the start asked while it recalled its map: {act('start', where)}")
    threading.Thread(target=later, daemon=True, name="vacuum-after-map").start()
    log(f"vacuum: start ({where or 'all'}) waits for the map")
    return f"Пылесос как раз вспоминает карту после уборки, через минуту-две сам поедет убирать: {where or 'всю квартиру'}."


def act(action, where=""):
    """-> a line for the person. Repeats are guarded: start while it cleans, home while it is home."""
    if not url():
        return "Пылесос мне не настроен."
    if action in ("mute", "unmute"):        # the admin page's button
        try:
            vacvoice.mute(action == "mute")
        except Exception as e:
            log(f"vacuum: {action}: {e}")
            return f"Пылесос не отвечает: {e}"
        return "Звук пылесоса выключен." if action == "mute" else "Звук пылесоса включён."
    if action not in ACTIONS:
        action = "status"
    if action == "start" and (vacmapbak.RESTORING[0] or vacmapbak.AFTER[0]):
        return _after_map(where)
    try:
        s = state()
        st = s.get("status")
        if action == "status":
            return _say_state(s)
        if action == "locate" and vacvoice.muted():
            return "У пылесоса выключен звук, голос он не подаст."
        if action == "locate":
            _call("/capabilities/LocateCapability", {"action": "locate"})
            return "Пылесос подал голос."
        waking = vacrescue._waking.locked()         # on the dock, a start about to go
        vacrescue.cancel()              # a person drives it now: a rescue in progress steps aside
        if waking:
            if action != "start":
                log(f"vacuum: {action}: the start on the dock dropped")
                return "Пылесос остаётся на базе."
            st = "docked"
        if action == "start":
            if where:
                ts, jobs, why = plan_jobs(where)
                if ts:
                    if why:
                        return why
                    if st == "cleaning":
                        return "Пылесос уже убирает. Сначала останови его."
                    what = ", ".join(_said(t) for t in ts)

                    def go():
                        _job_start(jobs)
                    return _from_dock(st, what, go)
                name, rects = room(where)
                if not rects:
                    return _unknown(where)
                if st == "cleaning":
                    return "Пылесос уже убирает. Сначала останови его."
                body = _zone_body(rects)

                def go():
                    _call("/capabilities/ZoneCleaningCapability", body)
                    vacslip.zone(rects, name)
                    log(f"vacuum: zone {name}")
                    vacrescue.verify_start(name, again=lambda: _call("/capabilities/ZoneCleaningCapability", body))
                return _from_dock(st, name, go)
            if st == "cleaning":
                return "Пылесос уже убирает."
            z = vacslip._st.get("zone")
            if st in ("error", "idle") and z and time.time() - (vacslip._st.get("zone_at") or 0) < 3 * 3600:
                # stopped in a zone (an error cleared by hand: 2026-12-07, wound into a kitchen rug): the robot keeps
                # no resumable job after an error and a plain start is a whole-home run from here - the same zone
                # again instead, from where it stands
                zname = vacslip._st.get("zone_name") or "зону"
                body = _zone_rects(z)
                _call("/capabilities/ZoneCleaningCapability", body)
                vacslip.zone(z, zname)
                log(f"vacuum: the zone {zname} again after {st}: {z}")
                vacrescue.verify_start(zname)
                return f"Пылесос снова убирает {zname} оттуда, где стоит."
            if st in ("error", "idle"):
                # off the dock a whole-home run starts a new map from where it stands - the dock and the plan's fit
                # lost for that run (2026-12-07, from the carpet)
                return "Пылесос не на базе: скажи, что убрать («убери кухню»), или отправь его домой."
            def go():
                def send():
                    _call("/capabilities/BasicControlCapability", {"action": "start"})
                send()
                if st != "paused":
                    vacslip.zone(None)
                log("vacuum: start" + (" (resumed)" if st == "paused" else ""))
                vacrescue.verify_start("квартиру", again=None if st == "paused" else send)
            if st == "paused":
                go()
                return "Пылесос продолжил уборку."
            return _from_dock(st, "всю квартиру", go)
        if action == "home":
            if st == "docked":
                return "Пылесос и так на базе."
            if st == "returning":
                return "Пылесос уже едет на базу."
            send_home()
            log("vacuum: home")
            return "Пылесос поехал на базу."
        if action in ("pause", "stop"):
            if st not in ("cleaning", "returning", "moving", "manual_control"):
                return f"Пылесос и так не едет: {STATUS.get(st, st)}."
            _call("/capabilities/BasicControlCapability", {"action": action})
            log(f"vacuum: {action}")
            return "Пылесос на паузе." if action == "pause" else "Пылесос остановлен."
    except Exception as e:
        log(f"vacuum: {action}: {e}")
        return f"Пылесос не отвечает: {e}"
    return _say_state(s)


def parse(text):
    """Words of a short command (Telegram) -> (action, room)."""
    low = (text or "").lower()
    # «пылесос» alone is the device, not «пропылесось»: a bare «@п пылесос» is its status
    action = ("home" if re.search(r"баз|домой|на заряд", low) else
              "pause" if "пауз" in low else
              "stop" if re.search(r"стоп|останов|хватит", low) else
              "locate" if re.search(r"найд|где|голос", low) else
              "start" if re.search(r"убер|убир|пропылес|старт|запус|включ|начн|продолж", low) else "status")
    return action, (room_said(low) if action == "start" else "")


CLEAN = re.compile(r"(?:пропылесос(?!ил)\w*|пропылесошь|уберись|убери(?:те)?|убрать|убирай|подмети|почисти)$")
# a time she cannot read by rules: better no start than one at once («убери кухню в пять» aloud)
TIME_SAID = re.compile(r"(?<!\w)(?:через|завтра|послезавтра|утра|утром|вечера|вечером|ночи|ночью|полчаса|час\w{0,2}|кажд\w+)(?!\w)"
                       r"|(?<!\w)(?:в|к|на)\s+(?:\d|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять|одиннадцать|двенадцать|пол)")
GO = re.compile(r"(?:запусти|запускай|включи|старт\w*|начни|начинай|продолж\w+)$")
SEND = re.compile(r"(?:отправь|отправляй|пусть|пускай|поставь|верни|вернись|возвращайся|езжай|поезжай|едь|иди|на|домой)$")
FILLER = {"ева", "пожалуйста", "давай", "ну", "сейчас"}
PLAIN = {"в", "во", "на", "и", "у", "вокруг", "около", "возле", "рядом", "весь", "всю", "все", "везде", "квартиру", "дом",
         "через", "завтра", "утра", "вечера", "дня", "ночи", "час", "часа", "часов", "полчаса", "минут", "минуты", "минуту", "мин"}


def by_rules(text):
    """A plain-word command to the robot read without the router -> {"action"} or None (2026-12-26: photolib's
    indexing holds the GPU for an hour, the router is off and «убери зал» in Telegram went to the switched-off Claude).
    Strict on purpose: the phrase begins with the command (or the robot's name and the command), and without the
    robot named every word must be a place she knows or a small word - «убери музыку в зале» is not for it."""
    low = (text or "").lower().replace("ё", "е")
    words = [w for w in re.findall(r"\w+", low) if w not in FILLER]
    from core import simple
    try:
        if TIME_SAID.search(low) and ("кажд" in low or "послезавтра" in low or not simple.said_time(low)):
            return None
    except simple.NotSimple:            # a day said, not sure which (core/days.py)
        return None
    if not words or "не" in words or re.search(r"напомн|не забуд", low):
        return None
    name = (conf().get("name") or "").lower().replace("ё", "е")

    def is_robot(w):
        return w.startswith("пылесос") or len(name) >= 4 and w.startswith(name[:5])
    robot = any(is_robot(w) for w in words)
    rest = [w for w in words if not is_robot(w)]
    if not rest:
        return {"action": "status"}
    v = rest[0]
    if robot and v in ("где", "найди"):
        return {"action": "locate"}
    if robot and v in ("статус", "сколько", "как", "что"):
        return {"action": "status"}
    if "?" in low:
        return None
    if robot and v in ("стоп", "стой", "хватит", "останови", "остановить", "остановись"):
        return {"action": "stop"}
    if robot and ("паузу" in rest or "пауза" in rest):
        return {"action": "pause"}
    if robot and SEND.match(v):
        if any(w in ("домой", "базу", "зарядку") for w in rest):
            return {"action": "home"}
        if v in ("отправь", "отправляй", "пусть", "пускай") and (
                targets(low) or any(re.match(r"убер|убир|убра|пропылес|подме|почист", w) for w in rest)):
            return {"action": "start"}
        return None
    if robot and GO.match(v):
        return {"action": "start"}
    if not CLEAN.match(v):
        return None
    found = targets(low)
    if robot and not found and not is_robot(words[0]) and len(rest) == 1:
        return None                       # «почисти пылесос», «убери пылесос»: about the robot, not to it
    if not robot and not v.startswith("пропылесо"):
        known = [n for t in _names() for n in re.findall(r"\w+", t.lower())]
        if any(w not in PLAIN and not w.isdigit() and not any(_same_word(w, n) for n in known) for w in rest[1:]):
            return None
        if not found and not {"квартиру", "везде", "дом"} & set(rest):
            return None
    return {"action": "start"}


def where_from(query, text):
    """What to clean, from the router's query and the phrase: whichever names more places / rooms of the plan
    (the router may drop some); else a name the ear broke; else a word after «в / на» (an unknown room is said
    back, never the whole flat); else nothing - all of it."""
    q = (query or "").strip()
    best, n = "", 0
    for cand in (q, text):
        k = len(targets(cand)) if cand else 0
        if k > n:
            best, n = cand, k
    if not best:
        best = _misheard(text)
        if best:
            log(f"vacuum: «{text}» taken as {best}")
    return best or q or room_said(text)


NOT_ROOM = {"пылесос", "пылесосом", "базу", "зарядку", "паузу", "пожалуйста", "всё", "все", "всю", "квартиру",
            "квартире", "доме", "дом", "везде", "сейчас", "уборку", "ева"}


def room_said(text):
    """The room in a phrase, if one is named: «пропылесось на кухне» -> «кухне», «убери зал» -> «зал»;
    «запусти пылесос», «убери всю квартиру» -> "". The router dropped «на кухне» (2026-12-06), and a lost
    room means the whole flat gets cleaned - so the voice checks the phrase too."""
    low = (text or "").lower()
    for pat in (r"\b(?:в|во|на)\s+(\w+)", r"\b(?:убери|убрать|уберись|пропылесос\w*)\s+(\w+)"):
        for w in re.findall(pat, low):
            if w not in NOT_ROOM and not w.startswith(("пылес", "баз", "заряд")):
                return w
    return ""

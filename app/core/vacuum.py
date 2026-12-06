"""The robot vacuum, through Valetudo's local REST API (a rooted robot, no vendor cloud).

The one exception to "no writes to the smart home" (user, 2026-12-06): the vacuum may be started,
paused, stopped, sent home and asked to call out - on a direct command (voice, Telegram, Claude's
tool) or a scenario. Nothing else in the house is driven.

The private profile:

    "services": {"vacuum": "http://192.168.0.40"}           Valetudo's address (no default)
    "vacuum": {"zones": {"зал": [[x1, y1, x2, y2]],          rooms as rectangles in Valetudo's map
                         "кухня": [[...], [...]]},           coordinates (cm), up to 5 per room
               "names": {"гостиная": "зал"}}                 what else a room is called

Robots without room segments (the first Roborock) clean a room as zones; the corners are read off
Valetudo's map (its zone editor shows them). The voice (router intent vacuum), Telegram (commands.json
action "vacuum") and Claude (tool vacuum) all come here; each answer is one short line, the robot
itself speaks too."""
import json
import re
import urllib.request

from core import profile
from core.util import log

ACTIONS = ("start", "pause", "stop", "home", "status", "locate")
STATUS = {"idle": "стоит без дела", "docked": "на базе", "cleaning": "убирает", "returning": "едет на базу",
          "paused": "на паузе", "error": "в ошибке", "manual_control": "на ручном управлении", "moving": "едет в точку"}
BATTERY = {"charging": "заряжается", "charged": "заряжен", "discharging": ""}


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
        elif c == "BatteryStateAttribute":
            out["battery"], out["battery_flag"] = a.get("level"), a.get("flag")
    return out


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


def room(said):
    """A room as said («зал», «в зале», «на кухне») -> (its name, its rectangles) or (None, None)."""
    zones = {k.lower(): v for k, v in (conf().get("zones") or {}).items() if not k.startswith("_")}
    names = {k.lower(): v.lower() for k, v in (conf().get("names") or {}).items() if not k.startswith("_")}
    for w in re.findall(r"\w+", (said or "").lower()):
        for n in list(zones) + list(names):
            # a word starting like the name: «зале» / «зал», «кухне» / «кухня» (a 3-letter name is
            # compared by 3: «зале»[:4] is not «зал»)
            k = min(4, len(n))
            if len(w) >= 3 and w[:k] == n[:k]:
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


def act(action, where=""):
    """-> a line for the person. Repeats are guarded: start while it cleans, home while it is home."""
    if not url():
        return "Пылесос мне не настроен."
    if action not in ACTIONS:
        action = "status"
    try:
        s = state()
        st = s.get("status")
        if action == "status":
            return _say_state(s)
        if action == "locate":
            _call("/capabilities/LocateCapability", {"action": "locate"})
            return "Пылесос подал голос."
        if action == "start":
            if where:
                name, rects = room(where)
                if not rects:
                    known = ", ".join(k for k in (conf().get("zones") or {}) if not k.startswith("_"))
                    return (f"Не знаю, где у пылесоса «{where}». " +
                            (f"Знаю: {known}." if known else "Комнаты ему ещё не размечены, могу убрать всю квартиру."))
                if st == "cleaning":
                    return "Пылесос уже убирает. Сначала останови его."
                _call("/capabilities/ZoneCleaningCapability", _zone_body(rects))
                log(f"vacuum: zone {name}")
                return f"Пылесос поехал убирать: {name}."
            if st == "cleaning":
                return "Пылесос уже убирает."
            _call("/capabilities/BasicControlCapability", {"action": "start"})
            log("vacuum: start" + (" (resumed)" if st == "paused" else ""))
            return "Пылесос продолжил уборку." if st == "paused" else "Пылесос начал уборку."
        if action == "home":
            if st == "docked":
                return "Пылесос и так на базе."
            if st == "returning":
                return "Пылесос уже едет на базу."
            _call("/capabilities/BasicControlCapability", {"action": "home"})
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

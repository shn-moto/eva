"""Where a family member is, outside the mobile network too (user, 2026-12-24): their Meshtastic board sends the
phone's position over the radio mesh in the family's own encrypted channel, a board on the hub's USB hears it and
services/mesh keeps it in /mesh/mesh.db. Here: whose board, the last position, the place in words.

The place comes from /mesh/places.db - OpenStreetMap on the hub (services/mesh/places): no geocoder on the net
learns where the family is. In Telegram the answer brings a live map (telegram.py, "live_location"): there, and only
when somebody of the family asked, the position does pass Telegram's servers (the user's choice, 2026-12-24).

Private profile (profile.json): "mesh": {"nodes": {"!1a2b3c4d": "Иван"}, "base": "!5e6f7a8b"} - the names as the family
says them; base: the board at home, its silence is told. Without it there is no such feature.

An old point gives way to newer signs of being at home (tell, signs): the phone on the home Wi-Fi, the voice."""
import json
import math
import os
import re
import sqlite3
import struct
import time
import urllib.request

from core import profile
from core.util import log

DB = os.environ.get("EVA_MESH_DB", "/mesh/mesh.db")
PLACES = os.environ.get("EVA_PLACES_DB", "/mesh/places.db")
HOME_M = profile.tune("mesh.home_m", 150)             # this near the home's point = «дома»
FRESH_S = 15 * 60                                     # an older position is told as the last one, not as «now»
NOW_S = 3 * 60                                        # a sign this fresh = «дома»; older: they may have just left
LEFT_S = 20 * 60                                      # a phone silent this long may have left the house
AWAY_S = 100 * 60                                     # ... and this long is hardly asleep: the longest false gap was 97 min
SIGN_S = 3 * 3600                                     # an older voice says nothing about now
LIVE_S = 3600                                         # how long the map in Telegram lives when not said
SEP = 2 ** 31 - 1


def nodes():
    return dict(profile.MESH.get("nodes") or {})


def map_url():
    return profile.MESH.get("map_url") or ""


def meant(name, person):
    """«мама» is another one for every asker (user, 2026-12-24) -> her name; any other name as it is."""
    if re.fullmatch(r"((моя|мою|наша|нашу)\s+)?(мам(а|у|ы|е|очка|очку|уля|улю)|мать)", name.strip().lower()):
        return profile.MOTHERS.get(person.name, name)
    return name


def node_of(name=None, person=None):
    """Whose board: a name as said («папа»), or the person asking («где я») -> (node, the name to say) | None."""
    import voices
    if person is not None:
        said = {x.lower() for x in (person.name, person.profile, voices.CALL.get(person.profile or "")) if x}
        prof = person.profile
    else:
        from skills.home import _profile
        said, prof = {name.lower()}, _profile(name)
    for node, label in nodes().items():
        if label.lower() in said or (prof and voices.same_person(prof, label)):
            return node, label
    return None


def _open(path):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)


def last(node):
    """-> {"ts", "lat", "lon", "hops"} or None. ts: when the phone fixed it, if the board says a sane time."""
    db = _open(DB)
    try:
        r = db.execute("select ts, lat, lon, hops, fix_ts from position where node=? order by ts desc, id desc limit 1",
                       (node,)).fetchone()
    finally:
        db.close()
    if not r:
        return None
    ts = r[4] if r[4] and 0 <= r[0] - r[4] < 86400 else r[0]
    return {"ts": ts, "lat": r[1], "lon": r[2], "hops": r[3]}


def base_silent():
    """Seconds the board at home has not been heard from (it reports itself every half an hour or so); 0 - it is
    fine or was never there."""
    base = profile.MESH.get("base")
    if not base:
        return 0
    db = _open(DB)
    try:
        t = db.execute("select max(ts) from heard").fetchone()[0]
    finally:
        db.close()
    s = time.time() - t if t else 0
    return s if s > 2 * 3600 else 0


# --- geometry: metres around a point, flat enough for tens of km --------------------------------------------------

def metres(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742000 * math.asin(math.sqrt(a))


SIDES = ("севернее", "северо-восточнее", "восточнее", "юго-восточнее", "южнее", "юго-западнее", "западнее", "северо-западнее")


def side(lat1, lon1, lat2, lon2):
    """Where point 2 lies seen from point 1."""
    x = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    return SIDES[round(math.degrees(math.atan2(x, lat2 - lat1)) / 45) % 8]


def _measure(blob, lat, lon, area):
    """-> metres from the point to the object; 0 inside an area (even-odd over its rings)."""
    v = struct.unpack(f"<{len(blob) // 4}i", blob)
    kx, ky = 0.11132 * math.cos(math.radians(lat)), 0.11132       # 1e-6 degree -> metres
    ox, oy = lon * 1e6, lat * 1e6
    best, inside, prev = float("inf"), False, None
    for i in range(0, len(v), 2):
        if v[i] == SEP and v[i + 1] == SEP:
            prev = None
            continue
        x, y = (v[i] - ox) * kx, (v[i + 1] - oy) * ky
        if prev is None:
            d = math.hypot(x, y)
        else:
            px, py = prev
            dx, dy = x - px, y - py
            n = dx * dx + dy * dy
            t = max(0.0, min(1.0, -(px * dx + py * dy) / n)) if n else 0.0
            d = math.hypot(px + t * dx, py + t * dy)
            if area and (py > 0) != (y > 0) and px + (0 - py) * dx / dy > 0:
                inside = not inside
        best = min(best, d)
        prev = (x, y)
    return 0.0 if inside else best


def around(db, lat, lon, radius, kinds):
    """Objects of these kinds within `radius` m, nearest first: (metres, kind, name, name_ru, area)."""
    dy = radius / 111320
    dx = dy / max(0.1, math.cos(math.radians(lat)))
    # cross join: the box first - by itself sqlite took the index on the kind, 100 ms a question instead of 1
    q = ("select o.kind, o.name, o.name_ru, o.area, o.geom from box b cross join obj o on o.id=b.id where b.x1>=? and b.x0<=? "
         f"and b.y1>=? and b.y0<=? and o.kind in ({','.join('?' * len(kinds))})")
    out = []
    for kind, name, ru, area, geom in db.execute(q, (lon - dx, lon + dx, lat - dy, lat + dy, *kinds)):
        d = _measure(geom, lat, lon, bool(area))
        if d <= radius:
            out.append((d, kind, name, ru, area))
    return sorted(out, key=lambda x: (x[0], x[4] or 0))


# --- words --------------------------------------------------------------------------------------------------------

# kind: (what it is, how near counts, m)
POI = {"airport": ("аэропорт", 1500), "station": ("железнодорожная станция", 300), "zoo": ("зоопарк", 300),
       "theme_park": ("парк развлечений", 300), "museum": ("музей", 200), "hut": ("горный приют", 400), "camp": ("кемпинг", 250),
       "viewpoint": ("смотровая площадка", 200), "attraction": ("достопримечательность", 200), "castle": ("замок", 300),
       "ruins": ("руины", 200), "monument": ("памятник", 120), "fort": ("форт", 250), "manor": ("усадьба", 200),
       "peak": ("вершина", 500), "saddle": ("перевал", 300), "cave": ("пещера", 200), "water": ("водоём", 400),
       "beach": ("пляж", 200), "park": ("парк", 200), "stadium": ("стадион", 250), "water_park": ("аквапарк", 250),
       "golf": ("поле для гольфа", 200), "marina": ("пристань", 250), "sports": ("спорткомплекс", 150),
       "mall": ("торговый центр", 250), "shop": ("магазин", 150), "hospital": ("больница", 250), "university": ("университет", 200),
       "school": ("школа", 120), "townhall": ("ратуша", 150), "church": ("костёл", 120), "market": ("рынок", 150),
       "theatre": ("театр", 150), "fuel": ("заправка", 150), "bus_station": ("автовокзал", 200), "cemetery": ("кладбище", 150),
       "river": ("река", 150)}
INSIDE = {"natpark": "в национальном парке", "reserve": "в заповеднике", "park": "в парке", "mall": "в торговом центре",
          "zoo": "в зоопарке", "theme_park": "в парке развлечений", "airport": "в аэропорту", "station": "на станции",
          "stadium": "на стадионе", "water_park": "в аквапарке", "hospital": "в больнице", "museum": "в музее",
          "shop": "в магазине", "beach": "на пляже", "water": "на воде,", "university": "в университете", "school": "в школе",
          "camp": "в кемпинге", "wetland": "на болоте", "castle": "в замке", "sports": "в спорткомплексе", "allotments": "на дачах",
          "golf": "на поле для гольфа", "cemetery": "на кладбище", "hut": "в горном приюте"}
SETTLED = {"city": "в городе", "town": "в городе", "village": "в деревне", "hamlet": "на хуторе", "isolated_dwelling": "на хуторе"}
NEAREST = {"city": "город", "town": "город", "village": "деревня", "hamlet": "хутор"}

# Polish spelling -> how a Russian voice should say it («Rzeszów» read as English is not a place anybody knows)
_PL = (("szcz", "щ"), ("ść", "сьць"), ("dź", "дзь"), ("dż", "дж"), ("dzi", "дзи"), ("dz", "дз"), ("sz", "ш"), ("cz", "ч"), ("ch", "х"),
       ("prz", "пш"), ("trz", "тш"), ("krz", "кш"), ("rz", "ж"), ("ią", "ён"), ("ię", "ен"), ("ia", "я"), ("ie", "е"), ("ió", "ю"),
       ("io", "ё"), ("iu", "ю"), ("ją", "ён"), ("ję", "ен"), ("ja", "я"), ("je", "е"), ("jo", "ё"), ("jó", "ю"), ("ju", "ю"),
       ("la", "ля"), ("lą", "лён"), ("lo", "лё"), ("ló", "лю"), ("lu", "лю"), ("le", "ле"), ("lę", "лен"), ("li", "ли"), ("ly", "ли"), ("l", "ль"),
       ("ń", "нь"), ("ś", "сь"), ("ć", "ць"), ("ź", "зь"), ("ż", "ж"), ("ł", "л"), ("ó", "у"), ("ą", "он"), ("ę", "ен"),
       ("a", "а"), ("b", "б"), ("c", "ц"), ("d", "д"), ("e", "е"), ("f", "ф"), ("g", "г"), ("h", "х"), ("i", "и"), ("j", "й"), ("k", "к"),
       ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("q", "к"), ("r", "р"), ("s", "с"), ("t", "т"), ("u", "у"), ("v", "в"), ("w", "в"),
       ("x", "кс"), ("y", "ы"), ("z", "з"))


def spoken(name):
    """A Polish name in Russian letters, for the voice: «Zakrzówek» -> «Закшувек»."""
    def word(m):
        if re.fullmatch(r"X{1,2}(IX|IV|V?I{0,3})|IX|IV|V?I{2,3}|VI", m.group(0)):        # «XIX wieku», «Jana Pawła II»
            v = [{"I": 1, "V": 5, "X": 10}[c] for c in m.group(0)]
            return str(sum(-a if a < b else a for a, b in zip(v, v[1:] + [0])))
        w, out, i = m.group(0).lower(), "", 0
        w = re.sub(r"(?<=[sc])ki$", "KI", w)
        while i < len(w):
            if w.startswith("KI", i):
                out, i = out + "кий", i + 2
                continue
            for a, b in _PL:
                if w.startswith(a, i):
                    # «ą», «ę» before b, p sound with м
                    out += b[:-1] + "м" if a[-1] in "ąę" and w[i + len(a):i + len(a) + 1] in ("b", "p") else b
                    i += len(a)
                    break
            else:
                out, i = out + w[i], i + 1
        out = re.sub(r"^е", "э", out) if w[0] == "e" else out
        return out.capitalize() if m.group(0)[0].isupper() else out
    return re.sub(r"[A-Za-zÀ-ž]+", word, name)


def plural(n, one, few, many):
    w = many if n % 100 in range(11, 15) else one if n % 10 == 1 else few if n % 10 in (2, 3, 4) else many
    return f"{n} {w}"


def far(m):
    if m < 950:
        return f"{max(50, round(m / 50) * 50)} метров"
    if 1300 <= m < 1750:
        return "полтора километра"
    return plural(round(m / 1000), "километр", "километра", "километров")


def lasted(s):
    """Seconds in words, the voice reads them: «5 минут», «2 часа 10 минут», «3 дня»."""
    m = max(1, round(s / 60))
    if m < 60:
        return plural(m, "минуту", "минуты", "минут")
    if m < 1440:
        return plural(m // 60, "час", "часа", "часов") + (" " + plural(m % 60, "минуту", "минуты", "минут") if m % 60 and m < 360 else "")
    return plural(m // 1440, "день", "дня", "дней")


def _settlement(db, lat, lon):
    """-> (kind, name, name_ru) of the town or village whose bounds hold the point, or None."""
    for d, _, name, ru, _a in around(db, lat, lon, 1, ("admin8",)):
        if not d and name:
            for _, kind, n, nru, _ in around(db, lat, lon, 15000, tuple(SETTLED)):
                if n == name:
                    return kind, name, nru or ru
            return "village", name, ru
    return None


def place(lat, lon, voice=False):
    """The point in words: «в городе Краков, на улице X, рядом парк Y» / «в лесу, рядом водоём Z; ближайшая деревня -
    W, 2 километра» - nothing found: "". voice: the names in Russian letters."""
    def nm(name, ru=None):
        return (ru or spoken(name)) if voice else f"«{name}»"

    try:
        db = _open(PLACES)
    except sqlite3.Error as e:
        log(f"mesh: places: {e}")
        return ""
    try:
        parts, used = [], set()
        town = _settlement(db, lat, lon)
        big = town and town[0] in ("city", "town")
        forest = any(not d for d, *_ in around(db, lat, lon, 1, ("forest",)))
        inside = [x for x in around(db, lat, lon, 1, tuple(INSIDE)) if not x[0] and x[2]]
        inside.sort(key=lambda x: x[4] or 0)                      # the smallest is the most telling
        if big:
            parts.append(f"{SETTLED[town[0]]} {nm(*town[1:])}")
            quarter = next((x for x in around(db, lat, lon, 1, ("admin9",)) if not x[0] and x[2]), None)
            if quarter and quarter[2] != town[1]:
                parts.append(f"район {nm(quarter[2], quarter[3])}")
        if inside:
            _, kind, name, ru, _ = inside[0]
            parts.append(f"{INSIDE[kind]} {nm(name, ru)}")
            used.add(name)
        elif forest:
            parts.append("в лесу")
        ways = around(db, lat, lon, 60, ("street", "road"))
        if not inside and ways and not (forest and ways[0][0] > 25):
            _, kind, name, ru, _ = ways[0]
            # a street's name often starts with its kind (Aleja, Plac, Rondo): no second word for it then
            own = re.match(r"(aleja|aleje|plac|rondo|rynek|droga|autostrada|most|szosa|osiedle|bulwar)\b", name, re.I)
            parts.append(f"{'на дороге' if kind == 'road' else 'на' if own else 'на улице'} {name if kind == 'road' else nm(name, ru)}")
        if town and not big:
            parts.insert(0, f"{SETTLED[town[0]]} {nm(*town[1:])}") if not forest else parts.append(f"у деревни {nm(*town[1:])}")
        # landmarks: how near for its kind; the two best, of different kinds
        marks = {}
        for d, kind, name, ru, _ in around(db, lat, lon, 1500, tuple(POI)):
            if name and name not in used and d <= POI[kind][1] and (kind not in marks or d < marks[kind][0]):
                marks[kind] = (d, kind, name, ru)
        near = sorted(marks.values(), key=lambda x: x[0] / POI[x[1]][1])[:2]
        if near:
            parts.append("рядом " + " и ".join(f"{POI[k][0]} {nm(n, ru)}" for _, k, n, ru in near))
        text = ", ".join(parts)
        if not town:
            v = next(((d, k, n, ru) for d, k, n, ru, _ in around(db, lat, lon, 20000, tuple(NEAREST)) if n), None)
            if v:
                text += f"{'; ' if text else ''}ближайший населённый пункт - {NEAREST[v[1]]} {nm(v[2], v[3])}, {far(v[0])}"
        return text
    finally:
        db.close()


def home():
    """The home's own point (profile mesh.home). The weather's is only the town's, rounded: it put the house a
    kilometre away from itself (2026-12-24); used when there is no other."""
    return profile.MESH.get("home") or profile.WEATHER


def home_part(lat, lon):
    """-> (at home?, «12 километров северо-восточнее дома»)."""
    h = home()
    if "lat" not in h or "lon" not in h:
        return False, ""
    d = metres(h["lat"], h["lon"], lat, lon)
    if d <= HOME_M:
        return True, ""
    return False, f"{far(d)} {side(h['lat'], h['lon'], lat, lon)} дома" if d > 950 else f"{far(d)} от дома"


def live_secs(text):
    """«на 3 часа», «на полчаса», «на весь день» said with the request -> seconds the map lives (Telegram: 1 min - 24 h)."""
    low = (text or "").lower()
    m = re.search(r"на\s+(\d+)\s*(мин|час|ч\b)", low)
    if m:
        s = int(m.group(1)) * (60 if m.group(2) == "мин" else 3600)
    else:
        s = 1800 if "на полчаса" in low else 86400 if re.search(r"на (весь день|сутки)", low) else LIVE_S
    return max(60, min(86400, s))


def phones():
    """The family's phones as services/wifi-sense/phones.py sees them; [] - it does not answer."""
    try:
        with urllib.request.urlopen(profile.service("sense") + "/phones", timeout=3) as r:
            return json.loads(r.read())["phones"]
    except (OSError, ValueError, KeyError) as e:
        log(f"mesh: phones: {e}")
        return []


def phone(label):
    """The person's phone on the home Wi-Fi -> (at home?, when it last answered) | None."""
    ph = next((x for x in phones() if x["name"].lower() == label.lower()), None)
    return (bool(ph["home"]), time.time() - ph["ago"]) if ph and ph.get("ago") is not None else None


def heard(label):
    """When the Station last surely heard the person's voice (24 h), or None."""
    from skills import home as ears
    try:
        prof = ears._profile(label)
        return max((ts for ts, _, sure in ears.heard_rows(prof, 24) if sure), default=None) if prof else None
    except (OSError, ValueError, KeyError) as e:
        log(f"mesh: voices: {e}")
        return None


def signs(label, person, me):
    """Signs of being at home apart from the board -> ([(when, in words)] newest first, when the phone left | None).
    A phone that answers is at home for certain; a silent one may just sleep (11 false nights in 14 days for one of
    the phones), so «left» is only a hint; a voice from before the phone fell silent says nothing about now.
    When a voice was heard is for adults, as in who_heard: a child gets the conclusion only (no words)."""
    out, left = [], None
    ph = phone(label)
    if ph and ph[0]:
        quiet = time.time() - ph[1]              # it counts as at home for 15 min of silence: say how old it is
        out.append((ph[1], "телефон в домашней сети" if quiet <= NOW_S else f"телефон отвечал в домашней сети {lasted(quiet)} назад"))
    elif ph:
        left = ph[1]
    if me and person.channel == "voice":
        out.append((time.time(), "я же тебя слышу"))
    else:
        ts, now = heard(label), time.time()
        if ts and now - ts < SIGN_S and not (left and left > ts and now - left > LEFT_S):
            why = "только что слышала голос" if now - ts < 120 else f"слышала голос {lasted(now - ts)} назад"
            out.append((ts, why if person.may("adult") else ""))
    return sorted(out, reverse=True), left


def _at_home(who, ts, why):
    return f"{who} {'дома' if time.time() - ts <= NOW_S else 'скорее всего дома'}{': ' + why if why else ''}."


def tell(node, label, person, me=False, secs=LIVE_S):
    """-> (the answer, the map to show: {"kind": "live_location", ...} or None). A point of the last FRESH_S is the
    answer; an older one gives way to a newer sign of being at home - the phone, the voice (user, 2026-12-24)."""
    voice = person.channel == "voice"
    who = "Ты" if me else label
    try:
        p, quiet = last(node), base_silent()
    except sqlite3.Error as e:
        log(f"mesh: {e}")
        p, quiet = None, None
    old = time.time() - p["ts"] if p else None
    at_home, dist = home_part(p["lat"], p["lon"]) if p else (False, "")
    show = p and {"kind": "live_location", "node": node, "lat": p["lat"], "lon": p["lon"], "ts": p["ts"], "secs": secs}
    below = f"\nКарта {'по кнопке доступна' if map_url() else 'живая'} {lasted(secs)}: новая точка появится на ней сама."
    pin, below = ("", "") if voice else ("📍 ", below)
    found, left = signs(label, person, me) if not p or old > FRESH_S else ([], None)
    if found and (not p or found[0][0] > p["ts"]):
        text = pin + _at_home(who, *found[0])
        if p and not at_home:                     # the map would show the place they have left
            return text + ("" if voice else f"\nТочка с платы старше, {lasted(old)} назад: {dist}."), None
        return text + (below if p else ""), show
    if quiet is None:
        return "Не могу посмотреть: приёмник мештастика не отвечает.", None
    warn = f" Домашняя плата молчит уже {lasted(quiet)}, поэтому новых точек может не быть." if quiet else ""
    if not p:
        return f"{'Твоя плата' if me else 'Плата «' + label + '»'} свою точку ещё не присылала.{warn}", None
    ago = lasted(old) + " назад"
    where = "дома" if at_home else "; ".join(x for x in (place(p["lat"], p["lon"], voice), dist) if x) or "место не определила"
    if old <= FRESH_S:
        text = f"{who}: {where}." if not voice else f"{who} {where}."
        text += "" if old < 120 else f" Точка пришла {ago}."
    else:
        text = f"{'Твоя' if me else who + ','} последняя точка {ago}: {where}."
        if at_home and left and left > p["ts"] and time.time() - left > LEFT_S:
            text += f" Но телефон не отвечает в домашней сети уже {lasted(time.time() - left)}, так что, может быть, и не дома."
    return f"{pin}{text}{warn}{below}", show


def relative(name=None, person=None):
    """A family member without a board: the name their phone and photolib have, or None (not one of the family)."""
    import photolib
    import voices
    from skills import home as ears
    if person is not None:
        name, prof = person.name, person.profile
    else:
        prof = ears._profile(name)
    said = {x.lower() for x in (name, prof, voices.CALL.get(prof or "")) if x}
    pid = voices.PERSON.get(prof) if prof else None
    try:
        users = [u for u in photolib.users() if u.get("person_name")]
    except (OSError, ValueError) as e:
        log(f"mesh: photolib: {e}")
        users = []
    for u in users:
        if u["person_name"].lower() in said or (pid is not None and u.get("person_id") == pid):
            return u["person_name"]
    return next((x["name"] for x in phones() if x["name"].lower() in said), None)


def tell_home(label, person, me=False):
    """At home or not, for one without a board: by the phone and the voice only (user, 2026-12-24). None - no sign
    at all: Claude has the cameras. Where they are outside the house nobody here knows."""
    who = "Ты" if me else label
    found, left = signs(label, person, me)
    now = time.time()
    if found:
        return _at_home(who, *found[0])
    if left is None:
        return None
    gone = lasted(now - left)
    if now - left < AWAY_S:
        return f"Точно не знаю: телефон{'' if me else ' (' + label + ')'} молчит в домашней сети {gone}, может, просто спит."
    return f"{who}, похоже, не дома: телефона нет в домашней сети уже {gone}."

"""Commands to Eva over the mesh (user, 2026-12-24): «@ivan>sos 52.5,13.4» from a family board, typed or sent by an
iPhone shortcut. services/mesh takes them from OUR boards in the family channel only and keeps them in /mesh/mesh.db;
who sent it is the board, the name before «>» is for the eye.

    sos | сос        the people of profile mesh.sos get a Telegram message with the place, the pin and the button
                     «Вижу»; again every REPEAT_S until one of them presses it, TIMES at most
    sos test         the same whole way, marked as a drill, to the sender alone
    ok | отбой       all is well: they are told, the repeats stop
    say(1)>text      aloud at home, tg>Маша>text  to her Telegram: core/meshmsg.py (user, 2026-12-30)

Every step is answered into the channel (files in /mesh-out, the receiver sends them): out there it is the only way to
know that home got it. Lives in the Telegram process: no brain, no paid API, works while the brain restarts.
Each time also aloud at home, at night too (user, 2026-12-24; core/alarm.py in the brain); a drill - by day only, once.

    /var/lib/eva/sos.json  {"last": [id, ts], "chats": {name: telegram id}, "alarms": [...], "jobs": [...]}"""
import json
import os
import re
import sqlite3
import threading
import time
import urllib.request

from core import mesh, meshmsg, profile
from core.util import log

FILE = os.environ.get("EVA_SOS", "/var/lib/eva/sos.json")
OUT = os.environ.get("EVA_MESH_OUT", "/mesh-out")
EVERY = 3
REPEAT_S, TIMES = 180, 6
POINT_WAIT = 12                               # no coordinates in the signal: the board is asked, worth this wait
RETRY_S = 15                                  # Telegram did not take it
ALOUD = "http://127.0.0.1:8081/sos"
BRAIN = "http://127.0.0.1:8081/mesh"
SAY_S, TG_S = 600, 6 * 3600                   # how long a message is tried: words aloud soon make no sense
TWICE_S = 60                                  # the same words again this soon: the radio's repeat, or the answer got lost
DRILL_HOURS = range(9, 21)                    # a drill does not wake the children
SAME_S = 180                                  # the shortcut sends it several times: one alarm
OLD_S = 24 * 3600                             # not told any more after a long outage
WORDS = {"sos": "sos", "сос": "sos", "ok": "ok", "ок": "ok", "отбой": "ok"}
LOCK = threading.RLock()
_said = {}


def _load():
    try:
        with open(FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:                   # a broken file must not stop the alarms
        log(f"sos: state: {e}")
        return {}


S = _load()


def _save():
    with open(FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(S, f, ensure_ascii=False)
    os.replace(FILE + ".tmp", FILE)


def _once(key, text):
    """The same trouble every 3 s is one line in the log."""
    if _said.get(key) != text:
        _said[key] = text
        if text:
            log(f"sos: {key}: {text}")


def answer(text):
    """Into the family channel; the radio takes 200 bytes, about 100 Russian letters."""
    try:
        name = os.path.join(OUT, f"{time.time_ns()}.json")
        with open(name + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"text": "Ева: " + text}, f, ensure_ascii=False)
        os.replace(name + ".tmp", name)
    except OSError as e:
        log(f"sos: answer: {e}")


def chat_of(name):
    """A family name -> the Telegram id; the last known one while photolib is away."""
    import photolib
    known = S.setdefault("chats", {})
    try:
        for u in photolib.users():
            if u.get("telegram_id") and (u.get("person_name") or "").lower() == name.lower():
                if known.get(name) != str(u["telegram_id"]):
                    known[name] = str(u["telegram_id"])
                    _save()
    except Exception as e:
        _once("photolib", str(e))
    return known.get(name)


def new_commands():
    db = sqlite3.connect(f"file:{mesh.DB}?mode=ro", uri=True, timeout=3)
    try:
        if "last" not in S:                   # the very first start: what was before is not news
            S["last"] = list(db.execute("select coalesce(max(id),0), coalesce(max(ts),0) from command").fetchone())
            _save()
        return db.execute("select id, ts, node, text, lat, lon from command where id>? or ts>? order by id",
                          S["last"]).fetchall()
    finally:
        db.close()


def aloud(a, kind):
    """The brain says it at home -> taken?"""
    body = {"kind": kind, "who": a["who"], "node": a["node"], "place": _where(a, True) if a.get("lat") is not None else ""}
    try:
        req = urllib.request.Request(ALOUD, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            ok = json.loads(r.read()).get("ok") is True
        _once("aloud", "")
        return ok
    except (OSError, ValueError) as e:
        _once("aloud", str(e))
        return False


def _where(a, voice=False):
    """The place of an alarm in words, never in the way of the message itself."""
    try:
        home, dist = mesh.home_part(a["lat"], a["lon"])
        return "дома" if home else "; ".join(x for x in (mesh.place(a["lat"], a["lon"], voice), dist) if x)
    except Exception as e:
        log(f"sos: place: {e}")
        return ""


def message(a, n=0):
    at = time.strftime("%H:%M", time.localtime(a["ts"]))
    head = "🟡 УЧЕБНАЯ ТРЕВОГА, всё в порядке.\n" if a["test"] else ""
    head += f"🆘 SOS! {a['who']} просит о помощи ({at})." + (f" Напоминаю, раз {n + 1}." if n else "")
    if a.get("lat") is None:
        return head + "\nГде сейчас - неизвестно: координат в сигнале нет, и плата их раньше не присылала."
    old = a["ts"] - a["point_ts"]
    late = f" (точка в {time.strftime('%H:%M', time.localtime(a['point_ts']))})." if old < -60 else "."
    lines = [head, "Место: " + (_where(a) or "словами не определила") + ".",
             f"Координаты: {a['lat']:.5f}, {a['lon']:.5f}" + (f" (точка на {mesh.lasted(old)} старше сигнала)." if old > 60 else late)]
    return "\n".join(lines + ["Сигнал пришёл по радио: мобильной связи там может не быть."])


def queue(j, now):
    log(f"sos: command {j['id']} from {j['who']}: {j['do']} to {j['to']!r}")
    if not j["text"] or j["do"] == "tg" and not j["to"]:
        return answer("пустое сообщение. Надо так: say(1)>текст или tg>имя>текст.")
    jobs = S.setdefault("jobs", [])
    same = next((o for o in jobs if all(o[k] == j[k] for k in ("node", "do", "to", "text")) and j["ts"] - o["ts"] < TWICE_S), None)
    if same:
        return answer(same["reply"]) if same.get("reply") else None
    if now - j["ts"] > (SAY_S if j["do"] == "say" else TG_S):
        return answer("команда дошла до меня слишком поздно, не выполнила.")
    jobs.append(dict(j, got=now, next=0))


def brain(j):
    """-> (done?, her words); an exception never comes out: the job is tried again."""
    try:
        req = urllib.request.Request(BRAIN, data=json.dumps({k: j[k] for k in ("id", "ts", "who", "do", "to", "text")}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=40) as r:
            out = json.loads(r.read())
        return out.get("ok") is True, out.get("reply") or ""
    except (OSError, ValueError) as e:
        return False, f"{type(e).__name__} {str(e)[:100]}"


def work(now=None):
    """The messages of the queue, in a thread of its own: a slow Telegram must not hold up an SOS."""
    now = now or time.time()
    with LOCK:
        due = [dict(j) for j in S.get("jobs", []) if not j.get("reply") and j["next"] <= now]
    for c in due:
        ok, out = brain(c)
        with LOCK:
            j = next((j for j in S.get("jobs", []) if j["id"] == c["id"]), None)
            if not j:
                continue
            if ok:
                j["reply"] = out
                answer(out)
            else:
                _once(f"message {c['id']}", out)
                j["next"] = now + RETRY_S
                if now - j["got"] > (SAY_S if j["do"] == "say" else TG_S):
                    j["reply"] = "не получилось сказать вслух." if j["do"] == "say" else f"{j['to']}: в Telegram так и не отправилось."
                    answer(j["reply"])
                elif not j.get("told") and now - j["got"] > 45:
                    j["told"] = True
                    answer("сообщение приняла, но пока не выходит. Пробую дальше.")
            _save()


def worker():
    while True:
        try:
            work()
        except Exception as e:
            _once("work", repr(e))
        time.sleep(1)


def handle(row, now):
    cid, ts, node, text, lat, lon = row
    who = mesh.nodes().get(node)
    if not who or now - ts > OLD_S:
        return log(f"sos: command {cid} skipped: {'too old' if who else 'a board without a name'}")
    job = meshmsg.parse(text)
    if job:
        return queue(dict(job, id=cid, ts=ts, node=node, who=who), now)
    m = re.match(r"@\w+\s*>\s*([^\W\d_]+)\s*([^\W\d_]*)", text)
    word = WORDS.get(m[1].lower()) if m else None
    test = bool(m) and m[2].lower() in ("test", "тест")
    log(f"sos: command {cid} from {who}: {word or 'unknown'}{' test' if test else ''}, point: {'yes' if lat is not None else 'no'}")
    mine = [a for a in S.setdefault("alarms", []) if a["node"] == node and "cancel" not in a]      # seen ones too
    if word is None:
        return answer("не знаю такой команды. Есть sos, sos test, ok, say(1)>текст, tg>имя>текст.")
    if word == "ok":
        told = set()                          # two alarms, one «all is well»
        for a in mine:
            a["open"] = False
            a["cancel"] = [r["name"] for r in a["to"] if r["sent"] and r["name"] not in told]
            told.update(a["cancel"])
        if any(a.get("said") for a in mine if not a["test"]):
            aloud(mine[-1], "over")
        return answer("отбой принят, всем сообщу." if mine else "отбой принят, тревоги и не было.")
    same = next((a for a in mine if a["test"] == test and ts - a["ts"] < SAME_S), None)
    if same:
        if lat is not None and not same["exact"]:  # the first one came without coordinates, this one has them
            same.update(lat=lat, lon=lon, point_ts=ts, exact=True)
            for r in same["to"]:
                r["next"], r["pin"] = 0, False
        return None
    p = {"lat": lat, "lon": lon, "ts": ts} if lat is not None else None
    if p is None:
        try:
            p = mesh.last(node)
        except sqlite3.Error as e:
            log(f"sos: last point: {e}")
    for a in mine:                            # a new cry replaces the old one
        a["open"] = False
    names = [who] if test else profile.MESH.get("sos", {}).get(who, [])
    if not names:
        log(f"sos: nobody to tell about {who}: profile mesh.sos")
        return answer("SOS принят, но мне не сказали, кому о нём сообщить!")
    S["alarms"].append({"id": cid, "ts": ts, "node": node, "who": who, "test": test, "open": True, "got": now,
                        "exact": lat is not None, "told": None, "point_ts": p["ts"] if p else None,
                        "lat": p["lat"] if p else None, "lon": p["lon"] if p else None,
                        "said": 0, "say_next": 0 if lat is not None else now + POINT_WAIT,
                        "to": [{"name": n, "sent": 0, "next": 0 if lat is not None else now + POINT_WAIT, "pin": False}
                               for n in names]})
    return None


def follow(a):
    """A point newer than the alarm's: the board has answered, or the person moves. The first one after the signal goes
    out at once, the later ones with the reminders."""
    try:
        p = mesh.last(a["node"])
    except sqlite3.Error:
        return
    if not p or p["ts"] <= (a["point_ts"] or 0):
        return
    first = not a["exact"] and p["ts"] >= a["ts"] - 60
    a.update(lat=p["lat"], lon=p["lon"], point_ts=p["ts"], exact=a["exact"] or first)
    for r in a["to"]:
        r["pin"] = False
        if first and not a.get("said"):
            a["say_next"] = 0
        if first:
            r["next"] = 0


def push(a, call, link, now):
    """The messages of an open alarm that are due; then what the sender should know."""
    follow(a)
    turns = TIMES if not a["test"] else 1 if time.localtime(now).tm_hour in DRILL_HOURS else 0
    if a.get("said", 0) < turns and a.get("say_next", 0) <= now:
        ok = aloud(a, "drill" if a["test"] else "sos")
        a["said"], a["say_next"] = a.get("said", 0) + ok, now + (REPEAT_S if ok else RETRY_S)
    for r in a["to"]:
        if r["next"] > now or r["sent"] >= TIMES:
            continue
        chat = chat_of(r["name"])
        try:
            if not chat:
                raise ValueError("no Telegram account known")
            rows = [[{"text": "👁 Вижу", "callback_data": f"sos:{a['id']}"}]]
            url = a["lat"] is not None and link({"node": a["node"], "secs": 12 * 3600}, chat)
            if url:
                rows.append([{"text": "🗺 Открыть карту", "web_app": {"url": url}}])
            call("sendMessage", http_timeout=15, chat_id=chat, text=message(a, r["sent"]), reply_markup={"inline_keyboard": rows})
            r["sent"], r["next"] = r["sent"] + 1, now + REPEAT_S
            log(f"sos: {a['id']} told {r['name']}, {r['sent']}")
        except Exception as e:
            r["next"] = now + RETRY_S
            _once(f"{a['id']} to {r['name']}", type(e).__name__ + " " + str(e)[:150])
            continue
        if a["lat"] is not None and not r.get("pin"):    # the pin opens in the phone's own maps: the way there
            try:
                call("sendLocation", http_timeout=15, chat_id=chat, latitude=a["lat"], longitude=a["lon"])
                r["pin"] = True
            except Exception as e:
                log(f"sos: pin: {type(e).__name__} {str(e)[:150]}")
    got = [r["name"] for r in a["to"] if r["sent"]]
    if got and a["told"] != "sent":
        a["told"] = "sent"
        fix = "" if a["exact"] else " Свежей точки нет, жду её от платы."
        home = " Говорю дома вслух." if a.get("said") else ""
        answer(f"{'учебный ' if a['test'] else ''}SOS принят. Отправлено: {', '.join(got)}.{home}{fix}")
    elif not got and a["told"] is None and now - a["got"] > 60:
        a["told"] = "late"
        answer("SOS принят, но Telegram не отвечает. " + ("Дома сказала вслух. " if a.get("said") else "") + "Пробую дальше.")
    if all(r["sent"] >= TIMES and r["next"] <= now for r in a["to"]):
        a["open"] = False
        answer(f"сообщение дошло до Telegram, но никто пока не нажал «Вижу»: {', '.join(got)}.")


def cancelled(a, call):
    for name in list(a["cancel"]):
        try:
            call("sendMessage", http_timeout=15, chat_id=chat_of(name), text=f"✅ Отбой тревоги. {a['who']} сообщает: всё в порядке.")
            a["cancel"].remove(name)
        except Exception as e:
            _once(f"{a['id']} cancel", str(e)[:150])


def seen(alarm_id, uid):
    """The button «Вижу» -> the words to show on it."""
    with LOCK:
        a = next((a for a in S.get("alarms", []) if str(a["id"]) == str(alarm_id)), None)
        name = a and next((r["name"] for r in a["to"] if S.get("chats", {}).get(r["name"]) == str(uid)), None)
        if not name:
            return "Эта тревога уже закрыта."
        if not a.get("seen"):
            a["seen"], a["open"] = name, False
            _save()
            log(f"sos: {a['id']} seen by {name}")
            answer(f"{name} видит твой SOS.")
        return "Отправила по радио, что ты видишь сигнал."


def step(call, link, now=None):
    now = now or time.time()
    with LOCK:
        before = json.dumps(S)
        try:
            for row in new_commands():
                try:
                    handle(row, now)
                except Exception as e:        # one bad command must not hold up the next one
                    log(f"sos: command {row[0]}: {e!r}")
                S["last"] = [max(row[0], S["last"][0]), max(row[1], S["last"][1])]
            _once("mesh.db", "")
        except sqlite3.Error as e:
            _once("mesh.db", str(e))
        for a in S.get("alarms", []):
            if a["open"]:
                push(a, call, link, now)
            if a.get("cancel"):
                cancelled(a, call)
        S["alarms"] = [a for a in S.get("alarms", []) if now - a["got"] < OLD_S]
        S["jobs"] = [j for j in S.get("jobs", []) if now - j["got"] < OLD_S]
        if json.dumps(S) != before:
            _save()


def run(call, link):
    for name in {n for v in profile.MESH.get("sos", {}).values() for n in v}:
        if not chat_of(name):
            log(f"sos: {name} has no Telegram in photolib: will not be told")
    threading.Thread(target=worker, daemon=True, name="mesh-messages").start()
    log(f"sos: watching the mesh, {sum(map(len, profile.MESH.get('sos', {}).values()))} to tell")
    while True:
        try:
            step(call, link)
        except Exception as e:
            _once("step", repr(e))
        time.sleep(EVERY)

"""Short commands of the text channel (Telegram): done here, by rules, without Claude.

(user, 2026-11-28: most scenarios are dumb and need no paid API.)

    @1 перезвони Маше      the command with key "1" and its text
    @Иван?                 where Иван is: last heard at the Station, last recognised by a camera
    /say_kitchen           the same commands from the bot's menu; without a text she asks for it and
                           the next message is it
    @# вопрос              Claude, even while the paid API is switched off (/smart in the menu); bare - she asks for it
    @  /help               the list
    (5:00)@V зал -> @1 Максим закончил   at a time and / or one after another: core/cmdplan.py

/var/lib/eva/commands.json, edited on the admin page «Команды» (made here from the speakers if missing):
    {"commands": [{"id": "say_kitchen", "key": "2", "title": "Сказать на кухне", "action": "say",
                   "target": "kitchen", "text": "", "relay": false, "menu": true, "on": true}]}
    action  say       aloud; target: main | a speaker's id | all (core/speakers.py); relay: what is answered
                      at the Station comes back to the sender
            telegram  to a family member; target: the name
            where     where a person is; target: the name, empty = the command's text
            wake      switch a computer on over the network (core/devices.py); target: its name, empty = the only one
            weather   home's forecast; target: today | tomorrow | week, empty = the command's text («завтра»)
            alarm     a one-off alarm; the text is the time («7:30», «завтра в 6»)
            remind    a one-off reminder; the text says what and when («через час выключить суп»)
            index     photolib's indexing; target: start | status | stop
            calendar  what is planned; target: today | tomorrow | week, empty = the command's text
            power     electricity now / today / this month
    The last seven are core/simple.py's standard commands; a time in words is read by the local router.
    text    a fixed text ("Ужин готов!"): the command needs none; {text} in it takes the command's text
Every command done leaves its tool call and result in the chat's history, else she redoes it."""
import json
import os
import re
import time
import urllib.parse
import urllib.request

from core import profile, speakers
from core.util import log

FILE = os.environ.get("EVA_COMMANDS", "/var/lib/eva/commands.json")
ASK_FOR = 300                 # s she waits for the text after a menu command
MAX_TEXT = 500                # a longer text aloud is a mistake (and paid speech synthesis)
PENDING = os.environ.get("EVA_COMMANDS_PENDING", "/var/lib/eva/commands-pending.json")


def _pending_load():
    """chat key -> [command, until]: kept over a restart of the brain - a deploy between «Сказать в детской»
    and its text sent the text to Claude (2026-11-28 20:07)."""
    try:
        with open(PENDING, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _pending_save():
    try:
        with open(PENDING + ".tmp", "w", encoding="utf-8") as f:
            json.dump(_pending, f, ensure_ascii=False)
        os.replace(PENDING + ".tmp", PENDING)
    except OSError as e:
        log("commands:", e)


_pending = _pending_load()
_ask = {"say": "Что сказать?", "telegram": "Что написать?", "where": "Кого найти?", "smart": "Что сделать?",
        "alarm": "На какое время?", "remind": "О чём и когда напомнить?"}
SIMPLE = {"wake": "device_wake", "weather": "weather", "alarm": "alarm_set", "remind": "remind", "index": "photo_indexing",
          "calendar": "calendar_day", "power": "power", "vacuum": "vacuum"}
SMART = {"id": "smart", "key": "#", "title": "Умница (платный API)", "action": "smart"}      # ours, not in the file


def ensure():
    """The first file: a command per speaker, all of them, and «где»."""
    if os.path.exists(FILE):
        return
    main, sp = speakers.conf()
    rooms = [("main", main)] + [(s["id"], s["name"]) for s in sp]
    out = [{"id": "say_" + re.sub(r"[^a-z0-9_]", "_", i), "key": str(n), "title": f"Сказать: {name}", "action": "say",
            "target": i, "text": "", "relay": False, "menu": True, "on": True} for n, (i, name) in enumerate(rooms, 1)]
    out.append({"id": "say_all", "key": "все", "title": "Сказать везде", "action": "say", "target": "all",
                "text": "", "relay": False, "menu": True, "on": True})
    out.append({"id": "where", "key": "где", "title": "Где человек", "action": "where", "target": "",
                "text": "", "relay": False, "menu": True, "on": True})
    try:
        with open(FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"commands": out}, f, ensure_ascii=False, indent=1)
        os.replace(FILE + ".tmp", FILE)
    except OSError as e:
        log("commands:", e)


def load():
    try:
        with open(FILE, encoding="utf-8") as f:
            return [c for c in json.load(f).get("commands", []) if c.get("on", True)]
    except (OSError, ValueError):
        return []


def menu():
    """The bot's menu (telegram.py setMyCommands): [{"command", "description"}]."""
    return [{"command": c["id"], "description": (c.get("title") or c["key"])[:100]} for c in load() if c.get("menu")] \
        + [{"command": SMART["id"], "description": "Умный ответ, даже если платный API выключен"}] \
        + [{"command": "help", "description": "Все короткие команды"}]


def listing():
    lines = [f"@{c['key']}{'' if _fixed(c) else ' …'} — {c.get('title') or c['action']}" for c in load()]
    return "\n".join(["Короткие команды (без платного API):"] + lines + ["@Имя? — где человек", "",
                      "@# … — умный ответ, даже если платный API выключен",
                      "/pult — пульт фильма на телевизоре (перемотка, пауза, громкость, дорожка)"])


def _fixed(c):
    """The command needs no text of its own."""
    if c["action"] == "where":
        return bool(c.get("target"))
    if c["action"] in ("wake", "weather", "index", "calendar", "power"):
        return True
    return bool(c.get("text")) and "{text}" not in c["text"]


def _parse(text):
    """-> ("cmd", command, its text) | ("where", name) | ("help",) | ("unknown", word) | None - not a command."""
    m = re.fullmatch(r"/([A-Za-z0-9_]+)(?:@\w+)?(?:\s+(.*))?", text, re.S)
    if m:
        if m.group(1).lower() == "help":
            return ("help",)
        if m.group(1).lower() == SMART["id"]:
            return ("cmd", SMART, (m.group(2) or "").strip())
        c = next((c for c in load() if c["id"] == m.group(1).lower()), None)
        return ("cmd", c, (m.group(2) or "").strip()) if c else None
    if not text.startswith("@"):
        return None
    body = text[1:].strip()
    if not body or body == "?":
        return ("help",)
    if body.startswith("#"):
        return ("cmd", SMART, body[1:].strip())
    key, _, rest = body.partition(" ")
    # a key wins over a name: «@где?» is the command
    c = next((c for c in load() if c["key"].lower() == key.lower().rstrip("?")), None)
    if c:
        return ("cmd", c, rest.strip())
    if body.endswith("?"):
        return ("where", body.rstrip("? "))
    return ("unknown", key)


def resolve(line):
    """One command line -> (command, its text); ValueError - nothing one can run as it is (core/cmdplan.py)."""
    p = _parse(line.strip())
    if p is None:
        raise ValueError("не команда")
    if p[0] == "help":
        raise ValueError("это список команд")
    if p[0] == "unknown":
        raise ValueError(f"команды @{p[1]} нет")
    if p[0] == "where":
        return {"action": "where", "key": p[1] + "?", "title": "", "target": p[1]}, ""
    return p[1], p[2]


def _ago(t):
    from skills.home import _ago as ago
    day = "" if time.strftime("%j", time.localtime(t)) == time.strftime("%j") else time.strftime("%d.%m ", time.localtime(t))
    return f"{day}{time.strftime('%H:%M', time.localtime(t))} ({ago(t)})"


def _seen(names):
    """The last time a camera recognised one of `names`: a line for the answer."""
    base = profile.service("eyes")
    try:
        with urllib.request.urlopen(base + "/cameras", timeout=4) as r:
            cams = json.loads(r.read()).get("cameras") or []
        best = None
        for n in names:
            with urllib.request.urlopen(base + "/journal?" + urllib.parse.urlencode({"hours": 24, "person": n, "limit": 20}),
                                        timeout=8) as r:
                for e in json.loads(r.read()).get("events", []):
                    who = [p for p in e["people"] if p.lower() == n.lower()]     # /journal matches a part of a name
                    t = time.mktime(time.strptime(e["start"], "%Y-%m-%d %H:%M:%S"))
                    if who and (best is None or t > best[0]):
                        best = (t, e["camera"], e["people"][who[0]], e["end"] == "now")
    except Exception as e:
        log(f"commands: eyes: {e}")
        return "📷 камеры не отвечают"
    off = not any(not c.get("off") and c.get("online") for c in cams)
    tail = "; сейчас камеры не смотрят" if off else ""
    if not best:
        return "📷 за сутки не видела" + tail
    t, cam, sim, now = best
    return f"📷 {cam}: {'в кадре сейчас' if now else _ago(t)}, сходство {sim:.2f}" + tail


def where(name, person):
    from skills import home
    import photolib
    import voices
    name = name.strip(" ?")
    prof = home._profile(name)
    names = {name} | ({voices.CALL.get(prof, prof), prof} if prof else set())
    pid = voices.PERSON.get(prof) if prof else None
    family = set()
    try:
        for u in photolib.users():
            if u.get("person_name"):
                family.add(u["person_name"])
                if (pid is not None and u.get("person_id") == pid) or u["person_name"].lower() == name.lower():
                    names.add(u["person_name"])
    except Exception as e:
        log(f"commands: photolib: {e}")
    if not prof and not any(n.lower() == name.lower() for n in family):
        return f"Не знаю, кто это: «{name}»."
    lines = [voices.CALL.get(prof, name) if prof else name]
    # the voices as who_heard has them: adults only
    if person.may("adult"):
        rows = home.heard_rows(prof, 24) if prof else []
        sure = [r for r in rows if r[2]]
        if sure:
            lines.append(f"👂 у колонки «{speakers.conf()[0]}»: {_ago(sure[-1][0])}")
        if rows and (not sure or rows[-1][0] - sure[-1][0] > 60):
            lines.append(f"👂 {'ещё ' if sure else ''}похожий голос, неуверенно: {_ago(rows[-1][0])}")
        if not rows:
            lines.append("👂 за сутки не слышала" if prof else "👂 голоса не знаю")
    lines.append(_seen(names))
    from core import mesh
    hit = mesh.node_of(name)
    if hit:                          # their Meshtastic board: the place in words (the live map - by «где Иван»)
        lines.append(mesh.tell(*hit, person)[0].split("\n")[0])
    return "\n".join(lines)


def _run(c, text, person):
    """-> (answer, (tool, its input, its result) for the history)."""
    if c["action"] == "where":
        out = where(c.get("target") or text, person)
        return out, ("who_heard", {"name": c.get("target") or text}, out)
    if c["action"] in SIMPLE:
        return _simple(c, text, person)
    said = (c.get("text") or "{text}").replace("{text}", text).strip()
    if len(said) > MAX_TEXT:
        out = f"Слишком длинно: до {MAX_TEXT} символов."
        return out, None
    if c["action"] == "telegram":
        from skills.home import send
        out = send({"name": c.get("target", ""), "text": said}, person)
        return out, ("send_message", {"name": c.get("target", ""), "text": said}, out)
    from skills.home import say_home
    out = say_home({"text": said, "where": c.get("target") or "main", "relay": bool(c.get("relay"))}, person)
    return out, ("say_at_home", {"text": said, "where": c.get("target") or "main"}, out)


def _simple(c, text, person):
    """A standard command (core/simple.py) from a short command: its target, else its text."""
    from core import router, simple
    act, arg = c["action"], (c.get("target") or "").strip()
    said = (c.get("text") or "{text}").replace("{text}", text).strip()
    low = (arg or said).lower()
    if act == "wake":
        r = {"query": arg or said}
    elif act in ("weather", "calendar"):
        r = {"day": arg if arg in ("today", "tomorrow", "week") else
             "week" if re.search(r"недел|дн", low) else "tomorrow" if "завтра" in low else
             "today" if act == "weather" or "сегодн" in low else "tomorrow",
             "_text": "" if arg else said}
    elif act == "power":
        r = {}
    elif act == "vacuum":
        from core import vacuum
        if arg in vacuum.ACTIONS:
            # a fixed action; with «start» the person's words are the room («@п кухня»)
            a, where = arg, (vacuum.where_from(said, said) or said if arg == "start" else "")
        else:
            a, where = vacuum.parse(said)
            if a == "start":
                where = vacuum.where_from(where, said)
            elif a == "status" and said and vacuum.targets(said):
                # rooms alone are a start: «@V зал, кухня» (2026-12-11, the user's own syntax)
                a, where = "start", vacuum.where_from(said, said)
        r = {"action": a, "query": where}
    elif act == "index":
        r = {"action": arg if arg in ("start", "status", "stop") else
             "start" if re.search(r"старт|запус|нач", low) else "stop" if re.search(r"стоп|останов", low) else "status"}
    else:
        # the time in words: the same local router that reads it aloud (free)
        phrase = ("ева разбуди меня " if act == "alarm" else "ева напомни ") + said
        r = router.route(phrase, named=True) or simple.time_by_rules(said)
        if r is None:
            return "Не разобрала время: роутер сейчас выключен, напиши цифрами — «7:30», «завтра в 6», «через 20 минут».", None
        r["_text"] = phrase
    try:
        return simple.run(SIMPLE[act], r, person, ask=True)
    except simple.NotSimple as e:
        log(f"command @{c['key']}: {e}")
        return "Так не разобрала: напиши это Еве обычным сообщением (например, напоминание другому человеку).", None


def handle(text, person, key):
    """A short command -> {"reply", "ask"?}; {"smart": text} - to Claude past the switch; None - not a command,
    Claude's business."""
    text = text.strip()
    waiting, until = _pending.pop(key, (None, 0))
    if waiting:
        _pending_save()
    from core import cmdplan            # «(5:00)@V зал», «@V зал -> @1 готово»
    planned = cmdplan.handle(text, person, key)
    if planned:
        return planned
    p = _parse(text)
    if p is None:
        if not waiting or time.time() > until or text.startswith("/") or "[прислан файл:" in text:
            return None
        if text.lower().strip(" .!") in ("отмена", "отменить"):
            return {"reply": "Отменила."}
        p = ("cmd", waiting, text)
    if p[0] == "help":
        return {"reply": listing()}
    if p[0] == "unknown":
        return {"reply": f"Команды @{p[1]} нет.\n\n" + listing()}
    if p[0] == "where":
        c, arg = {"action": "where", "key": p[1] + "?", "title": "", "target": p[1]}, ""
    else:
        c, arg = p[1], p[2]
        if not arg and not _fixed(c):
            _pending[key] = [c, time.time() + ASK_FOR]
            _pending_save()
            q = _ask[c["action"]]
            return {"reply": f"{c.get('title') or q}: {q[0].lower() + q[1:]} («отмена» — не надо)", "ask": q}
    if c["action"] == "smart":
        log(f"command @# for {person.name}: {arg!r}")
        return {"smart": arg}
    try:
        out, call = _run(c, arg, person)
    except Exception as e:
        log(f"command @{c['key']} for {person.name}: {e!r}")
        return {"reply": f"Не получилось: {e}"}
    log(f"command @{c['key']} for {person.name}: {arg!r} -> {out!r}")
    _remember(text, person, key, out, call)
    return {"reply": out}


def _remember(text, person, key, out, call):
    import chat
    from core import llm
    from core.util import ru_now
    tid = f"toolu_local{int(time.time() * 1000)}"
    with chat.LOCK:
        h = chat.CHATS.setdefault(key, [])
        h.append({"role": "user", "content": f"[{ru_now()}] [{person.name}] {text}"})
        if call:
            h.append({"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": call[0], "input": call[1]}]})
            h.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": call[2]}]})
        h.append({"role": "assistant", "content": out})
        llm.trim(h)
    chat.save()

"""Short commands at a time and one after another (user, 2026-12-11):

    (5:00)@V зал, кухня                    at the next 5:00: an event of the calendar (action "command")
    (завтра 7:30)@1 подъём                 «завтра» as said; (через 20 мин) / (+20) - minutes from now
    @V зал, кухня -> @1 Максим закончил    the next one when the one before has finished
    (5:00)@V зал, кухня -> @1 Максим закончил

"Finished": a vacuum start - back on its dock with no room left waiting (core/vacuum.py chain) and still there a
minute and a half later (its map put back meanwhile); anything else - at once. A step that failed (the robot did
not go, left a room undone, stood in an error) stops the rest; the sender is told in Telegram. The waits are kept
in CHAINS over a restart of the brain (a deploy mid-run). Each step runs as the short command itself
(core/commands.py): its rights checked at the time it runs, its tool call left in the chat's history.

An event:  {"action": "command", "text": "@V зал, кухня -> @1 Максим закончил", "telegram_id", "key", "by", ...}
"""
import json
import os
import re
import threading
import time
import uuid

from core.util import log

CHAINS = os.environ.get("EVA_COMMAND_CHAINS", "/var/lib/eva/command-chains.json")
SPLIT = re.compile(r"\s*(?:->|→)\s*")
WHEN = re.compile(r"^\(\s*([^()]{1,40}?)\s*\)\s*(?=[@/])")
START_BY = 300          # s: a vacuum start not seen moving by then did not happen (its map restore takes ~2 min)
DOCKED_FOR = 90         # s on the dock with nothing waiting = the run is over (after_run reboots it meanwhile)
STUCK = 1800            # s standing in an error / idle off the dock: the run will not end by itself
WAIT_MAX = 5 * 3600
_lock = threading.Lock()


# ---- reading -------------------------------------------------------------------------------

def when(spec, now=None):
    """«5:00», «05.00», «завтра 7:30», «через 20 мин», «через час», «+20» -> a datetime ahead, or None."""
    from core import simple
    s = spec.lower().strip()
    m = re.fullmatch(r"(?:через\s+|\+\s*)(\d+|пол)?\s*(мин\w*|м|ч\w*|час\w*)?", s)
    if m and (m.group(1) or m.group(2)):
        n = 30 if m.group(1) == "пол" else int(m.group(1) or 1)
        unit = m.group(2) or "мин"
        return simple.when({"minutes": n * 60 if unit.startswith("ч") else n})
    m = re.fullmatch(r"(завтра\s+)?(?:в\s+)?(\d{1,2})[:.](\d{2})", s)
    if m:
        r = {"time": f"{m.group(2)}:{m.group(3)}", "day": "tomorrow" if m.group(1) else None,
             "_text": "завтра" if m.group(1) else "-"}
        return simple.when(r)
    return None


def parse(text):
    """-> None (not a plan: a plain command or no command) | (when or None, [step lines]) | str - what is wrong."""
    text = text.strip()
    m = WHEN.match(text)
    if not m and not SPLIT.search(text):
        return None
    t = None
    if m:
        t = when(m.group(1))
        if not t:
            return f"Не поняла время «{m.group(1)}»: пиши (5:00), (завтра 7:30) или (через 20 мин)."
        text = text[m.end():]
    steps = [s for s in SPLIT.split(text) if s]
    if not steps or not all(s.startswith(("@", "/")) for s in steps):
        return None if not m else "После времени нужна команда: (5:00)@V зал."
    return t, steps


def check(steps):
    """Every step a command that needs no question back. -> what is wrong, or None."""
    from core import commands
    for s in steps:
        try:
            c, arg = commands.resolve(s)
        except ValueError as e:
            return f"{s}: {e}"
        if c["action"] == "smart":
            return f"{s}: умный ответ по расписанию и в цепочке не ставлю (платный API)."
        if not arg and not commands._fixed(c):
            return f"{s}: не хватает текста."
    return None


# ---- running -------------------------------------------------------------------------------

def _load():
    try:
        with open(CHAINS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _store(fn):
    with _lock:
        d = fn(_load())
        try:
            with open(CHAINS + ".tmp", "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(CHAINS + ".tmp", CHAINS)
        except OSError as e:
            log(f"command chain: {e}")


def _person(tid, name=None):
    from core import identity
    import photolib
    u = photolib.user_by_telegram(tid) if tid else None
    if not u:
        raise ValueError(f"no photolib user for the Telegram account of {name or '?'}")
    return identity.from_telegram(u)


def _tell(person, text):
    from skills.home import send
    try:
        send({"name": person.name, "text": text}, person)
    except Exception as e:
        log(f"command chain: telegram to {person.name}: {e}")


def _step(line, person, key):
    """One step as the short command itself. -> (answer, wait: "vacuum" | None)."""
    from core import commands
    c, arg = commands.resolve(line)
    out, call = commands._run(c, arg, person)
    log(f"command {line!r} for {person.name} -> {out!r}")
    commands._remember(line, person, key, out, call)
    wait = "vacuum" if call and call[0] == "vacuum" and (call[1] or {}).get("action") == "start" else None
    return out, wait


def _wait_vacuum(ch):
    """Until the run started at ch["since"] is over. -> None when it ended well, else why not. ch["started"] kept:
    a restart of the brain after the robot came home is not «did not go»."""
    from core import vacmapbak, vacuum
    since, started, docked, bad = ch["since"], bool(ch.get("started")), None, None
    while time.time() - since < WAIT_MAX:
        time.sleep(15)
        try:
            st = vacuum.state().get("status")
        except Exception:
            continue                    # rebooted on its dock with the reference map: a minute without Valetudo
        if st in ("cleaning", "moving", "returning", "paused"):
            if not started:
                ch["started"] = started = True
                _keep(ch)
            docked, bad = None, None
        elif not started:
            if time.time() - since > START_BY and not vacuum.chain_busy():     # lost on the dock, woken again: still to go
                return "не поехал"
            continue
        if st in ("error", "idle"):
            bad = bad or time.time()
            if time.time() - bad > STUCK:
                return "стоит не на базе" + (" в ошибке" if st == "error" else "")
        if st == "docked" and not vacuum.chain_busy() and not vacmapbak.RESTORING[0]:
            docked = docked or time.time()
            if time.time() - docked >= DOCKED_FOR:
                end = vacuum._chain.get("ended")
                if end and end[0] >= since and end[1]:
                    return "не убрал: " + ", ".join(end[1])
                return None
        else:
            docked = None
    return "не закончил за 5 часов"


def _keep(ch):
    """CHAINS holds a chain while it waits for a step to finish."""
    _store(lambda d: [x for x in d if x["id"] != ch["id"]] + ([ch] if ch.get("wait") and ch["steps"] else []))


def _next(ch, person):
    """Run the next step of `ch`. -> (its line, its answer); raises on a failure."""
    line = ch["steps"].pop(0)
    out, wait = _step(line, person, ch["key"])
    ch.update(wait=wait if ch["steps"] else None, since=time.time(), done=line, started=False)
    _keep(ch)
    return line, out


def _left(ch):
    return f" Дальше не делала: {' -> '.join(ch['steps'])}" if ch["steps"] else ""


def _follow(ch, person):
    """The rest of a chain, each after the one before has finished; the answers into Telegram (a thread)."""
    while ch["steps"]:
        if ch.get("wait") == "vacuum":
            why = _wait_vacuum(ch)
            if why:
                log(f"command chain {ch['id']}: stopped, {ch['done']!r} {why}; left: {ch['steps']}")
                _tell(person, f"{ch['done']}: {why}." + _left(ch))
                break
        try:
            line, out = _next(ch, person)
        except Exception as e:
            log(f"command chain {ch['id']}: {e!r}")
            _tell(person, f"Не получилось: {e}." + _left(ch))
            break
        _tell(person, f"{line} — {out}")
    ch["steps"] = []
    _keep(ch)


def run(steps, person, key):
    """A chain asked now: the first step here and its answer is the reply; the rest in a thread."""
    ch = {"id": uuid.uuid4().hex[:6], "steps": list(steps), "key": key, "tid": person.telegram_id, "name": person.name}
    try:
        _, out = _next(ch, person)
    except Exception as e:
        ch["steps"] = []
        _keep(ch)
        return f"Не получилось: {e}."
    if not ch["steps"]:
        return out
    # the line before the thread: it takes the steps off at once
    out = f"{out}\n{'Когда закончит' if ch.get('wait') else 'Дальше'}: {' -> '.join(ch['steps'])}"
    threading.Thread(target=_follow, args=(ch, person), daemon=True, name="command-chain").start()
    return out


def resume():
    """At the brain's start: chains left waiting by the brain before go on waiting."""
    for ch in _load():
        try:
            p = _person(ch.get("tid"), ch.get("name"))
        except Exception as e:
            log(f"command chain {ch.get('id')}: dropped at the restart: {e}")
            _store(lambda d: [x for x in d if x["id"] != ch.get("id")])
            continue
        log(f"command chain {ch['id']}: waits again for {ch.get('done')!r}, then {ch['steps']}")
        threading.Thread(target=_follow, args=(ch, p), daemon=True, name="command-chain").start()


def fire(e):
    """The calendar's handler of action "command": the steps from the event, the answers into Telegram."""
    p = _person(e.get("telegram_id"), e.get("by"))
    steps = [s for s in SPLIT.split(e.get("text") or "") if s]
    why = check(steps)
    if why:
        _tell(p, f"По расписанию не сделала: {why}")
        return
    ch = {"id": e["id"], "steps": steps, "key": e.get("key") or f"chat:{p.person_id}", "tid": p.telegram_id,
          "name": p.name}
    _follow(ch, p)


def _tid(person_id):
    """The Telegram account of a photolib person (asked aloud: the answers go there)."""
    import photolib
    try:
        return next((str(u["telegram_id"]) for u in photolib.users()
                     if person_id is not None and u.get("person_id") == person_id and u.get("telegram_id")), None)
    except Exception as e:
        log(f"command chain: photolib: {e}")
        return None


def vacuum_at(t, room, person):
    """«отправь Максима убирать зал в 5:00» in plain words (core/simple.py): the same event as «(5:00)@V зал»,
    through the vacuum's short command. -> (answer, call)."""
    from core import commands
    c = next((c for c in commands.load() if c["action"] == "vacuum" and (c.get("target") or "") in ("", "start")), None)
    if not c:
        return ("По времени пылесос ставлю короткой командой: заведи команду «пылесос» на странице «Команды», "
                "потом (5:00)@ключ зал."), None
    return schedule(t, [f"@{c['key']} {room}".strip()], person, None)


def schedule(t, steps, person, key):
    """-> the answer. An event of the calendar that runs `steps` at `t`."""
    from core import calendar as cal
    text = " -> ".join(steps)
    tid = person.telegram_id or _tid(person.person_id)
    if not tid:
        return "Не знаю твой Телеграм, а ответ по расписанию идёт туда - не поставила.", None
    try:
        e = cal.add({"title": text[:60], "when": t.strftime("%Y-%m-%d %H:%M"), "action": "command", "text": text,
                     "telegram_id": tid, "key": key or f"tg:{tid}", "by": person.name, "by_profile": person.profile,
                     "channel": person.channel})
    except ValueError as ex:
        return f"Не поставила: {ex}", None
    from core.simple import _say_time
    out = f"Поставила на {_say_time(t)}: {text} (id {e['id']})."
    return out, ("calendar_add", {"title": text[:60], "when": e["next"], "action": "command", "text": text}, out)


def handle(text, person, key):
    """From core/commands.handle: a timed command or a chain. -> {"reply"} or None (not one)."""
    p = parse(text)
    if p is None:
        return None
    if isinstance(p, str):
        return {"reply": p}
    t, steps = p
    why = check(steps)
    if why:
        return {"reply": why}
    if t is None and len(steps) == 1:
        return None
    if t is not None:
        out, call = schedule(t, steps, person, key)
        from core import commands
        commands._remember(text, person, key, out, call)
        log(f"command {text!r} for {person.name} -> {out!r}")
        return {"reply": out}
    return {"reply": run(steps, person, key)}


def start():
    from core import calendar as cal
    cal.HANDLERS["command"] = fire
    resume()

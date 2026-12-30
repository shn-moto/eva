"""Words sent home over the mesh (user, 2026-12-30), from a family board in the family channel:

    @eva>say(1)>text         aloud at home; 1, 2, ... are the keys of the Telegram commands (core/commands.py), a
                             speaker's name goes too; all | все - everywhere; without brackets - the Station
    @eva>tg>Ivan>text        to that person's Telegram, signed with the sender's name

parse() is used by core/sos.py in the Telegram process (it reads the channel, keeps the queue and answers); run() in the
brain, asked by POST 127.0.0.1:8081/mesh: the voice, the speakers and the chats' history live there."""
import re
import threading
import time

from core.util import log

SAY = re.compile(r"@\w+\s*>\s*(?:say|скажи)\s*(?:\(\s*([^()]*?)\s*\)\s*>?|>)\s*(.*)", re.S | re.I)
TG = re.compile(r"@\w+\s*>\s*(?:tg|тг|telegram|телеграм)\s*>\s*([^<>]*?)\s*>\s*(.*)", re.S | re.I)
LATE_S = 600                  # an older message says when it was written
LOCK = threading.Lock()
_done = {}                    # command id -> its answer: asked again after a lost reply, it is not said twice


def parse(text):
    """-> {"do": "say" | "tg", "to", "text"} or None - another command; to / text may be empty (a mistake to tell)."""
    m = SAY.fullmatch(text.strip())
    if m:
        return {"do": "say", "to": m[1] or "", "text": m[2].strip()}
    m = TG.fullmatch(text.strip())
    if m:
        return {"do": "tg", "to": m[1], "text": m[2].strip()}
    return None


def where(to):
    """The key of a «say» command, a speaker's name or «all» -> what core/speakers.py understands; none = the main one."""
    from core import commands
    c = next((c for c in commands.load() if c["action"] == "say" and c["key"].lower() == to.lower()), None)
    return (c.get("target") or "main") if c else to


def run(req):
    """-> {"ok", "reply"}; not ok - worth another try. An exception = the same (the network)."""
    with LOCK:
        if req["id"] in _done:
            return {"ok": True, "reply": _done[req["id"]]}
        from core.identity import Person
        from skills import home
        who = Person(req["who"], channel="mesh")
        if req["do"] == "say":
            out = home.say_home({"text": req["text"], "where": where(req["to"]), "relay": False}, who)
            ok = not out.startswith("Не сказала")          # nobody answered: maybe in a minute
        else:
            late = time.time() - req["ts"] > LATE_S
            at = f", {time.strftime('%d.%m %H:%M', time.localtime(req['ts']))}" if late else ""
            out = home.send({"name": req["to"], "text": f"📻 {req['who']} (по радио{at}): {req['text']}"}, who)
            ok = "не принял" not in out
        log(f"mesh: {req['id']} {req['do']} to {req['to']!r} for {req['who']}: {out}")
        if ok:
            _done[req["id"]] = out
            while len(_done) > 200:
                _done.pop(next(iter(_done)))
        return {"ok": ok, "reply": out}

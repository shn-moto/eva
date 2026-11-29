"""Text channels (Telegram): same Eva, same skills and memory, a conversation
of its own per person; the answer comes back whole, as text."""
import json
import os
import threading
import time

import memory
import say  # noqa: E402
from core import cost, llm, profile
from core.prompt import SILENT, system
from core.util import log, ru_now

CHATS_FILE = "/var/lib/eva/chats.json"   # the chats survive a restart, like the voice conversation
LOCK = threading.Lock()


def _load():
    try:
        d = json.load(open(CHATS_FILE, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save():
    tmp = CHATS_FILE + ".tmp"
    try:
        with LOCK:
            data = json.dumps(CHATS, ensure_ascii=False)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, CHATS_FILE)
    except OSError as e:
        log("chats save error:", e)


CHATS = _load()       # key -> [{"role", "content"}]
SMART_WINDOW = profile.tune("cost.smart_chat_window", 300)     # s after an answer past the switch: the talk goes on past it
SMART_TILL = {}       # key -> till when
SEEN = {}             # key -> ts of the newest voice line already shown in this chat (memory.recent)


def reply(text, person, key, smart=False):
    """-> (answer text, [presentations] for the channel to render). smart: past the switch «Платный API» («@# …»)."""
    smart = smart or time.time() < SMART_TILL.get(key, 0)
    # what was said with this person by voice meanwhile: from the common log in the base
    note = ""
    if person.known:
        note, SEEN[key] = memory.recent(person.profile, "telegram", SEEN.get(key), person.name)
    with LOCK:
        hist = CHATS.setdefault(key, [])
        hist.append({"role": "user", "content": f"[{ru_now()}] [{person.name}] {text}" + ("\n" + note if note else "")})
        llm.trim(hist)
        msgs = list(hist)
    if person.known:
        memory.write("user", text, speaker=person.profile, dialog=True, addressed=True, stt="telegram")
    shows = []
    rounds = []                    # the real tool calls and results go into the history
    try:
        with cost.forced(smart):
            out = llm.complete(system("chat", person), msgs, person, on_show=shows.append, record=rounds)
    except cost.PaidOff as e:
        log(f"chat: {e}")
        with LOCK:
            CHATS[key].pop()
        return "Платный API сейчас выключен (админка). Умный ответ разово: «@# вопрос».", []
    except cost.OverBudget as e:
        log("over the daily limit:", e)
        with LOCK:
            CHATS[key].pop()
        return "На сегодня я исчерпала лимит на умные ответы. Завтра снова буду на связи.", []
    if smart and not cost.paid_on():
        SMART_TILL[key] = time.time() + SMART_WINDOW      # «за какой месяц?» - the answer needs no «@#» (2026-11-29)
    out = say.untag(out.replace(SILENT, ""))      # voice emotion tags never into a chat
    with LOCK:
        CHATS[key].extend(rounds)
    save()
    if person.known and out:
        memory.write("assistant", out, speaker=person.profile, stt="telegram")
    log(f"chat {person.name}: {text[:60]!r} -> {out[:80]!r}")
    return out, shows

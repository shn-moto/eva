"""Edited messages in Telegram (app/telegram.py, 2026-12-31), the whole update loop on a stubbed Bot API and brain.
    python tools/test_telegram_edit.py"""
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp()
os.environ["EVA_COMMANDS"] = os.path.join(TMP, "commands.json")
os.environ["EVA_COMMANDS_PENDING"] = os.path.join(TMP, "pending.json")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from core import util  # noqa: E402

util.secrets = lambda: {"TELEGRAM_BOT_TOKEN": "0:test"}
import telegram as tg  # noqa: E402

with open(os.environ["EVA_COMMANDS"], "w", encoding="utf-8") as f:
    json.dump({"commands": [
        {"id": "say_main", "key": "1", "action": "say", "target": "main", "title": "say"},
        {"id": "remind", "key": "напомни", "action": "remind", "title": "remind"},
        {"id": "vacuum", "key": "V", "action": "vacuum", "title": "vacuum"}]}, f)
tg.OFFSET = os.path.join(TMP, "offset")
tg.photolib.user_by_telegram = lambda uid: {"person_name": "Иван"} if uid == "7" else None
tg.photolib.users = lambda: []
tg.live_loop = tg.sos.run = lambda *a: None
asked, sent, logged = [], [], []
tg.brain = lambda text, uid: asked.append(text) or {"reply": "ok"}
tg.log = lambda *a: logged.append(" ".join(map(str, a)))


class Done(BaseException):
    pass


def run(*updates):
    """The updates through main() -> (what reached the brain, what was sent, the log)."""
    for x in (asked, sent, logged):
        x.clear()
    batches = [[dict(u, update_id=100 + i) for i, u in enumerate(updates)]]

    def call(method, http_timeout=60, **p):
        if method == "getMe":
            return {"username": "test"}
        if method == "getUpdates":
            if not batches:
                raise Done
            return batches.pop()
        if method == "sendMessage":
            sent.append(p["text"])
        return {}
    tg.call = call
    try:
        tg.main()
    except Done:
        pass
    return list(asked), list(sent), [x for x in logged if not x.startswith("telegram up")]


def msg(i, text=None, uid=7, **more):
    return dict({"message_id": i, "chat": {"id": uid}, "from": {"id": uid}}, **({"text": text} if text else {}), **more)


bad = 0


def check(name, got, want):
    global bad
    bad += got != want
    print("ok  " if got == want else "FAIL", name, "" if got == want else f"-> {got!r}, want {want!r}")


check("the evening of 12-31: corrected and said again",
      run({"message": msg(1, "@1 тест")}, {"edited_message": msg(1, "@1 тест тест тест")})[0], ["@1 тест", "@1 тест тест тест"])
check("an edit with the same text is not done twice",
      run({"message": msg(2, "@1 раз")}, {"edited_message": msg(2, "@1 раз")})[0], ["@1 раз"])
check("reported twice, done once", run({"edited_message": msg(3, "@1 два")}, {"edited_message": msg(3, "@1 два")})[0], ["@1 два"])
check("plain text corrected into a command", run({"message": msg(4, "1 тест")}, {"edited_message": msg(4, "@1 тест")})[0], ["1 тест", "@1 тест"])
check("where", run({"edited_message": msg(5, "@Маша?")})[0], ["@Маша?"])
for n, t in enumerate(("@напомни через час суп", "@V зал", "(5:00)@1 подъём", "@1 начали -> @V зал", "@# вопрос"), 10):
    a, s, lg = run({"edited_message": msg(n, t)})
    check(f"not repeated, but told: {t}", (a, len(s), len(lg)), ([], 1, 1))
a, s, lg = run({"edited_message": msg(20, "обычный текст")})
check("ordinary text: only a log line", (a, s, len(lg)), ([], [], 1))
check("a live location: nothing at all", run({"edited_message": msg(21, location={"latitude": 1})}), ([], [], []))
a, s, lg = run({"edited_message": msg(22, "@V зал", uid=9)})
check("a stranger's edit gets no answer", (a, s), ([], []))
check("another kind of update is logged", run({"my_chat_member": {}})[2], ["telegram: an update left alone: my_chat_member"])
check("a new message as before", run({"message": msg(23, "привет")})[:2], (["привет"], ["ok"]))
print("failed:", bad)
sys.exit(bool(bad))

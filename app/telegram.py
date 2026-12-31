#!/usr/bin/env python3
"""Eva in Telegram (@shn_eva_bot): her channel to the outside world.

Long-polls the Bot API (no third-party library). Who may write to her is
photolib's business: a Telegram account of a photolib user is family. Their
message goes to the brain (127.0.0.1:8081/chat), which decides who it is and
what they may use; her answer comes back as text. Anybody else gets a polite
refusal, and their id is logged (to be added in photolib if they are family).
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import photolib  # noqa: E402
from core import cmdplan, commands, mesh, profile, sos  # noqa: E402
from core.util import log, secrets  # noqa: E402

OFFSET = "/var/lib/eva/telegram-offset"
BRAIN = "http://127.0.0.1:8081/chat"
TOKEN = secrets()['TELEGRAM_BOT_TOKEN']
API = f"https://api.telegram.org/bot{TOKEN}/"
FILES = profile.service("print")         # files sent to her are kept on the hub (services/print), not here


def call(method, http_timeout=60, **params):
    data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                   for k, v in params.items()}).encode()
    with urllib.request.urlopen(API + method, data=data, timeout=http_timeout) as r:
        res = json.loads(r.read())
    if not res.get("ok"):
        raise RuntimeError(f"{method}: {res}")
    return res["result"]


def upload(method, files, **params):
    """multipart/form-data: photolib is at home, Telegram cannot fetch it by URL."""
    boundary = uuid.uuid4().hex
    body = bytearray()
    for k, v in params.items():
        v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for name, data in files.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{name}.jpg\"\r\n"
                 f"Content-Type: image/jpeg\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(API + method, data=bytes(body),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read())
    if not res.get("ok"):
        raise RuntimeError(f"{method}: {res}")
    return res["result"]


def image(path):
    with urllib.request.urlopen(photolib.API + path, timeout=30) as r:
        return r.read()


ALBUM = 10                       # Telegram's limit for one media group


def present(chat, p):
    """A tool's presentation as Telegram sees it (docs/ARCHITECTURE.md,
    "Presentations"): photos and a person's photos as an album, one photo as a photo."""
    kind = p.get("kind")
    if kind == "live_location":
        return live_start(chat, p)
    if kind == "photo":
        upload("sendPhoto", {"p": image(f"/image/{p['id']}/full")}, chat_id=chat,
               photo="attach://p", caption=p.get("caption", "")[:1000])
        return
    if kind == "picture":
        # a picture she drew: a JPEG of it from the print service's inbox (skill artist)
        with urllib.request.urlopen(f"{profile.service('print')}/files/{p['file_id']}/jpeg?size=1568", timeout=60) as r:
            upload("sendPhoto", {"p": r.read()}, chat_id=chat, photo="attach://p", caption=p.get("caption", "")[:1000])
        return
    if kind == "person":
        items = p.get("items") or [{"id": i, "caption": ""} for i in p.get("photos", [])]
        title = p.get("name", "")
    elif kind == "photos":
        items, title = p.get("items", []), p.get("title", "")
    else:
        return
    items = items[:ALBUM]
    if not items:
        return
    files, media = {}, []
    for k, it in enumerate(items):
        try:
            files[f"p{k}"] = image(f"/image/{it['id']}/full")
        except OSError as e:
            log(f"image {it['id']}: {e}")
            continue
        m = {"type": "photo", "media": f"attach://p{k}"}
        # details of each photo, not only of the request: date, who is on it, GPS
        who = ", ".join(it.get("people") or [])
        line = " · ".join(x for x in (it.get("caption", ""), who) if x)
        cap = "\n".join(x for x in (title if not media else "", line,
                                    it.get("gps") and "GPS " + it["gps"]) if x)
        if cap:
            m["caption"] = cap[:1000]
        media.append(m)
    if len(media) == 1:
        upload("sendPhoto", files, chat_id=chat, photo=media[0]["media"], caption=media[0].get("caption", ""))
    elif media:
        upload("sendMediaGroup", files, chat_id=chat, media=media)


# --- a live map of a family member (core/mesh.py): Telegram's own live location, moved when a new point comes -----
LIVE = "/var/lib/eva/live-maps.json"     # [{"chat", "msg", "node", "ts", "lat", "lon", "until"}]: a deploy must not freeze a map
LIVE_POLL = 15
_live_lock = threading.Lock()


def map_link(p, uid):
    """The household's own web map (profile mesh.map_url) with the person's face on it: a link signed for one person
    and a time, checked by that map. Telegram's live location can only show the sender's picture - Eva's, not the
    person's (user, 2026-12-24). None - no own map: the live location goes as before."""
    url, key = mesh.map_url(), secrets().get("WHERE_LINK_SECRET")
    if not url or not key:
        return None
    body = json.dumps({"exp": int(time.time() + p["secs"]), "node": p["node"], "uid": int(uid)}, separators=(",", ":"))
    body = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    sign = base64.urlsafe_b64encode(hmac.new(key.encode(), body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
    return f"{url.rstrip('/')}/?{urllib.parse.urlencode({'where': p['node'], 'w': f'{body}.{sign}'})}"


def _live_load():
    try:
        with open(LIVE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _live_save(items):
    with open(LIVE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(items, f)
    os.replace(LIVE + ".tmp", LIVE)


def live_start(chat, p):
    """One live map of a person per chat: a new request stops the old map."""
    m = call("sendLocation", chat_id=chat, latitude=p["lat"], longitude=p["lon"], live_period=p["secs"])
    new = {"chat": chat, "msg": m["message_id"], "node": p["node"], "ts": p["ts"], "lat": p["lat"], "lon": p["lon"],
           "until": time.time() + p["secs"]}
    with _live_lock:
        items = _live_load()
        old = [x for x in items if x["chat"] == chat and x["node"] == p["node"]]
        _live_save([x for x in items if x not in old] + [new])
    for x in old:
        try:
            call("stopMessageLiveLocation", http_timeout=10, chat_id=chat, message_id=x["msg"])
        except (OSError, RuntimeError):      # over or deleted already
            pass


def live_step():
    with _live_lock:
        items = _live_load()
    if not items:
        return
    gone, moved, now = set(), {}, time.time()
    for x in items:
        key = (x["chat"], x["msg"])
        if x["until"] < now:
            gone.add(key)
            continue
        p = mesh.last(x["node"])
        if not p or p["ts"] <= x["ts"]:
            continue
        if (p["lat"], p["lon"]) != (x["lat"], x["lon"]):
            try:
                call("editMessageLocation", http_timeout=10, chat_id=x["chat"], message_id=x["msg"],
                     latitude=p["lat"], longitude=p["lon"])
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                if e.code != 400:            # busy (429) or Telegram's own trouble: the next round
                    continue
                if "not modified" not in body:      # the message was deleted or its time is over
                    log(f"live map: {body[:120]}")
                    gone.add(key)
                    continue
        moved[key] = p
    if gone or moved:
        with _live_lock:                     # read again: a map may have started meanwhile
            items = _live_load()
            for x in items:
                x.update(moved.get((x["chat"], x["msg"]), {}))
            _live_save([x for x in items if (x["chat"], x["msg"]) not in gone])


def live_loop():
    while True:
        try:
            live_step()
        except Exception as e:
            log("live map:", e)
        time.sleep(LIVE_POLL)


def remote_call(uid, action=None, to=None):
    """The film's remote (todo 2): the brain drives the film through the server -> {"text", "keyboard", "note"}."""
    req = urllib.request.Request(BRAIN.replace("/chat", "/remote"), data=json.dumps(
        {"telegram_id": uid, "action": action, "to": to}).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def _markup(kb):
    return {"inline_keyboard": [[{"text": t, "callback_data": "tv:" + d} for t, d in row] for row in kb]}


def remote_send(chat, uid):
    try:
        v = remote_call(uid)
    except OSError as e:
        log("remote:", e)
        call("sendMessage", chat_id=chat, text="Пульт сейчас недоступен, попробуй чуть позже.")
        return
    call("sendMessage", chat_id=chat, text=v["text"], reply_markup=_markup(v["keyboard"]))


def on_button(cq):
    """A button of the remote: the action, then the same message shows the film's state anew."""
    uid, data = str(cq.get("from", {}).get("id")), cq.get("data") or ""
    msg = cq.get("message") or {}
    if data.startswith("sos:"):               # core/sos.py: «Вижу» under an alarm
        return call("answerCallbackQuery", callback_query_id=cq["id"], text=sos.seen(data[4:], uid))
    if not data.startswith("tv:"):
        return call("answerCallbackQuery", callback_query_id=cq["id"])
    action, _, to = data[3:].partition(":")
    try:
        v = remote_call(uid, action, to or None)
    except OSError as e:
        log(f"remote {action}: {e}")
        return call("answerCallbackQuery", callback_query_id=cq["id"], text="Пульт не ответил, попробуй ещё раз.")
    call("answerCallbackQuery", callback_query_id=cq["id"], text=(v.get("note") or "")[:190])
    try:
        call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], text=v["text"],
             reply_markup=_markup(v["keyboard"]))
    except RuntimeError as e:
        if "not modified" not in str(e):          # the same view again: nothing to redraw
            log(f"remote view: {e}")


def brain(text, uid):
    req = urllib.request.Request(BRAIN, data=json.dumps(
        {"text": text, "telegram_id": uid, "key": f"tg:{uid}"}, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:      # reading a PDF sent to her takes a while
        return json.loads(r.read())


def _attachment(msg):
    """A photo or a file in the message -> (telegram file_id, name, mime), or None."""
    if msg.get("photo"):
        return msg["photo"][-1]["file_id"], "photo.jpg", "image/jpeg"     # the largest size
    d = msg.get("document")
    if d:
        return d["file_id"], d.get("file_name") or "file", d.get("mime_type") or ""
    return None


def keep_file(att):
    """Telegram -> the hub's inbox; -> the note she sees in the conversation."""
    tg_id, name, mime = att
    f = call("getFile", file_id=tg_id)
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{f['file_path']}", timeout=120) as r:
        data = r.read()
    req = urllib.request.Request(FILES + "/files", data=data, headers={
        "Content-Type": "application/octet-stream", "X-Name": urllib.parse.quote(name), "X-Mime": mime})
    with urllib.request.urlopen(req, timeout=60) as r:
        meta = json.loads(r.read())
    kind = {"pdf": "PDF", "image": "картинка", "office": "документ"}.get(meta["kind"], meta.get("mime") or "файл")
    pages = f", страниц {meta['pages']}" if meta["kind"] in ("pdf", "office") and meta.get("pages") else ""
    return f"[прислан файл: «{meta['name']}», {kind}{pages}, file_id={meta['file_id']}]"


def handle(msg, group=()):
    """msg: a message; group: the rest of its album (photos sent together come
    as separate messages - she answers once, with all of them)."""
    chat, user = msg["chat"]["id"], msg.get("from", {})
    uid = str(user.get("id"))
    text = (msg.get("text") or msg.get("caption") or "").strip()
    for m in group:
        text = text or (m.get("caption") or "").strip()
    try:
        family = photolib.user_by_telegram(uid)
    except Exception as e:
        log("photolib:", e)
        family = None
    if not family:
        log(f"stranger: id {uid} @{user.get('username')} {user.get('first_name')!r}: {text[:60]!r}")
        call("sendMessage", chat_id=chat, text="Привет! Я Ева, домашний помощник одной семьи. "
             "С незнакомыми я, к сожалению, не переписываюсь.")
        return
    notes = []
    for m in (msg,) + tuple(group):
        att = _attachment(m)
        if att:
            try:
                notes.append(keep_file(att))
            except Exception as e:
                log(f"file from {uid}: {e}")
                call("sendMessage", chat_id=chat, text="Файл не смогла забрать (до 20 МБ), пришли ещё раз.")
                return
    if notes:
        text = "\n".join(x for x in [text] + notes if x)
    if not text:
        call("sendMessage", chat_id=chat, text="Пока я понимаю текст, фото и файлы.")
        return
    if text == "/start":
        text = "/help"                 # the short commands, answered without Claude
    if text.split("@")[0] in ("/pult", "/remote") or text.lower() in ("пульт", "пульт тв"):
        return remote_send(chat, uid)
    log(f"{family.get('person_name')}: {text[:80]!r}")
    call("sendChatAction", chat_id=chat, action="typing")
    try:
        res = brain(text, uid)
        reply = res.get("reply") or ""
    except OSError as e:
        log("brain error:", e)
        res, reply = {}, "Ой, у меня что-то с головой, попробуй чуть позже."
    show, more = res.get("show") or [], {}
    where = next((p for p in show if p.get("kind") == "live_location"), None)
    link = where and reply and map_link(where, uid)
    if link:
        show = [p for p in show if p is not where]
        more["reply_markup"] = {"inline_keyboard": [[{"text": "🗺 Открыть карту", "web_app": {"url": link}}]]}
    if reply:
        if res.get("ask"):            # a menu command waits for its text: the answer field opens
            more["reply_markup"] = {"force_reply": True, "input_field_placeholder": res["ask"][:64]}
        call("sendMessage", chat_id=chat, text=reply[:4000], **more)
    for p in show:
        try:
            call("sendChatAction", chat_id=chat, action="find_location" if p.get("kind") == "live_location" else "upload_photo")
            present(chat, p)
        except Exception as e:
            log(f"present {p.get('kind')}: {e}")


# An edited message (2026-12-31: «@1 text» corrected instead of sent anew was dropped without a word or a log
# line, and the speaker was blamed). A short command that leaves nothing behind is done again; the others would
# set a second reminder or send the robot twice: those are asked for as a new message.
EDIT_RUNS = {"say", "where", "weather", "calendar", "power"}
_texts = {}                      # (chat, message) -> its short command as last seen: Telegram may report an edit
                                 # that did not change the text


def _note(m):
    """Remembers a short command's text. -> False when it is the one already seen."""
    key, text = (m["chat"]["id"], m["message_id"]), (m.get("text") or "").strip()
    if not text.startswith(("@", "/", "(")):
        return True
    if _texts.get(key) == text:
        return False
    _texts[key] = text
    while len(_texts) > 300:
        _texts.pop(next(iter(_texts)))
    return True


def edited(m):
    text = (m.get("text") or "").strip()
    if not text.startswith(("@", "/", "(")):
        if text:                 # a live location is "edited" all the time: not a line each
            log("an edited message left alone (not a short command)")
        return
    if not _note(m):
        return
    p = commands._parse(text) if cmdplan.parse(text) is None else None
    if p and (p[0] != "cmd" or p[1]["action"] in EDIT_RUNS):
        log(f"edited, done anew: {text[:80]!r}")
        return handle(m)
    log(f"edited, not done: {text[:80]!r}")
    if photolib.user_by_telegram(str(m.get("from", {}).get("id"))):
        call("sendMessage", chat_id=m["chat"]["id"],
             text="Исправленную команду я не выполняю, чтобы не сделать дважды: отправь её новым сообщением.")


_menus = {}                      # chat -> the menu set there
_unopened = set()                # family chats that never opened the bot: Telegram answers "chat not found"


def menus():
    """The bot's menu = the short commands (core/commands.py), in the family's chats only: a stranger
    who finds the bot does not see the rooms. Set again when the list changes."""
    try:
        want = commands.menu() + [{"command": "pult", "description": "Пульт фильма на телевизоре"}]
        users = [str(u["telegram_id"]) for u in photolib.users() if u.get("telegram_id")]
    except Exception as e:
        log("menu:", e)
        return
    for uid in users:
        if _menus.get(uid) == want:
            continue
        try:
            call("setMyCommands", http_timeout=10, commands=want, scope={"type": "chat", "chat_id": int(uid)})
            _menus[uid] = want
            log(f"menu: {len(want)} commands for {uid}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            _menus[uid] = want         # not asked again until the list changes or the chat writes to her
            if "chat not found" in body:
                # a family account that never pressed Start: no menu is possible until it does, nothing
                # is wrong (2026-12-07: two such accounts logged a bare "400 Bad Request" on every start)
                _unopened.add(uid)
            else:
                log(f"menu for {uid}: {e.code} {body[:200]}")
        except Exception as e:         # the network: tried again on the next poll
            log(f"menu for {uid}: {e}")


def main():
    try:
        offset = int(open(OFFSET).read())
    except (OSError, ValueError):
        offset = 0
    me = call("getMe")
    try:
        n = sum(1 for u in photolib.users() if u.get("telegram_id"))
    except Exception:
        n = "?"
    log(f"telegram up: @{me['username']}, family accounts from photolib: {n}")
    threading.Thread(target=live_loop, daemon=True, name="live-maps").start()
    threading.Thread(target=sos.run, args=(call, map_link), daemon=True, name="sos").start()
    while True:
        menus()
        try:
            ups = call("getUpdates", http_timeout=70, offset=offset, timeout=50)   # long poll 50 s
        except Exception as e:  # network away: try again a bit later
            log("poll error:", e)
            time.sleep(5)
            continue
        # an album (several photos at once) comes as messages with one
        # media_group_id: they go to her together, as one message
        albums = {}
        for u in ups:
            g = (u.get("message") or {}).get("media_group_id")
            if g:
                albums.setdefault(g, []).append(u["message"])
        for u in ups:
            offset = u["update_id"] + 1
            with open(OFFSET, "w") as f:
                f.write(str(offset))
            if u.get("callback_query"):
                try:
                    on_button(u["callback_query"])
                except Exception as e:
                    log("button error:", e)
                continue
            if u.get("edited_message"):
                try:
                    edited(u["edited_message"])
                except Exception as e:
                    log("edit error:", e)
                continue
            m = u.get("message")
            if not m:
                log("telegram: an update left alone:", ", ".join(k for k in u if k != "update_id"))
                continue
            _note(m)
            chat = str((m.get("chat") or {}).get("id"))
            if chat in _unopened:          # the bot was just opened there: its menu goes on the next poll
                _unopened.discard(chat)
                _menus.pop(chat, None)
            g = m.get("media_group_id")
            if g and albums.get(g) and albums[g][0] is not m:
                continue                      # handled with the first of its album
            try:
                handle(m, tuple(albums.get(g, [])[1:]) if g else ())
            except Exception as e:
                log("handle error:", e)


if __name__ == "__main__":
    main()

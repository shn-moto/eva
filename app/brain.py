#!/usr/bin/env python3
"""Eva's brain: wiring of the core, the skills and the channels
(docs/ARCHITECTURE.md). Abilities live in app/skills, the voice conversation in
dialog.py, text channels in chat.py.

    POST 127.0.0.1:8081/utterance   {"text", "voice", "speech_start", ...}   (ear.py)
    POST 127.0.0.1:8081/chat        {"text", "telegram_id" | "who", "key"} -> {"reply", "show"}  (telegram.py)
"""
import http.server
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import anthropic  # noqa: E402

import chat  # noqa: E402
import dialog  # noqa: E402
import memory  # noqa: E402
import music  # noqa: E402
import photolib  # noqa: E402
import say  # noqa: E402
import slideshow  # noqa: E402
from core import body, cost, hub_ear, identity, llm, screen, skills, speech  # noqa: E402
from core.speech import ui  # noqa: E402
from core.util import log, secrets  # noqa: E402


def chat_person(req):
    """The text channel's sender as a Person: a photolib user by Telegram id."""
    tid = req.get("telegram_id")
    if tid is not None:
        u = photolib.user_by_telegram(tid)
        if u:
            return identity.from_telegram(u)
    return identity.GUEST


_COPIES = {}      # the admin page's map copies: name -> (map, its fit, the fit drawn, anchors)

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        out = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        if self.path == "/debug/threads":
            # where every thread stands (127.0.0.1 only): the first look when she hangs
            import traceback
            names = {t.ident: t.name for t in threading.enumerate()}
            out = {f"{names.get(i, '?')} {i}": "".join(traceback.format_stack(f)[-6:])
                   for i, f in sys._current_frames().items()}
            out["speech"] = {"queue": dialog.VOICE.text_q.qsize(), "step": dialog.VOICE.synth_step,
                             "since": round(time.time() - dialog.VOICE.synth_at, 1), "gen": dialog.VOICE.gen,
                             "speaking": dialog.VOICE.speaking(), "pending": len(dialog.VOICE.pending)}
            return self._json(200, out)
        if self.path.startswith("/vacuum/"):
            # the admin page «Пылесос» (services/admin): the map, the fit, a zone shown before it is cleaned
            import urllib.parse
            from core import vacmap, vacuum
            u = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            try:
                if u.path == "/vacuum/drive":
                    from core import vacdrive
                    return self._json(*vacdrive.look(q.get("sid"), int(q.get("n") or 0), grid=int(q["g"]) if q.get("g") else None))
                if u.path == "/vacuum/maps":
                    from core import vacmapbak
                    return self._json(200, {"copies": vacmapbak.copies(), "restoring": vacmapbak.RESTORING[0]})
                if u.path == "/vacuum/map":
                    copy = q.get("copy")
                    hit = _COPIES.get(copy) if copy else None
                    if hit:                     # a copy never changes: the robot is not asked twice (2026-12-11)
                        d, cal, al, anc = hit
                    else:
                        if copy:                # a copy from the robot's history (vacmapbak), drawn with its own fit
                            from core import vacmapbak
                            raw, cal = vacmapbak.copy_map(copy)
                            d = vacmap.decode(raw)
                        else:
                            d = vacmap.decode(vacuum._call("/state/map", timeout=8))
                        al, anc = (cal or vacuum.align()) if copy else vacuum.align(), []
                        if al and not d["default"] and vacuum.home():
                            try:
                                anc = vacmap.anchors(vacuum.home(), d, al)
                            except Exception as e:
                                log(f"vacuum: anchors: {e}")
                        if copy and cal:        # drawn with the fit in use it follows that fit: not kept
                            while len(_COPIES) >= 12:
                                _COPIES.pop(next(iter(_COPIES)))
                            _COPIES[copy] = (d, cal, al, anc)
                    st = vacuum.state()
                    from core import vacslip, vacvoice      # the zone Eva gave it (the page draws it while it cleans one)
                    zone = None if copy or not vacslip._st["zone"] else {"rects": vacslip._st["zone"], "name": vacslip._st.get("zone_name") or ""}
                    return self._json(200, dict(d, state=dict(st, mute=vacvoice.muted()), align=al, anchors=anc, copy=copy or None, zone=zone,
                                                copy_fit=bool(cal) if copy else None,
                                                auto=vacuum._jread(vacuum.AUTO, {}), last=vacuum._watch["last"]))
                if u.path == "/vacuum/zones" and q.get("all"):
                    zs, why = vacuum.all_zones()
                    return self._json(200, {"zones": zs, "why": why})
                if u.path == "/vacuum/zones":
                    t, z, why = vacuum.plan_zones(q.get("where", ""))
                    return self._json(200, {"target": t, "rects": z, "why": why})
            except Exception as e:
                return self._json(502, {"detail": f"пылесос: {e}"})
        if self.path == "/health":
            # busy: answering, a tool (a picture) running, or speaking - deploy/linux.sh waits for it
            from core import vacuum
            busy = llm.ACTIVE[0] > 0 or dialog.VOICE.busy_until > time.time() or vacuum.busy()
            return self._json(200, {"ok": True, "model": llm.MODEL, "busy": busy})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/debug/say":
            # a sentence through the whole voice path (127.0.0.1 only): the check after a fix
            req = json.loads(body)
            dialog.VOICE.say(req.get("text") or "Проверка связи.", to=req.get("to"))
            return self._json(200, {"ok": True})
        if self.path == "/sos":
            # core/sos.py in the Telegram process: an SOS from the mesh, aloud (127.0.0.1 only)
            from core import alarm
            try:
                alarm.announce(json.loads(body), dialog.VOICE)
                return self._json(200, {"ok": True})
            except (ValueError, KeyError):
                return self._json(400, {"error": "bad request"})
        if self.path == "/mesh":
            # core/sos.py: words from the mesh, aloud or to a Telegram chat (127.0.0.1 only)
            from core import meshmsg
            try:
                return self._json(200, meshmsg.run(json.loads(body)))
            except (ValueError, KeyError):
                return self._json(400, {"error": "bad request"})
            except Exception as e:
                log(f"mesh: {e!r}")
                return self._json(200, {"ok": False, "reply": type(e).__name__})
        if self.path == "/chat":
            try:
                req = json.loads(body)
                person = chat_person(req)
                if not person.known:
                    return self._json(403, {"error": "unknown sender"})
                from core import commands        # short commands: by rules, no Claude
                done = commands.handle(req["text"], person, req.get("key") or f"chat:{person.person_id}")
                if done and "smart" not in done:
                    return self._json(200, dict(done, show=[]))
                if not done:
                    # a standard command in plain words («включи комп», «погода на завтра»): the local
                    # router and a rule, not Claude (core/simple.py, todo 1)
                    from core import simple
                    key = req.get("key") or f"chat:{person.person_id}"
                    try:
                        hit = simple.route_text(req["text"], person)
                    except Exception as e:
                        log(f"simple: {e!r} - to Claude")
                        hit = None
                    if hit:
                        commands._remember(req["text"], person, key, hit[0], hit[1])
                        return self._json(200, {"reply": hit[0], "show": hit[2]})
                text, shows = chat.reply(done["smart"] if done else req["text"], person,
                                         req.get("key") or f"chat:{person.person_id}", smart=bool(done))
                return self._json(200, {"reply": text, "show": shows})
            except (ValueError, KeyError):
                return self._json(400, {"error": "bad request"})
            except anthropic.APIError as e:
                log("chat error:", e)
                return self._json(200, {"reply": "Ой, я сейчас не могу ответить, попробуй чуть позже.", "show": []})
        if self.path == "/vacuum/maps":
            # «Сделать эталоном» on the admin page: by hand only (core/vacmapbak.py); docked - into its head at once
            from core import vacmapbak, vacuum
            try:
                name, why = vacmapbak.approve((json.loads(body or b"{}").get("approve") or "").strip())
                if not name:
                    return self._json(400, {"detail": why})
                now = vacuum.state().get("status") == "docked" and not vacmapbak.RESTORING[0]
                if now:
                    threading.Thread(target=vacmapbak.restore, daemon=True, name="vacuum-ref").start()
                return self._json(200, {"name": name, "reply": f"Эталон теперь {name}. " + (
                    "Кладу его роботу в голову: он перезагрузится на базе, минуты две." if now else
                    "Роботу в голову он попадёт, когда тот вернётся на базу.")})
            except Exception as e:
                return self._json(502, {"detail": f"пылесос: {e}"})
        if self.path == "/vacuum/drive":
            from core import vacdrive
            try:
                return self._json(*vacdrive.command(json.loads(body or b"{}")))
            except Exception as e:
                return self._json(502, {"detail": f"пылесос: {e}"})
        if self.path in ("/vacuum/act", "/vacuum/fit"):
            from core import vacuum
            try:
                req = json.loads(body or b"{}")
                if self.path == "/vacuum/fit":
                    return self._json(200, {"fit": vacuum.fit_now(force=True)})
                return self._json(200, {"reply": vacuum.act(req.get("action") or "status", req.get("where") or "")})
            except Exception as e:
                return self._json(502, {"detail": f"пылесос: {e}"})
        if self.path == "/remote":
            # the film's remote in Telegram (telegram.py): family only, no Claude, no dialog
            try:
                req = json.loads(body)
                if not chat_person(req).known:
                    return self._json(403, {"error": "unknown sender"})
                import library
                return self._json(200, library.remote(req.get("action"), req.get("to")))
            except (ValueError, KeyError):
                return self._json(400, {"error": "bad request"})
        self.send_response(204)
        self.end_headers()
        if self.path == "/utterance":
            try:
                dialog.on_phrase(json.loads(body))
            except ValueError:
                pass


class VacuumHandler(Handler):
    """Only /vacuum/* - for the admin page in its container. Served on the docker bridge (not the LAN), and
    never /chat: that one trusts the sender's Telegram id and stays on 127.0.0.1."""
    def do_GET(self):
        if not self.path.startswith("/vacuum/"):
            return self._json(404, {"error": "not found"})
        super().do_GET()

    def do_POST(self):
        if not self.path.startswith("/vacuum/"):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            return self._json(404, {"error": "not found"})
        super().do_POST()


def start_vacuum_api():
    bind = os.environ.get("EVA_VACUUM_API", "172.17.0.1:8082")
    host, port = bind.rsplit(":", 1)
    try:
        srv = http.server.ThreadingHTTPServer((host, int(port)), VacuumHandler)
    except OSError as e:
        log(f"vacuum api: not on {bind}: {e}")
        return
    threading.Thread(target=srv.serve_forever, daemon=True, name="vacuum-api").start()


def start_slideshow():
    """Family photos on the TV when nobody needs her (app/slideshow.py)."""
    import time
    started = time.time()                # a fresh start counts as activity: no slideshow right away

    def busy():
        return bool(dialog.music_down()) or dialog.PENDING["text"] is not None

    def last_activity():
        # music is not activity: the slideshow runs over it and names the track; the TV switched on
        # is: the slideshow came at once, the face never seen first (2026-12-09)
        return max(dialog.state["last_spoke"], dialog.state.get("asked_at", 0.0), screen.state["touched"],
                   dialog.VOICE.busy_until, started, tv.STATE["on_at"])

    def screen_free():
        return screen.state["p"] is None

    from core import tv                  # the TV on the network = on (core/tv.py)
    tv.start()
    threading.Thread(target=slideshow.run, args=(busy, last_activity, screen_free, screen.back, tv.on),
                     daemon=True).start()


if __name__ == "__main__":
    skills.load()
    skills.start_refresher()
    log(f"history restored: {dialog.load_history()} messages")
    threading.Thread(target=dialog.worker, daemon=True).start()
    threading.Thread(target=dialog.attention_watch, daemon=True).start()
    threading.Thread(target=screen.watch, daemon=True).start()
    from core import calendar          # the scheduler: reminders, alarms, birthdays (skills/calendar)
    calendar.start()
    from core import cmdplan           # short commands at a time / one after another: its calendar action, waits
    cmdplan.start()
    from core import listeners         # rules over every logged phrase (the admin page edits them)
    listeners.start()
    from core import commands          # short commands of Telegram (the admin page «Команды»)
    commands.ensure()
    from core import imaginarium       # the board game: her cameras (the admin page «Имаджинариум»)
    imaginarium.ensure()
    imaginarium.restore()
    threading.Thread(target=imaginarium.keep_awake, daemon=True).start()
    from core import watchers          # camera scenarios over the eyes' events (the admin page «Глаза»)
    watchers.start()
    from core import vacuum
    vacuum.watch()                       # the robot's map laid on the plan after each run
    start_vacuum_api()
    # the body on the Station (app/body.py): its events in. A restart of the brain
    # ends the music - its queue lived here - so the body's mpg123 stops too and
    # the TV does not keep showing the player
    body.start()
    body.post("/music", {"cmd": "STOP"})
    import library
    library.ring_to_tv()               # while a film plays the volume ring turns the TV
    library.folder_after_film()        # a film ended (any way): its folder on her screen
    # on the hub (the container) the ear's utterances come straight from the hub's
    # ear; on the Station the ear posts them to /utterance as before
    if os.environ.get("EVA_HEAR_EVENTS"):
        hub_ear.start(dialog.on_phrase)
    music._flag(False)
    screen.redraw()                    # what was on the TV before a restart (screen.json), else the face
    # the music goes down when she is called by name, answers or talks
    music.PLAYER.busy = dialog.music_down
    # the status bar on the TV: the numbers after every Claude call, and now
    cost.on_change = lambda: threading.Thread(target=ui, args=(cost.stats(),), daemon=True).start()
    cost.on_change()

    def new_day():
        """The status bar's numbers are sent after a Claude call: at midnight nobody called,
        and the morning TV showed yesterday's spend over the limit (2026-11-26) - a new
        day's zeros go out by themselves."""
        day = time.strftime("%Y-%m-%d")
        while True:
            time.sleep(30)
            if time.strftime("%Y-%m-%d") != day:
                day = time.strftime("%Y-%m-%d")
                cost.on_change()
    threading.Thread(target=new_day, daemon=True).start()

    def station_booted(h):
        """The Station came up (power, reboot): the face, then the greeting in her current voice -
        not the Station's own eva-greet (Eve's voice, then the slideshow straight away, 2026-11-26)."""
        for _ in range(60):               # the TV page first: the greeting comes with the face
            if (body.get("/health") or {}).get("ui_pages"):
                break
            time.sleep(1)
        slideshow.stop("the Station booted")
        dialog.state["last_spoke"] = time.time()   # the slideshow waits its usual pause from now
        screen.redraw()
        speech.ui({"type": "avatar", "mode": say.avatar()})
        dialog.VOICE.say("Система загружена. Я готова.")
    body.on("boot", station_booted)

    def warm():
        """The voice cache through a pause (llm.keepalive) - only after today's first real
        voice turn and only while that cache lives (llm.warm_due): no talk, no spend."""
        from core import identity
        from core.prompt import system
        while True:
            time.sleep(60)
            if not llm.warm_due():
                continue
            try:
                cost.check()
                llm.keepalive(system("voice", identity.GUEST), list(dialog.history), identity.GUEST)
            except Exception as e:
                # failed or over the limit: the chain ends here (warm_due sees the cache age
                # out), not a retry every minute ("3.00 of 3.00 USD" each minute, 2026-11-26)
                llm.stop_warm()
                log(f"cache warm: {e}")
    threading.Thread(target=warm, daemon=True).start()
    threading.Thread(target=music.PLAYER.duck_watch, daemon=True).start()
    start_slideshow()
    # "секунду, посмотрю" must sound at once: its speech is made now, once, and cached
    # the fillers and the slow commands' first lines are made ahead: said while an action runs, never late
    early = [x for x in dialog.EARLY_SAY.values() if x != "filler"] + [imaginarium.SHOT_SAY]
    threading.Thread(target=lambda: [say.tts(f) for f in dialog.FILLERS + early], daemon=True).start()
    from core import alarm             # an SOS from the mesh aloud (core/sos.py asks)
    threading.Thread(target=alarm.prepare, daemon=True, name="alarm-prepare").start()
    threading.Thread(target=speech.buttons, args=(dialog.VOICE,), daemon=True).start()
    threading.Thread(target=speech.volume_ring, daemon=True).start()
    dsn = secrets().get("ASSISTANT_PG_DSN")
    if dsn:
        threading.Thread(target=memory.shipper, args=(dsn, log), daemon=True).start()
    log(f"voices known: {dialog.VOICES.names()}, guests: {dialog.VOICES.guests()}")
    log(f"brain up: {llm.MODEL}, effort {llm.EFFORT}")
    http.server.ThreadingHTTPServer(("127.0.0.1", 8081), Handler).serve_forever()

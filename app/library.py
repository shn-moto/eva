"""The media library ("медиатека"): the hub's own folders of video and music (services/music/video.py), chosen on the
admin page «Ресурсы». Folders and files as tiles on the TV (posters cut from the films, covers of the
music); a film goes to the DLNA renderer chosen there (a TV's own player - the Station does not decode
it), music plays through the Station like any track. A whole folder plays as a series / an album.
Driven only by the local router (dialog.local: library_open / library_find / screen_open / screen_back /
video_control) - never through the paid API: Sonnet opened it for $0.19 and the user ruled that local
resources must not cost a cent (2026-11-27). Claude has no tool for it."""
import json
import re
import urllib.parse
import urllib.request

import music
from core import screen
from core.skills import Result

KINDS = ("video", "music")


def _get(path, timeout=30):
    return music._get(path, timeout)


def _target(args):
    """The item the request is about: by its number on the TV, else by path."""
    n = args.get("n")
    if n:
        p = screen.state.get("p") or {}
        items = (p.get("items") or []) if p.get("kind") == "library" else []
        if not 1 <= n <= len(items):
            raise ValueError(f"на экране нет номера {n}")
        it = items[n - 1]
        return it["path"], it["folder"], p.get("lib", "video")
    return args.get("path") or "", None, args.get("kind") or "video"


def _tile(args):
    """The tile the request names by its number, or {}."""
    n, p = args.get("n"), screen.state.get("p") or {}
    items = (p.get("items") or []) if p.get("kind") == "library" else []
    return items[n - 1] if n and 1 <= n <= len(items) else {}


# «включи все», «запусти эту папку», «играй весь альбом» with the tiles up: the open folder whole, by rules
# (2026-12-30 17:53: «играй все» was dropped as a stop word, «запусти эту папку» played its first track only,
# «включи всю папку» opened the library anew). Every word must be known: «включи весь свет», «включи папку три»
# are other requests.
_PLAY = {"включи", "включай", "играй", "сыграй", "проиграй", "запусти", "запускай", "поставь", "ставь"}
_WHOLE = {"все", "всё", "всю", "весь", "целиком", "полностью", "подряд", "папку", "папки", "альбом"}
_ALSO = {"эту", "этот", "этой", "это", "из", "в", "здесь", "тут", "отсюда", "музыку", "песни", "треки", "серии",
         "сезон", "пожалуйста", "ну", "давай", "а", "мне", "нам"}


def says_play(text):
    """«включи / запусти / играй …», not «открой / покажи»: a folder's number then means its music, not its tiles."""
    return bool(set(re.findall(r"\w+", text.lower())) & _PLAY)


def whole_folder(words):
    """The words (her name taken off) ask for the folder on the screen: "all", "bare" (just «включай») or None."""
    p = screen.state.get("p") or {}
    if p.get("kind") != "library" or any(it.get("from") for it in p.get("items") or []):
        return None                    # «продолжить или сначала?» is on the tiles: not a folder
    w = set(words)
    if not w & _PLAY or w - _PLAY - _WHOLE - _ALSO:
        return None
    if w & _WHOLE:
        return "all"
    # «включай» alone: what is open, but never the whole library from its first page. Not «включи» / «запусти»:
    # those are the beginning of a request the ear cut (2026-12-31: «ева включи» | «четыре»)
    return "bare" if w <= {"включай", "играй", "запускай"} and len(words) == 1 and p.get("dir") and p.get("parent") else None


# The tiles a music queue was started from: «Ева, назад» in the player brings them back, the music goes on
# (user, 2026-12-31: the only way back to the library was a stop).
_FROM = {"p": None, "page": 0}
_TRACK_WORDS = re.compile(r"^(трек|песн|музык|композиц|предыдущ)")


def over_music(action, words):
    """«назад» / «дальше» said by name while music plays, when they mean the tiles and not the tracks:
    in the player «назад» = the tiles it was started from; over the tiles - the folder above (from the first page
    out to the player) and the pages. «предыдущий трек», «следующая песня» stay the music's. -> what was done or None."""
    if any(_TRACK_WORDS.match(w) for w in words):
        return None
    p = screen.state.get("p")
    if p is None:
        if action != "previous" or not (music.PLAYER.now() or {}).get("lib") or not _FROM["p"]:
            return None
        screen.present(_FROM["p"], _FROM["page"])
        return "the library"
    if p.get("kind") != "library":
        return None
    if action == "next":
        if len(p.get("items") or []) <= screen.PER_PAGE_LIB:
            return None
        screen.act("next")
        return "the next page"
    if screen.state.get("page"):
        screen.act("prev")
        return "the page before"
    if not p.get("parent"):
        screen.act("close")
        return "the player"
    out = browse({"up": True}, None)
    if getattr(out, "show", None):
        screen.present(out.show)
    return "the folder above"


def _tracks(paths, known=None):
    """The queue: names from the tags come a moment later (_name_tracks), the sound does not wait for them."""
    return [{"title": (known or {}).get(f) or f.rsplit("/", 1)[-1].rsplit(".", 1)[0], "url": f, "lib": True,
             "thumb": music.SERVICE + "/cover?url=" + urllib.parse.quote(f, safe="")} for f in paths]


def _name_tracks(tracks, d):
    import threading
    from core.util import log

    def go():
        try:
            names = {x["path"]: x["name"] for x in _get(f"/library/files?kind=music&names=1&dir={urllib.parse.quote(d)}", 60)}
        except (OSError, ValueError, TypeError, KeyError) as e:
            log(f"library: names of the tracks: {e}")
            return
        for t in tracks:
            if names.get(t["url"]):
                t.update(title=names[t["url"]], named=True)      # as on the tiles, whatever /info says later
        if music.PLAYER.now() in tracks:
            music.PLAYER.view()
    threading.Thread(target=go, daemon=True, name="track-names").start()


# A film stopped midway and opened again: «продолжить или сначала», as players ask (user, 2026-12-10).
# The music service keeps the places; the answer comes by voice (dialog.resume_answer) or by a tile.
_ASK = {"path": None, "all": False, "at": 0.0}
ASK_S = 90


def _ru_upto(t):
    """«до 1 часа 11 минут» - the place in words: the TTS reads «1:11:17» badly."""
    h, m = int(t) // 3600, int(t) % 3600 // 60
    gen = lambda n, one, many: f"{n} {one if n % 10 == 1 and n % 100 != 11 else many}"
    return "до " + " ".join(x for x in (gen(h, "часа", "часов") if h else "", gen(m, "минуты", "минут") if m or not h else "") if x)


def ask_pending():
    return dict(_ASK) if _ASK["path"] and __import__("time").time() - _ASK["at"] < ASK_S else None


def _ask_show(r, all_):
    import os
    import time
    path = r["path"]
    _ASK.update(path=path, all=all_, at=time.time())
    src = music.SERVICE + "/library/poster?kind=video&path=" + urllib.parse.quote(path)
    tiles = [{"name": f"Продолжить с {_hms(r['pos'])}", "path": path, "folder": False, "src": src, "from": "resume",
              "all": all_},
             {"name": "С начала", "path": path, "folder": False, "src": src, "from": "start", "all": all_}]
    pres = {"kind": "library", "lib": "video", "title": r.get("title"), "dir": os.path.dirname(path),
            "parent": os.path.dirname(path), "items": tiles}
    out = Result(f"{r.get('title')} был остановлен на {_hms(r['pos'])} из {_hms(r.get('dur'))}. Спросила, продолжить "
                 f"или сначала; на экране: 1. продолжить, 2. с начала. Если ответить больше нечего - ответь <молчу>.", pres)
    out.say = f"Досмотрели {_ru_upto(r['pos'])}. Продолжить или сначала?"
    return out


def _show(r, kind, title):
    items = r.get("items") or []
    tiles = [{"name": it["name"], "path": it["path"], "folder": it["folder"], "count": it.get("count"),
              "src": music.SERVICE + it["poster"]} for it in items]
    pres = {"kind": "library", "lib": kind, "title": title, "dir": r.get("dir"), "parent": r.get("parent"),
            "items": tiles}
    lines = [f"{k}. {it['name']}" + (f" (папка, {it.get('count')})" if it["folder"] else "")
             for k, it in enumerate(items[:60], 1)]
    head = f"Показала на экране {title}: {len(items)}" + (" (пронумерованы)." if items else ", пусто.")
    return Result(head + "\n" + "\n".join(lines) + ("\n…" if len(items) > 60 else ""), pres)


def browse(args, person):
    try:
        if args.get("query"):
            kind = args.get("kind") or "video"
            r = _get(f"/library/find?kind={kind}&q={urllib.parse.quote(args['query'])}")
            return _show(r, kind, f"найдено «{args['query']}»")
        if args.get("up"):
            p = screen.state.get("p") or {}
            path, kind = (p.get("parent") or ""), p.get("lib", args.get("kind") or "video")
        else:
            path, folder, kind = _target(args)
            if folder is False:
                return "Это файл, не папка: его можно включить (library_play)."
        r = _get(f"/library/list?kind={kind}&dir={urllib.parse.quote(path)}")
    except (OSError, ValueError) as e:
        return f"Медиатека недоступна: {e}"
    if r.get("error"):
        return r["error"]
    name = path.rstrip("/").rsplit("/", 1)[-1] if path else ("видеотека" if kind == "video" else "музыка")
    if not path and not r.get("items"):
        return "В медиатеке не задано ни одной папки (админка, «Ресурсы»)."
    return _show(r, kind, name)


def play(args, person):
    try:
        if args.get("here"):               # the folder on the screen, whole (whole_folder)
            p = screen.state.get("p") or {}
            path, folder, kind = p.get("dir") or "", True, p.get("lib", "video")
            if not path:
                return "Сначала открой папку."
        else:
            path, folder, kind = _target(args)
        if not path:
            return "Что включить? Назови номер на экране или путь."
        if kind == "video":
            tile = _tile(args)
            frm = args.get("from") or tile.get("from") or "ask"
            all_ = args.get("all") or args.get("here") or tile.get("all")
            r = _get(f"/dlna/play?path={urllib.parse.quote(path)}&all={'1' if all_ else '0'}&from={frm}", 60)
            if r.get("error"):
                return f"Не получилось: {r['error']}"
            if r.get("ask"):
                return _ask_show(r, bool(all_))
            _ASK["path"] = None
            screen.act("close")        # the TV shows the film now, not her tiles
            send_remote(person, r.get("title"))
            series = f", серия {r['index']} из {r['count']}, следующие пойдут сами" if r.get("count", 1) > 1 else ""
            return f"Включила на телевизоре: {r.get('title')}{series}. Если ответить больше нечего - ответь <молчу>."
        if folder or args.get("all"):
            d = path if folder else path.rsplit("/", 1)[0]
            files = _get(f"/library/files?kind=music&dir={urllib.parse.quote(d)}")
            tracks = _tracks(files)
            if not folder:
                i = files.index(path) if path in files else 0
                tracks = tracks[i:] + tracks[:i]
        else:
            # a track picked on its folder's tiles goes on with the rest of that folder, as players do: one song,
            # then silence (user, 2026-12-30). Not its subfolders, no wrap; a track found by search plays alone.
            queue, d = [path], path.rsplit("/", 1)[0]
            if args.get("n") and (screen.state.get("p") or {}).get("dir") == d:
                try:
                    files = [f for f in _get(f"/library/files?kind=music&dir={urllib.parse.quote(d)}")
                             if f.rsplit("/", 1)[0] == d]
                    queue = files[files.index(path):]
                except (OSError, ValueError, TypeError):
                    pass                   # no list: the track itself still plays
            tracks = _tracks(queue, {path: _tile(args).get("name")})
        if not tracks:
            return "В папке нет музыки."
        p = screen.state.get("p") or {}
        _FROM.update(p=p if p.get("kind") == "library" and p.get("lib") == "music" else None,
                     page=screen.state.get("page") or 0)
        music.PLAYER.play(tracks)
        _name_tracks(tracks, d)
        screen.act("close")            # the player comes up instead of the tiles
        return (f"Включила: {tracks[0]['title']}" + (f", в очереди ещё {len(tracks) - 1}" if len(tracks) > 1 else "")
                + ". Вслух про музыку ничего не говори; если ответить больше нечего - ответь <молчу>.")
    except (OSError, ValueError, json.JSONDecodeError) as e:
        return f"Не получилось: {e}"


def control(args, person):
    a = args["action"]
    try:
        if a == "status":
            r = _get("/dlna/state")
        else:
            r = film_control(a, args.get("to"))
    except OSError as e:
        return f"Не получилось: {e}"
    if r.get("error"):
        return r["error"]
    if not r.get("count"):
        return "Видео не играет." if a == "status" else "Готово."
    m, s = divmod(r.get("pos") or 0, 60)
    return (f"{r.get('title')}: {'пауза' if r.get('state') == 'paused' else r.get('state')}, {m // 60}:{m % 60:02d}:{s:02d}"
            + (f" из {r['dur'] // 3600}:{r['dur'] % 3600 // 60:02d}:{r['dur'] % 60:02d}" if r.get("dur") else "")
            + (f", серия {r['index']} из {r['count']}" if r["count"] > 1 else ""))


# ---- a film playing: its state, and the Station's ring as the TV's volume ----
_FILM = {"at": 0.0, "st": None}
RING_SCALE = 2.0      # TV volume units per percent of the ring: a click (0.5 %) is one step, as on its remote


def film():
    """The film on the TV now ({"state", "title", ...}) or None; asked at most once in 2 s."""
    import time
    if time.time() - _FILM["at"] > 2:
        try:
            st = _get("/dlna/state", 2)
        except (OSError, ValueError):
            st = None
        _FILM.update(at=time.time(), st=st if st and st.get("count") and st.get("state") != "idle" else None)
    return _FILM["st"]


def film_control(action, to=None):
    """-> the service's answer (dict); the cached state is dropped - a stop ends the film."""
    q = f"&to={urllib.parse.quote(str(to))}" if to is not None else ""
    _FILM["at"] = 0.0
    return _get(f"/dlna/control?action={action}{q}", 15)


# Her name over a video (user, 2026-12-05): the TV's sound under his voice kept her from hearing him -
# called, she first takes the TV down, whoever called (the ear's "name" event, services/stt/ear_stream.py),
# and keeps it down while he talks to her and she answers; the music service puts it back by itself if
# the brain stops asking (s=6).
_DUCK = {"until": 0.0, "on": False}


def tv_duck(secs=8.0):
    import threading
    import time
    from core.util import log
    _DUCK["until"] = max(_DUCK["until"], time.time() + secs)
    if _DUCK["on"]:
        return
    _DUCK["on"] = True

    def run():
        try:
            r = _get("/dlna/duck?on=1&s=6", 5)
            if not r.get("ducked"):
                log(f"tv duck: not done ({r.get('why')})")
                return
            log(f"tv duck: the TV's sound down (was {r.get('volume')})")
            import dialog
            while True:
                time.sleep(2)
                if dialog.VOICE.speaking():
                    _DUCK["until"] = max(_DUCK["until"], time.time() + 3)
                if time.time() > _DUCK["until"]:
                    break
                _get("/dlna/duck?on=1&s=6", 5)
            r = _get("/dlna/duck?on=0", 5)
            log(f"tv duck: over, the volume back to {r.get('volume')}")
        except (OSError, ValueError) as e:
            log(f"tv duck: {e}")
        finally:
            _DUCK["on"] = False
    threading.Thread(target=run, daemon=True, name="tv-duck").start()


def folder_after_film():
    """Whatever ends a film - «Ева, стоп», the phone's remote (it goes to the music service, past the
    brain: the folder did not open after its stop, 2026-12-04), the film's end, the TV's own remote -
    its folder then waits on her screen. Watched here, not on one path of the stop."""
    import threading
    import time

    def run():
        last = None
        while True:
            time.sleep(3)
            try:
                st = _get("/dlna/state", 3)
            except (OSError, ValueError):
                continue                   # the service restarting is no end of the film
            if st.get("count") and st.get("state") != "idle" and st.get("path"):
                last = st["path"]
            elif last:
                _folder_after(last)
                last = None
    threading.Thread(target=run, daemon=True, name="film-end").start()


def _folder_after(path):
    """After a stop the film's folder waits on her screen («стоп не возвращает в медиатеку», the user,
    2026-12-04). A TV that stays on its black player screen after Stop gets its own remote's Back from
    the music service, if a renderer profile knows how (services/music/renderers/), and Back lands here."""
    import os
    from core.util import log
    try:
        out = browse({"path": os.path.dirname(path), "kind": "video"}, None)
        if getattr(out, "show", None):
            screen.present(out.show)
    except Exception as e:
        log(f"library after the stop: {e}")


def ring_to_tv():
    """While a film plays the Station's volume ring turns the TV: the film's sound is the TV's own,
    and the ring moved only her speakers - the film could not be made quieter (2026-12-02). The
    Station's level is put back after the turn, so her voice stays as it was."""
    import threading
    import time
    from core import body, speech
    from core.util import log
    R = {"base": None, "acc": 0.0, "last": 0.0, "restoring": None, "prev": None}
    lock = threading.Lock()

    def on_volume(ev):
        pct = ev.get("pct")
        if pct is None:
            return
        with lock:
            prev, R["prev"] = R["prev"], pct
            if R["restoring"] is not None and abs(pct - R["restoring"]) < 0.01:
                R["restoring"] = None
                return
            if prev is None or not film():
                return
            if R["base"] is None:
                R["base"] = prev
            R["acc"] += (pct - prev) * RING_SCALE
            R["last"] = time.time()

    def flush():
        while True:
            time.sleep(0.3)
            with lock:
                step = int(R["acc"])
                R["acc"] -= step
                done = R["base"] is not None and time.time() - R["last"] > 1.5
                base = R["base"] if done else None
                if done:
                    R.update(base=None, acc=0.0, restoring=base)
            if step:
                try:
                    r = film_control("volume", f"{step:+d}")
                    log(f"ring -> the TV's volume {step:+d}: {r.get('volume', r.get('error'))}")
                except (OSError, ValueError) as e:
                    log(f"ring -> the TV: {e}")
            if base is not None:
                speech.volume_set(base, show=False)
    body.on("volume", on_volume)
    threading.Thread(target=flush, daemon=True, name="ring-tv").start()


# ---- the remote in Telegram (todo 2): the film is driven through the server, not the TV ----
def _hms(t):
    t = int(t or 0)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def remote(action=None, to=None):
    """A button pressed (or None: just the view) -> {"text", "keyboard", "note"}. The TV's own player
    pauses and seeks no live remuxed stream (501 / 710, 2026-12-03): every button is the server's -
    our pause, a seek by starting the stream again from there, the TV's volume by RenderingControl."""
    note = ""
    if action and action != "refresh":
        if action == "toggle":
            st = film() or {}
            action = "resume" if st.get("state") == "paused" else "pause"
        try:
            r = film_control(action, to)
            note = r.get("error") or ""
        except (OSError, ValueError) as e:
            note = f"не получилось: {e}"
    try:
        st = _get("/dlna/state?full=1", 15)
    except (OSError, ValueError) as e:
        return {"text": f"Сервер видео не отвечает: {e}", "keyboard": [[("🔄 Обновить", "refresh")]], "note": ""}
    _FILM["at"] = 0.0
    if not st.get("count"):
        return {"text": "🎬 Сейчас ничего не идёт.\nВключи фильм голосом («Ева, открой видеотеку») и нажми «Обновить».",
                "keyboard": [[("🔄 Обновить", "refresh")]], "note": note}
    icon = {"playing": "▶️", "paused": "⏸", "starting": "⏳"}.get(st.get("state"), "⏹")
    lines = [f"🎬 {st.get('title')}",
             f"{icon} {_hms(st.get('pos'))} / {_hms(st.get('dur'))}"
             + (f" · серия {st['index']} из {st['count']}" if st.get("count", 1) > 1 else "")]
    if st.get("volume") is not None:
        lines.append(f"🔊 громкость {st['volume']}")
    if st.get("audio"):
        lines.append(f"🎧 {st['audio']}" + (f" · дорожек {st['tracks']}" if st.get("tracks", 1) > 1 else ""))
    kb = [[("⏪ 5 мин", "seek:-300"), ("⏪ 30 с", "seek:-30"),
           ("▶️" if st.get("state") == "paused" else "⏸", "toggle"),
           ("30 с ⏩", "seek:+30"), ("5 мин ⏩", "seek:+300")],
          [("🔉 −5", "volume:-5"), ("🔉 −1", "volume:-1"), ("🔊 +1", "volume:+1"), ("🔊 +5", "volume:+5")]]
    row = [("⏹ Стоп", "stop")]
    if st.get("count", 1) > 1:
        row = [("⏮ Серия", "previous")] + row + [("Серия ⏭", "next")]
    kb.append(row)
    last = [("🔄 Обновить", "refresh")]
    if st.get("tracks", 1) > 1:
        last.insert(0, ("🎧 Другая дорожка", "audio"))
    kb.append(last)
    return {"text": "\n".join(lines), "keyboard": kb, "note": note}


def send_remote(person, title):
    """The remote's link in Telegram to whoever started the film (todo 2, the user's idea 2026-12-03:
    a plain page at home, no Mini App); a voice not recognised -> the Telegram ids in the profile
    (video.remote_to). In a thread: Telegram must not delay the film."""
    import threading
    from core import profile
    from core.util import log, secrets

    def go():
        try:
            import photolib
            ids = []
            if person is not None and person.person_id is not None:
                ids = [u["telegram_id"] for u in photolib.users()
                       if u.get("telegram_id") and u.get("person_id") == person.person_id]
            ids = ids or list(profile.tune("video.remote_to", []))
            url = profile.service("admin") + "/pult"
            for tid in ids:
                data = urllib.parse.urlencode({"chat_id": tid, "text": f"🎬 {title}\nПульт: {url}",
                                               "link_preview_options": json.dumps({"is_disabled": True})}).encode()
                api = f"https://api.telegram.org/bot{secrets()['TELEGRAM_BOT_TOKEN']}/sendMessage"
                with urllib.request.urlopen(api, data=data, timeout=15) as r:
                    log(f"remote link to {tid}: {json.loads(r.read()).get('ok')}")
            if not ids:
                log("remote link: nobody to send it to (voice not recognised, no video.remote_to)")
        except Exception as e:
            log(f"remote link: {e}")
    threading.Thread(target=go, daemon=True).start()

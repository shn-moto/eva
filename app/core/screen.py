"""The TV beyond the face: presentations from tools (docs/ARCHITECTURE.md,
"Presentations") and navigation over them.

A tool returns a presentation (data, not UI):
    {"kind": "photos", "title", "items": [{"id", "caption"}]}
    {"kind": "photo",  "id", "caption"}
    {"kind": "person", "name", "face", "lines": [...], "photos": [ids]}
    {"kind": "picture", "file_id", "caption"}   a picture she drew (skill artist)
    {"kind": "library", "lib": "video"|"music", "title", "dir", "parent",
     "items": [{"name", "path", "folder", "count", "src"}]}   the media library's tiles (skill library)
Any of them may carry "idle": s without a word before the face comes back, instead of IDLE_CLOSE.
"home": true - a page that takes the face's place (the board game's): «назад», «закрой», a photo or the weather
shown over it and closed, all come back to it, not to the face, until leave() or its own idle time
(2026-12-12: «отходи», not said to her, was taken for «назад» and threw the players out to the main screen).
The brain keeps what is on screen (so «дальше», «открой третью» work for any
presentation) and sends the page a ready-to-draw "view" event; the page only
draws it, with the face in a corner. Images come through ui_server (/img, /face).
"""
import json
import os
import threading
import time

from core.speech import ui
from core.util import log
from core import profile

PER_PAGE = profile.tune("screen.per_page", 11)                # 4 x 3 grid on the TV, the 12th place is the face in the corner
PER_PAGE_LIB = 12                                             # the library's tiles: no face over them (user, 2026-12-31)
IDLE_CLOSE = profile.tune("screen.idle_close", 180)             # s without a word about the screen: back to the face

_lock = threading.Lock()
state = {"p": None, "page": 0, "open": None, "touched": 0.0, "home": None, "home_at": 0.0}
# what is on the TV survives a restart of the brain: the TV keeps showing it, and
# «распечатай это» after a restart printed an old photo instead (2026-11-25)
STATE_FILE = os.environ.get("EVA_SCREEN_STATE", "/var/lib/eva/screen.json")


def _save():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        log(f"screen: state not saved: {e}")


def _restore():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return
    if s.get("home") and time.time() - s.get("home_at", 0) >= s["home"].get("idle", IDLE_CLOSE):
        s["home"] = None
    if not (s.get("p") and time.time() - s.get("touched", 0) < s["p"].get("idle", IDLE_CLOSE)):
        s.update(p=s.get("home"), page=0, open=None)
    if s["p"]:
        state.update(s)
        log(f"screen: restored {s['p'].get('kind')} after a restart")


_restore()


def _away():
    """What was on top is gone: the home page if there is one, else the face. Under _lock."""
    state.update(p=state["home"], open=None, page=0)


def leave():
    """The home page is over (the game was left): the face again, if nothing else is shown over it."""
    with _lock:
        home, state["home"] = state["home"], None
        if home and (state["p"] or {}).get("home"):
            state.update(p=None, open=None, page=0)
            log("screen: home page left")
            _send()
        elif home:
            _save()


def _per():
    return PER_PAGE_LIB if (state["p"] or {}).get("kind") == "library" else PER_PAGE


def present(p, page=0):
    """A tool's presentation goes on the TV (voice channel)."""
    if not p or p.get("kind") not in ("photos", "photo", "person", "html", "picture", "library"):
        return
    with _lock:
        state.update(p=p, page=page, open=None, touched=time.time())
        if p.get("home"):
            state.update(home=p, home_at=time.time())
    log(f"screen: {p['kind']} {p.get('title') or p.get('name') or p.get('id')}")
    _send()


def _items():
    p = state["p"]
    if not p:
        return []
    if p["kind"] in ("photos", "library"):
        return p["items"]
    if p["kind"] in ("html", "picture"):
        return []
    if p["kind"] == "person":
        return [{"id": i, "caption": ""} for i in p.get("photos", [])]
    return [{"id": p["id"], "caption": p.get("caption", "")}]


def _back():
    """Nothing shown on top: the slideshow if it runs, the music player if
    music plays, else the face."""
    import music
    import slideshow
    if slideshow.reshow():
        return
    ev = music.PLAYER.view_event()
    ui(ev or {"type": "view", "kind": "close"})


def back():
    """For the slideshow when it stops: the page under it (the game's), the player or the face."""
    if state["p"] is not None:
        _send()
    else:
        _back()


def music_closed():
    """The music stopped: the face comes back (unless pictures or the
    slideshow are shown - the slideshow just loses its track line)."""
    import slideshow
    if state["p"] is None and not slideshow.reshow():
        ui({"type": "view", "kind": "close"})


def _send():
    _save()
    p, items = state["p"], _items()
    if p is None:
        _back()
        return
    if state["open"] is not None and items:
        i = state["open"]
        it = items[i]
        ui({"type": "view", "kind": "photo", "id": it["id"], "caption": it.get("caption", ""),
            "index": i + 1, "count": len(items)})
        return
    if p["kind"] == "photo":
        ui({"type": "view", "kind": "photo", "id": p["id"], "caption": p.get("caption", ""), "index": 1, "count": 1})
        return
    if p["kind"] == "picture":
        ui({"type": "view", "kind": "photo", "file": p["file_id"], "caption": p.get("caption", ""), "index": 1, "count": 1})
        return
    if p["kind"] == "html":
        # a page she wrote (a chart, a table): in the view with her face in the
        # corner, or the whole screen
        ui({"type": "view", "kind": "html", "title": p.get("title", ""), "html": p["html"], "full": bool(p.get("full"))})
        return
    pages = max(1, (len(items) + _per() - 1) // _per())
    page = min(state["page"], pages - 1)
    first = page * _per()
    grid = [dict(it, n=first + k + 1) for k, it in enumerate(items[first:first + _per()])]
    if p["kind"] == "library":
        ui({"type": "view", "kind": "library", "title": p.get("title", ""), "lib": p.get("lib"),
            "items": [{"n": it["n"], "caption": it["name"], "src": it["src"], "folder": it["folder"],
                       "count": it.get("count")} for it in grid],
            "page": page + 1, "pages": pages, "total": len(items)})
        return
    if p["kind"] == "person":
        ui({"type": "view", "kind": "person", "name": p["name"], "face": p.get("face"),
            "lines": p.get("lines", []), "items": grid, "page": page + 1, "pages": pages})
    else:
        ui({"type": "view", "kind": "photos", "title": p.get("title", ""), "items": grid,
            "page": page + 1, "pages": pages, "total": len(items)})


def redraw():
    """At the brain's start: the restored view again, or the face."""
    with _lock:
        if state["p"] is None:
            ui({"type": "view", "kind": "close"})
        else:
            _send()


def item(n=None):
    """The image id of photo n on the screen, or of the one open now. -> id | None"""
    items = _items()
    if n is None:
        if state["open"] is not None and items:
            return items[state["open"]]["id"]
        p = state["p"]
        return p["id"] if p and p["kind"] == "photo" else None
    return items[n - 1]["id"] if 1 <= n <= len(items) else None


def shown():
    """What is on the TV now, for printing it: {"photo": id} | {"file": file_id,
    "title"} | {"html", "title"} | {"photos": [ids], "title"} | None (the face, the player)."""
    p = state["p"]
    if p is None:
        import slideshow
        c = slideshow.state.get("current") if slideshow.state.get("on") else slideshow.held_photo()
        if not c and slideshow.state.get("last") and time.time() - slideshow.state["last"][1] < 60:
            c = slideshow.state["last"][0]   # it stops as soon as she is called
        return {"photo": c["id"], "title": c.get("title", "")} if c else None
    if state["open"] is not None or p["kind"] == "photo":
        return {"photo": item(), "title": p.get("caption") or p.get("title", "")}
    if p["kind"] == "picture":
        return {"file": p["file_id"], "title": p.get("caption", "")}
    if p["kind"] == "html":
        return {"html": p["html"], "title": p.get("title", "")}
    pages = max(1, (len(_items()) + _per() - 1) // _per())
    first = min(state["page"], pages - 1) * _per()
    return {"photos": [it["id"] for it in _items()[first:first + _per()]],
            "title": p.get("title") or p.get("name", "")}


def describe():
    """What is on the screen now, in words, for the model."""
    p = state["p"]
    if p is None:
        import music
        import slideshow
        shown = slideshow.describe()
        if music.PLAYER.active():
            # the slideshow runs over music too: both, the photo first
            return (shown + " " if shown else "На экране плеер. ") + music.PLAYER.describe()
        return shown or "На экране только твоё лицо."
    items = _items()
    if state["open"] is not None:
        return f"Открыто фото {state['open'] + 1} из {len(items)} (photo_id {items[state['open']]['id']})."
    if p["kind"] == "photo":
        return f"На экране одно фото (photo_id {p['id']})."
    if p["kind"] == "picture":
        return f"На экране твой рисунок «{p.get('caption', '')}» (file_id {p['file_id']})."
    if p["kind"] == "html":
        return f"На экране твоя страница «{p.get('title', '')}»{' на весь экран' if p.get('full') else ' (в окне)'}."
    pages = max(1, (len(items) + _per() - 1) // _per())
    if p["kind"] == "library":
        first = state["page"] * _per()
        shown = "; ".join(f"{first + k + 1}. {it['name']}" + (" (папка)" if it["folder"] else "")
                          for k, it in enumerate(items[first:first + _per()]))
        return (f"На экране медиатека ({'видео' if p.get('lib') == 'video' else 'музыка'}): {p.get('title', '')}, "
                f"страница {state['page'] + 1} из {pages}, всего {len(items)}: {shown}.")
    return (f"На экране {'карточка ' + p['name'] if p['kind'] == 'person' else 'фото: ' + p.get('title', '')}, "
            f"страница {state['page'] + 1} из {pages}, всего фото {len(items)} (пронумерованы).")


def act(action, n=None):
    """Navigation: next | prev | open N | close | back. -> text for the model."""
    with _lock:
        if state["p"] is None and action != "close":
            _back()                   # the player again, if music plays (else the face)
            return describe()
        if (state["p"] or {}).get("home"):
            return describe()         # nothing over the home page to close or to go back from
        state["touched"] = time.time()
        items = _items()
        pages = max(1, (len(items) + _per() - 1) // _per())
        if action == "close":
            _away()
        elif action == "back":
            if state["open"] is not None:
                state["open"] = None
            else:
                _away()
        elif action == "open" and state["p"]["kind"] == "library":
            return "Это медиатека: папку открывает library_browse(n), файл включает library_play(n)."
        elif action == "open":
            if not n or not 1 <= n <= len(items):
                return f"Нет фото с номером {n}: их {len(items)}."
            state["open"] = n - 1
            state["page"] = (n - 1) // _per()
        elif action in ("next", "prev"):
            step = 1 if action == "next" else -1
            if state["open"] is not None:
                state["open"] = (state["open"] + step) % len(items)
            else:
                state["page"] = max(0, min(pages - 1, state["page"] + step))
        else:
            return f"Не знаю действия {action}."
        _send()
        return describe()


def watch():
    """Back to the face after a while without a word about the screen."""
    while True:
        time.sleep(5)
        with _lock:
            p = state["p"]
            if p is not None and time.time() - (state["home_at"] if p.get("home") else state["touched"]) > p.get("idle", IDLE_CLOSE):
                if p.get("home"):
                    state["home"] = None
                _away()
                log("screen: closed (idle)")
                _send()

"""The TV's YouTube app driven the way a phone casts to it: the YouTube Lounge API (pyytlounge) - todo 3,
2026-12-05. Started by DIAL (video.youtube), the app was then only the TV's own remote's: no pause by voice,
nothing on the phone's remote page, no title. Through the lounge Eva is one more "remote" of the app: play a
video id, pause, play, next, previous, seek, and the app tells what plays and where (events).

The screen is paired once: the app's settings «Link with TV code» -> the code exchanged for its screen id
(youtube.com/api/lounge/pairing/get_screen), kept in /settings/youtube-screen.json {"screen_id", "name"}.
The lounge token is refreshed from the screen id (pyytlounge refresh_auth), kept in /settings/youtube-lounge.json.
No screen file - this module stays idle and video.py drives the app by DIAL alone.

The session is held only while the app runs (DIAL state, asked every few seconds): the TV's app is offline
otherwise and a lounge connect would only fail."""
import asyncio
import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request

SCREEN = os.environ.get("YT_SCREEN", "/settings/youtube-screen.json")
AUTH = os.environ.get("YT_LOUNGE_AUTH", "/settings/youtube-lounge.json")
NAME = "Ева"                       # shown by the app as the connected remote
CMD_TIMEOUT = 10
KIDS_RETRY = 120                   # s: the app in its Kids mode is asked again this often

ST = {"connected": False, "state": None, "video": None, "title": None, "pos": 0.0, "dur": 0.0, "at": 0.0,
      "volume": None, "running": False, "kids": False}
_rt = {"loop": None, "api": None, "titles": {}}


def err(msg):
    print(time.strftime("%H:%M:%S"), "lounge:", msg, flush=True)


def available():
    return os.path.exists(SCREEN)


def pos():
    """Where the video is now: the last reported place, moved on while it plays."""
    p = ST["pos"] or 0.0
    if ST["state"] == "playing" and ST["at"]:
        p += time.time() - ST["at"]
    return min(p, ST["dur"]) if ST["dur"] else p


def active():
    """A video of the app is the TV's now (playing, paused, starting) and we can drive it."""
    return ST["connected"] and ST["running"] and ST["state"] in ("playing", "paused", "starting", "buffering", "cued")


def _title(v):
    """A video's title by oEmbed (no key, no quota); cached."""
    if v in _rt["titles"]:
        return _rt["titles"][v]
    t = None
    try:
        u = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(f"https://www.youtube.com/watch?v={v}")
        with urllib.request.urlopen(u, timeout=6) as r:
            t = json.loads(r.read()).get("title")
    except (OSError, ValueError) as e:
        err(f"title of {v}: {e}")
    _rt["titles"][v] = t
    return t


def _state_name(s):
    return {"Playing": "playing", "Paused": "paused", "Starting": "starting", "Buffering": "buffering",
            "Cued": "cued", "Stopped": "stopped", "Advertisement": "playing", "AdSkipped": "playing"}.get(s.name, s.name.lower())


def start(app_running):
    """The lounge thread. app_running() -> True while the TV's YouTube app runs (DIAL, blocking call); it is
    asked every few seconds. -> False when there is no lounge (the caller then watches the app itself)."""
    if not available():
        err(f"no {SCREEN}: the app is driven by DIAL only")
        return False
    try:
        from pyytlounge import EventListener, YtLoungeApi
        from pyytlounge.exceptions import NotSupportedException
    except ImportError as e:
        err(f"pyytlounge missing: {e}")
        return False

    # its own tracebacks off, we log the error ourselves; it makes a Logger outside the logging tree,
    # so one is handed over (getLogger("pyytlounge").setLevel did nothing, 2026-12-12)
    quiet = logging.getLogger("pyytlounge")
    quiet.setLevel(logging.CRITICAL)

    class Listener(EventListener):
        async def playback_state_changed(self, e):
            ST.update(state=_state_name(e.state), pos=e.current_time, dur=e.duration or ST["dur"], at=time.time())

        async def now_playing_changed(self, e):
            if e.video_id and e.video_id != ST["video"]:
                ST["title"] = await asyncio.get_running_loop().run_in_executor(None, _title, e.video_id)
            ST.update(video=e.video_id, state=_state_name(e.state), pos=e.current_time or 0.0,
                      dur=e.duration or (ST["dur"] if e.video_id == ST["video"] else 0.0), at=time.time())

        async def volume_changed(self, e):
            ST["volume"] = e.volume

        async def disconnected(self, e):
            ST["connected"] = False

    def save(api):
        tmp = AUTH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(api.store_auth_state(), f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, AUTH)

    async def main():
        loop = asyncio.get_running_loop()
        async with YtLoungeApi(NAME, Listener(), quiet) as api:
            _rt["api"] = api
            screen = json.load(open(SCREEN, encoding="utf-8"))
            try:
                api.load_auth_state(json.load(open(AUTH, encoding="utf-8")))
            except (OSError, ValueError):
                pass
            while True:
                try:
                    ST["running"] = await loop.run_in_executor(None, app_running)
                    if not ST["running"]:
                        ST.update(connected=False, state=None, kids=False)
                        await asyncio.sleep(4)
                        continue
                    if not api.linked():
                        await api.pair_with_screen_id(screen["screen_id"], screen.get("name"))
                        save(api)
                    if not api.connected():
                        if not await api.connect():
                            await api.refresh_auth()
                            save(api)
                            await asyncio.sleep(3)
                            continue
                        ST.update(connected=True, kids=False)
                        err("connected to the TV's YouTube app")
                        await api.get_now_playing()
                    await api.subscribe()               # until the session ends (the app closed, a timeout)
                except asyncio.CancelledError:
                    raise
                except NotSupportedException:
                    # the app switched to its Kids mode (TVHTML5_FOR_KIDS): it takes no lounge remote. The old
                    # session was asked again every 10 s with a traceback each (2026-12-12 10:02), and would not
                    # have seen the normal mode come back: dropped, a fresh one tried now and then
                    if not ST["kids"]:
                        err("the app is in its Kids mode: no remote there, waiting for the normal one")
                    ST.update(connected=False, state=None, video=None, title=None, kids=True)
                    try:
                        await api.disconnect()
                    except Exception:
                        pass
                    if api.connected():
                        api._connection_lost()
                    for _ in range(KIDS_RETRY // 5):
                        await asyncio.sleep(5)
                        if not await loop.run_in_executor(None, app_running):
                            break
                except Exception as e:
                    err(f"{e!r}")
                    ST["connected"] = False
                    await asyncio.sleep(10)
                if not api.connected():
                    ST["connected"] = False

    def run():
        loop = asyncio.new_event_loop()
        _rt["loop"] = loop
        asyncio.set_event_loop(loop)
        loop.run_until_complete(main())
    threading.Thread(target=run, daemon=True, name="yt-lounge").start()
    return True


def cmd(name, *args):
    """A command to the app (pause, play, next, previous, seek_to, play_video, set_volume). -> True if taken."""
    api, loop = _rt["api"], _rt["loop"]
    if ST["kids"]:
        raise ValueError("на телевизоре детский YouTube - он слушается только пульта")
    if not (api and loop and ST["connected"]):
        raise ValueError("YouTube на телевизоре сейчас не подключён")
    ok = asyncio.run_coroutine_threadsafe(getattr(api, name)(*args), loop).result(CMD_TIMEOUT)
    err(f"{name}{args}: {'ok' if ok else 'refused'}")
    if name == "seek_to" and ok:
        ST.update(pos=float(args[0]), at=time.time())
    return ok

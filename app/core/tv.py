"""Is the TV on - asked of the music service (services/music /dlna/power: the chosen TV answers on the
network). The slideshow runs only for a TV that is on: it fetched photos and the router's themes all
day for a sleeping one (2026-12-09). HDMI says "connected" while the TV sleeps and its CEC is silent,
so the Station cannot tell; the Station's UI keeps following HDMI (a picture at once when it comes on).
"""
import threading
import time

from core import profile
from core.util import log

EVERY = profile.tune("tv.poll_s", 15.0)
STATE = {"on": None}            # True / False / None = not known (no TV chosen, the service away)


def on():
    return STATE["on"]


def _poll():
    import music
    while True:
        try:
            now = music._get("/dlna/power", timeout=15).get("on")
        except Exception:
            now = None                    # the service away: not known, the slideshow runs as before
        if now is not None and now != STATE["on"]:
            log(f"tv: {'on' if now else 'off'}")
        STATE["on"] = now
        time.sleep(EVERY)


def start():
    threading.Thread(target=_poll, daemon=True, name="tv").start()

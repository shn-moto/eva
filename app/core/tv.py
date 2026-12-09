"""Is the TV on - asked of the music service (services/music /dlna/power: the chosen TV answers on the
network). The slideshow runs only for a TV that is on: it fetched photos and the router's themes all
day for a sleeping one (2026-12-09). HDMI says "connected" while the TV sleeps and its CEC is silent,
so the Station cannot tell; the Station's UI keeps following HDMI (a picture at once when it comes on).
"""
import threading
import time

from core import profile
from core.util import log

EVERY = profile.tune("tv.poll_s", 15.0)            # while it is on
EVERY_OFF = profile.tune("tv.poll_off_s", 5.0)     # while it is off: the TV page wakes this soon after
RESEND = 60.0                                       # s: the page is told again (it may have restarted)
STATE = {"on": None, "on_at": 0.0}   # on: True / False / None = not known (no TV chosen, the service away);
                                     # on_at: when it came on - the slideshow waits its pause from then


def on():
    return STATE["on"]


def _poll():
    import music
    from core.speech import ui
    told = 0.0
    while True:
        try:
            now = music._get("/dlna/power", timeout=15).get("on")
        except Exception:
            now = None                    # the service away: not known, the slideshow runs as before
        changed = now is not None and now != STATE["on"]
        if changed:
            log(f"tv: {'on' if now else 'off'}")
        if changed and now:
            STATE["on_at"] = time.time()
        STATE["on"] = now
        # the TV page draws a frame a second while the TV is off (ui/spike/ascii.html tvPower); told
        # again each minute: a page or its server restarted meanwhile does not know
        if now is not None and (changed or time.time() - told >= RESEND):
            ui({"type": "tv", "on": now})
            told = time.time()
        time.sleep(EVERY if now else EVERY_OFF)


def start():
    threading.Thread(target=_poll, daemon=True, name="tv").start()

"""An SOS said aloud at home, at night too (user, 2026-12-24): core/sos.py in the Telegram process asks for it by
POST 127.0.0.1:8081/sos. On all the speakers; the Station's volume goes up for it and comes back after - kept in a file
meanwhile, so a restart in the middle does not leave her shouting. The main sentence is synthesised ahead: it sounds
without the internet too."""
import os
import threading
import time

from core import profile, speech
from core.util import log

VOLUME = profile.tune("sos.volume", 80)        # %, the usual evening is about 35
KEPT = os.environ.get("EVA_SOS_KEPT", "/var/lib/eva/sos-volume")
MAX_S = 90
LOCK = threading.Lock()


def cry(who):
    return f"Внимание! Сигнал SOS! {who} просит о помощи!"


def restore():
    """The volume from before the alarm, unless somebody has turned it since."""
    try:
        with open(KEPT, encoding="utf-8") as f:
            was = float(f.read())
        os.remove(KEPT)
    except (OSError, ValueError):
        return
    if abs(speech.volume_get() - VOLUME) < 1:
        speech.volume_set(was)
        log(f"alarm: volume back to {was:g}")


def prepare():
    """At the brain's start: an interrupted alarm's volume, the main sentences into the TTS cache."""
    import say
    restore()
    for who in profile.MESH.get("sos", {}):
        try:
            say.tts(cry(who))
        except Exception as e:
            log(f"alarm: not prepared: {e}")


def _speak(lines, loud, voice):
    with LOCK:
        if loud:
            was = speech.volume_get()
            if was < VOLUME:
                try:
                    with open(KEPT, "w", encoding="utf-8") as f:
                        f.write(str(was))
                    speech.volume_set(VOLUME)
                    time.sleep(.5)
                except OSError as e:
                    log(f"alarm: volume: {e}")
        try:
            voice.stop()                       # whatever she was saying waits for no SOS
            for s in lines:
                voice.say(s, to="все")
            end = time.time() + MAX_S
            time.sleep(3)
            while voice.speaking() and time.time() < end:
                time.sleep(.5)
            time.sleep(1)
        finally:
            if loud:
                restore()


def announce(req, voice):
    """{"kind": "sos" | "drill" | "over", "who", "place", "node"} - queued, does not wait for the end."""
    who, place, kind = req["who"], req.get("place") or "", req["kind"]
    where = f"Место: {place}." if place else "Где, пока не знаю."
    if kind == "sos":
        lines = [cry(who), where + " Посмотрите сообщение в Телеграме и нажмите кнопку «Вижу»."] * 2
        try:                                   # the map on the TV, if it is on
            from core import meshmap
            meshmap.show(req["node"], who)
        except Exception as e:
            log(f"alarm: map: {e!r}")
    elif kind == "drill":
        lines = [f"Учебная тревога, всё в порядке. Так прозвучит сигнал SOS, если {who} попросит о помощи. " + where]
    else:
        lines = [f"Отбой тревоги. {who} сообщает: всё в порядке."]
    log(f"alarm: {kind} aloud")
    threading.Thread(target=_speak, args=(lines, kind == "sos", voice), daemon=True, name="alarm").start()

"""Computers of the home woken over the network (Wake-on-LAN), from the brain on the hub: it runs
on the host's network, so its broadcast reaches the home LAN. The private profile lists them:

    "devices": {"комп": {"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.1.10",
                         "names": ["компьютер", "пк"],     what else it is called (the key counts too)
                         "ports": [445, 3389, 22]}}         TCP ports that answer when it is up (optional)

The computer itself must allow it: wake on magic packet in the network card's driver and in the
BIOS (often "Power on by PCI-E", ErP off), fast startup off on Windows. A wired card only: Wi-Fi
cards rarely wake.

The voice (router intent device_wake), Telegram (commands.json action "wake") and Claude
(tool wake_device) all come here: one answer at once, the waking itself watched in the background."""
import re
import socket
import threading
import time

from core import profile
from core.util import log

PORTS = (445, 3389, 22)          # SMB (Windows), RDP, ssh: one of them answers on an awake computer
WAIT = 150                       # s the waking is watched: a cold start with BIOS and login takes a minute or two


def find(said=""):
    """A device as said («комп», «компьютер», «включи пк») -> (its name, its entry) or (None, None).
    Nothing said and one device - that one."""
    devs = profile.DEVICES
    s = re.sub(r"[^\w ]", " ", (said or "").lower()).split()
    if not s:
        return next(iter(devs.items())) if len(devs) == 1 else (None, None)
    for k, d in devs.items():
        for n in [k] + list(d.get("names") or []):
            n = n.lower()
            # a word of what was said starting like the name: «компьютер» / «компа» / «комп»
            if any(w[:4] == n[:4] and (len(w) >= 4 or w == n) for w in s):
                return k, d
    return None, None


def is_up(d, timeout=0.5):
    """Does any of its ports answer. All ports at once: one after another with a second each, a
    sleeping computer kept her silent 3 s before «Включаю компьютер» (2026-12-05); on the home
    network an awake one answers in milliseconds."""
    if not d.get("ip"):
        return False
    import concurrent.futures

    def probe(port):
        try:
            with socket.create_connection((d["ip"], int(port)), timeout=timeout):
                return True
        except OSError:
            return False
    ports = d.get("ports") or PORTS
    ex = concurrent.futures.ThreadPoolExecutor(len(ports))
    try:
        return any(f.result() for f in concurrent.futures.as_completed([ex.submit(probe, p) for p in ports]))
    finally:
        ex.shutdown(wait=False)             # the first answer is enough; the rest time out on their own


def _magic(d):
    mac = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", d["mac"]))
    if len(mac) != 6:
        raise ValueError(f"bad mac {d['mac']!r}")
    pkt = b"\xff" * 6 + mac * 16
    # the subnet's broadcast and the general one, on both usual ports: some cards (and some
    # switches) take only one of them
    dests = {"255.255.255.255"} | ({d["ip"].rsplit(".", 1)[0] + ".255"} if d.get("ip") else set())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            for a in dests:
                for port in (9, 7):
                    s.sendto(pkt, (a, port))


def wake(said="", tell=None):
    """-> (ok, a line for the person). `tell(text)` gets the outcome when the waking is watched to its end."""
    if not profile.DEVICES:
        return False, "Мне не настроено ни одного компьютера для включения."
    name, d = find(said)
    if not d:
        return False, f"Не знаю, какой это компьютер: «{said}». Знаю: {', '.join(profile.DEVICES)}."
    if not d.get("mac"):
        return False, f"У «{name}» не записан MAC-адрес."
    if is_up(d):
        return True, f"«{name}» уже включён."
    try:
        _magic(d)
    except (OSError, ValueError) as e:
        log(f"devices: wake {name}: {e}")
        return False, f"Не получилось отправить сигнал на «{name}»: {e}"
    log(f"devices: wake {name}: magic packet sent")
    threading.Thread(target=_watch, args=(name, d, tell), daemon=True).start()
    return True, f"Отправила сигнал включения на «{name}», обычно он просыпается за минуту."


def _watch(name, d, tell):
    t0 = time.time()
    while time.time() - t0 < WAIT:
        time.sleep(3)
        if is_up(d):
            log(f"devices: wake {name}: up after {time.time() - t0:.0f} s")
            if tell:
                tell(f"«{name}» включился.")
            return
    log(f"devices: wake {name}: no answer in {WAIT} s (wake-on-LAN off in the BIOS? not on the cable?)")
    if tell:
        tell(f"«{name}» не ответил за {WAIT // 60} мин после сигнала включения.")

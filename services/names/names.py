"""Names for the home's devices: <name>.lan -> the address its MAC has right now. No reserved addresses needed.

The router gives addresses as it likes and holds only 16 reservations (2026-12-19); after its restart cameras and plugs
were lost by programs that had the address written down. Here a device is known by its MAC: asked by ARP every EVERY s,
looked for in the whole network when it is not where it was. dnsmasq answers the names, everything else it passes to
the router. An absent device keeps its last address, unless somebody else has taken it: then the name has none.

    DATA/names.json   {"<mac>": "<name>", ...}   (not in git), read again when changed
    DATA/state.json   {"<mac>": {"ip", "seen"}}
"""
import ipaddress
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import time

DATA = os.environ.get("NAMES_DATA", "/data")
LISTEN = os.environ.get("LISTEN", "127.0.0.1,172.17.0.1")      # the hub itself and its containers, not the home
ROUTER = os.environ.get("ROUTER", "192.168.1.1")
ZONE = os.environ.get("ZONE", "lan")
EVERY = float(os.environ.get("EVERY", "30"))
SWEEP_NEW, SWEEP_OLD = float(os.environ.get("SWEEP", "60")), 600.0  # s between searches: just lost / lost for an hour
HOSTS = "/tmp/hosts"


def load(name, empty):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        if not isinstance(e, FileNotFoundError):
            print("cannot read", name, type(e).__name__, flush=True)
        return empty


def save(path, text):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def read_names():
    """{mac: name}; a bad line is skipped aloud, the others work."""
    out = {}
    for mac, name in (load("names.json", None) or {}).items():
        mac = mac.lower().replace("-", ":")
        if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac) and re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,60}[a-z0-9])?", name) and name not in out.values():
            out[mac] = name
        else:
            print("bad or repeated entry in names.json:", name, flush=True)
    return out


def card():
    """-> (interface, mac, ip) that looks at the router."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((ROUTER, 9))
        me = s.getsockname()[0]
    for line in subprocess.run(["ip", "-o", "-4", "addr"], capture_output=True, text=True).stdout.splitlines():
        p = line.split()
        if p[3].split("/")[0] == me:
            with open(f"/sys/class/net/{p[1].split('@')[0]}/address") as f:
                return p[1].split("@")[0], bytes.fromhex(f.read().strip().replace(":", "")), me
    raise OSError("no card with " + me)


def arp(ips, wait):
    """-> {ip: mac} of those who answered; asks three times, spread: sleeping Wi-Fi devices miss some."""
    name, mac, me = card()
    ips, got, start, asked = set(ips) - {me}, {}, time.time(), 0
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806)) as s:
        s.bind((name, 0))
        s.settimeout(.1)
        while time.time() - start < wait and len(got) < len(ips):
            if asked < 3 and time.time() - start >= asked * wait / 4:
                asked += 1
                for ip in ips - set(got):
                    s.send(b"\xff" * 6 + mac + struct.pack(">HHHBBH", 0x0806, 1, 0x0800, 6, 4, 1) + mac +
                           socket.inet_aton(me) + bytes(6) + socket.inet_aton(ip))
            try:
                d = s.recv(128)
            except OSError:
                continue
            if len(d) >= 42 and d[20:22] == b"\0\2":
                ip = socket.inet_ntoa(d[28:32])
                if ip in ips:
                    got[ip] = d[22:28].hex(":")
    return got


def place(names, state, got, now):
    """What ARP said -> the state. A device found at its old address stays there even if it answers at another too."""
    at = {}
    for ip, mac in got.items():
        at.setdefault(mac, []).append(ip)
    for mac, name in names.items():
        old = state.get(mac, {}).get("ip")
        if mac in at:
            ip = old if old in at[mac] else sorted(at[mac])[0]
            if ip != old:
                print(f"{name}: {old} -> {ip}", flush=True)
            state[mac] = {"ip": ip, "seen": now}
        elif old and got.get(old, mac) != mac:
            print(f"{name}: {old} is another device's now", flush=True)
            state[mac]["ip"] = None


def main():
    net = [str(x) for x in ipaddress.ip_network(ROUTER + "/24", strict=False).hosts()]
    state, names, hosts, swept, stamp = load("state.json", {}), {}, None, 0.0, None
    save(HOSTS, "")
    dns = subprocess.Popen(["dnsmasq", "--keep-in-foreground", "--log-facility=-", "--user=root", "--group=root", "--pid-file=", "--conf-file=/dev/null",
                            "--bind-interfaces", "--listen-address=" + LISTEN, "--no-hosts", "--addn-hosts=" + HOSTS,
                            "--no-resolv", "--server=" + ROUTER, f"--local=/{ZONE}/", "--local-ttl=15", "--cache-size=0"])
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    try:
        while True:
            now = time.time()
            try:
                new = os.stat(os.path.join(DATA, "names.json")).st_mtime
            except OSError:
                new = None
            if new != stamp:
                stamp, names, swept = new, read_names() or names, 0.0
                print(len(names), "names", flush=True)
            try:
                known = {state[m]["ip"] for m in names if state.get(m, {}).get("ip")}
                got = arp(known, 2.0) if known else {}
                here = set(got.values())
                lost = [m for m in names if m not in here]
                fresh = any(now - state.get(m, {}).get("seen", 0) < 3600 for m in lost)
                if lost and now - swept >= (SWEEP_NEW if fresh else SWEEP_OLD):
                    swept = now
                    got.update(arp(net, 4.0))
                place(names, state, got, round(now))
            except OSError as e:                               # the network is away: the names stay as they were
                print("cannot ask the network:", type(e).__name__, e, flush=True)
            text = "".join(f"{state[m]['ip']} {n}.{ZONE}\n" for m, n in names.items() if state.get(m, {}).get("ip"))
            save(os.path.join(DATA, "state.json"), json.dumps(state, indent=1))
            if dns.poll() is not None:
                sys.exit("dnsmasq ended")
            if text != hosts:
                save(HOSTS, text)
                dns.send_signal(signal.SIGHUP)
                print("answering", text.count("\n"), "of", len(names), "names", flush=True)
                hosts = text
            time.sleep(EVERY)
    finally:
        dns.terminate()


if __name__ == "__main__":
    main()

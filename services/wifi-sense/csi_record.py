"""Record the net's CSI (esp32/src/main.cpp, any node on USB) for some seconds under a label; compare the labels.

    python csi_record.py rec <port> <label> <seconds> [dir]     one recording -> <dir>/<label>-<time>.npz
    python csi_record.py cmp [dir]                              each link: how much its shape bends per label
    python csi_record.py live <port>                            the links as they are: rate, level

Needs pyserial and numpy. The recordings are of the home's people: the default dir is the private profile's.
Only the net's own nodes and the home's routers are in them."""
import collections
import glob
import os
import sys
import time

import numpy as np

DIR = os.path.join(os.path.dirname(__file__), "..", "..", "eva", "wifi-sense", "net")
NC = 51


def open_port(port):
    """A CP2102 board (a Heltec) is restarted by the lines an ordinary open raises - each measurement blanked its
    screen and lost the net's averages (2026-11-28): they are set low before the open. A CH9102 drops off USB
    when they are touched: left alone there."""
    import serial
    from serial.tools import list_ports
    s = serial.Serial()
    s.port, s.baudrate, s.timeout = port, 921600, .2
    if next((p.vid for p in list_ports.comports() if p.device == port), None) != 0x1A86:
        s.dtr = s.rts = False
    s.open()
    return s


TROUBLE = []                                     # [(s, what)]: the port dropped, the board on USB restarted


def lines(port, seconds):
    """(time here, link "tx>rx", rssi, amplitudes) as they come; a port that drops is opened again."""
    import serial
    s, t0, buf, up = None, time.time(), b"", 0
    while time.time() - t0 < seconds:
        try:
            if s is None:
                s = open_port(port)
                buf = b""
                s.reset_input_buffer()
            buf += s.read(8192)
        except (serial.SerialException, OSError):
            if s:
                s.close()
                TROUBLE.append((round(time.time() - t0), "the port dropped"))
            s = None
            time.sleep(1)
            continue
        *ls, buf = buf.split(b"\n")
        for l in ls:
            f = l.decode("ascii", "replace").strip().split(",")
            if f[0] != "L" or len(f) != 6 or len(f[5]) != 2 * NC:
                continue                         # a line cut by the serial buffer
            try:
                ms, rx, tx, rssi = int(f[1]), int(f[2]), int(f[3]), int(f[4])
                a = np.frombuffer(bytes.fromhex(f[5]), np.uint8)
            except ValueError:
                continue
            if ms < up - 1000:
                TROUBLE.append((round(time.time() - t0), "the board restarted"))
            up = ms
            if 1 <= rx <= 5 and 1 <= tx <= 9 and -110 < rssi < 0:
                yield time.time() - t0, f"{tx}>{rx}", rssi, a


def record(port, label, seconds, out):
    got = collections.defaultdict(lambda: ([], [], []))
    for t, k, r, a in lines(port, seconds):
        for lst, v in zip(got[k], (t, r, a)):
            lst.append(v)
    if not got:
        sys.exit("no measurements: is the port a node, are the others on?")
    os.makedirs(out, exist_ok=True)
    p = os.path.join(out, f"{label}-{time.strftime('%H%M%S')}.npz")
    d = {}
    for k, (t, r, a) in got.items():
        d.update({f"{k}/t": np.array(t), f"{k}/rssi": np.array(r), f"{k}/amp": np.array(a)})
    np.savez_compressed(p, **d)
    if TROUBLE:
        print("TROUBLE:", TROUBLE)
    gaps = [k for k in range(int(seconds)) if not any(((np.array(v[0]) >= k) & (np.array(v[0]) < k + 1)).any() for v in got.values())]
    if gaps:
        print(f"no data in {len(gaps)} of {int(seconds)} s: {gaps}")
    print(f"{p}: " + ", ".join(f"{k} {len(got[k][0]) / seconds:.0f}/s {np.median(got[k][1]):.0f}" for k in sorted(got)))


def bend(t, amp):
    """The shape's bend (a fast average against a slow one, the level removed): the peak of each second."""
    a = amp.astype(np.float32)
    a = a / np.maximum(a.mean(1, keepdims=True), 1)
    fast, slow, out = a[0].copy(), a[0].copy(), []
    for x in a:
        fast += .3 * (x - fast)
        slow += .02 * (x - slow)
        out.append(abs(fast - slow).mean())
    out, sec = np.array(out), np.array(t).astype(int)
    return np.array([out[sec == k].max() for k in np.unique(sec) if k >= 4 and (sec == k).sum() > 5])


def compare(out):
    got = collections.defaultdict(dict)
    for p in sorted(glob.glob(os.path.join(out, "*.npz"))):
        label, d = os.path.basename(p).rsplit("-", 1)[0], np.load(p)
        for k in {n.split("/")[0] for n in d.files}:
            if len(d[f"{k}/t"]) > 60:
                got[k].setdefault(label, []).append((bend(d[f"{k}/t"], d[f"{k}/amp"]), d[f"{k}/rssi"]))
    labels = sorted({l for v in got.values() for l in v})
    print(f"{'link':8}" + "".join(f"{l[:14]:>22}" for l in labels) + "   (median bend, 90 %, dBm)")
    for k in sorted(got):
        row = f"{k:8}"
        for l in labels:
            if l not in got[k]:
                row += f"{'-':>22}"
                continue
            b = np.concatenate([x[0] for x in got[k][l]])
            r = np.concatenate([x[1] for x in got[k][l]])
            row += f"{np.median(b):9.3f}{np.percentile(b, 90):7.3f}{np.median(r):6.0f}" if len(b) else f"{'-':>22}"
        print(row)


def live(port):
    n, r = collections.Counter(), {}
    for t, k, rssi, a in lines(port, 10):
        n[k] += 1
        r[k] = rssi
    for k in sorted(n):
        print(f"{k:6}{n[k] / 10:6.0f}/s{r[k]:6d} dBm")


if __name__ == "__main__":
    a = sys.argv
    if len(a) >= 5 and a[1] == "rec":
        record(a[2], a[3], float(a[4]), a[5] if len(a) > 5 else DIR)
    elif len(a) >= 2 and a[1] == "cmp":
        compare(a[2] if len(a) > 2 else DIR)
    elif len(a) == 3 and a[1] == "live":
        live(a[2])
    else:
        sys.exit(__doc__)

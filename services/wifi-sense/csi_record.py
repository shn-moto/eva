"""Record the receiver board's CSI for some seconds under a label, and compare the labels.

    python csi_record.py rec <port> <label> <seconds> [dir]     one recording -> <dir>/<label>-<time>.npz
    python csi_record.py cmp [dir]                              how far apart the labels are

Needs pyserial and numpy. The recordings are of the home's people: the default dir is the private profile's.
Only the board's own transmitter is in them (src/main.cpp)."""
import glob
import os
import sys
import time

import numpy as np

DIR = os.path.join(os.path.dirname(__file__), "..", "..", "eva", "wifi-sense")
USE = [k for k in range(2, 64) if not 26 < k < 38]      # the legacy training field without the guard carriers


def record(port, label, seconds, out):
    import serial
    s = serial.Serial(port, 921600, timeout=.2)
    s.dtr = s.rts = False
    time.sleep(1.5)
    s.reset_input_buffer()
    t0, buf, us, rssi, rows, note = time.time(), b"", [], [], [], []
    while time.time() - t0 < seconds:
        buf += s.read(8192)
        *lines, buf = buf.split(b"\n")
        for l in lines:
            f = l.decode("ascii", "replace").strip().split(",")
            if f[0] == "S":
                note.append(f)
            if f[0] != "CSI" or len(f) != 9 or len(f[8]) < 256:
                continue
            try:
                x = np.frombuffer(bytes.fromhex(f[8][:256]), np.int8).astype(np.float32).reshape(-1, 2)
            except ValueError:
                continue                                  # a line cut by the serial buffer
            us.append(int(f[1]))
            rssi.append(int(f[2]))
            rows.append(np.hypot(x[:, 0], x[:, 1]))
    if not rows:
        sys.exit(f"no CSI: {note[-1:] or 'the board is silent'}")
    os.makedirs(out, exist_ok=True)
    p = os.path.join(out, f"{label}-{time.strftime('%H%M%S')}.npz")
    np.savez_compressed(p, amp=np.array(rows), us=np.array(us), rssi=np.array(rssi))
    print(f"{p}: {len(rows)} frames, {len(rows) / seconds:.0f}/s, rssi {np.mean(rssi):.0f} dBm")


def score(p):
    """The channel shape's bend (the board's measure: a fast average against a slow one), the peak of each
    second. The spread of single frames drowned a man crossing the line at -82 dBm: it is the receiver's noise
    (2026-11-28), the averages see him."""
    d = np.load(p)
    a = d["amp"][:, USE]
    a = a / np.maximum(a.mean(1, keepdims=True), 1)
    fast, slow, bend = a[0].copy(), a[0].copy(), []
    for x in a:
        fast += .2 * (x - fast)
        slow += .01 * (x - slow)
        bend.append(abs(fast - slow).mean())
    bend, sec = np.array(bend), ((d["us"] - d["us"][0]) % 2 ** 32) // 1_000_000
    return np.array([bend[sec == k].max() for k in np.unique(sec) if k >= 4 and (sec == k).sum() > 20]), d["rssi"]


def compare(out):
    got = {}
    for p in sorted(glob.glob(os.path.join(out, "*.npz"))):
        sc, rssi = score(p)
        got.setdefault(os.path.basename(p).rsplit("-", 1)[0], []).append((sc, rssi))
    print(f"{'label':14}{'seconds':>8}{'median':>9}{'10%':>8}{'90%':>8}{'rssi':>7}{'rssi sd':>9}")
    for k, v in got.items():
        sc, rs = np.concatenate([x[0] for x in v]), np.concatenate([x[1] for x in v])
        print(f"{k:14}{len(sc):8d}{np.median(sc):9.4f}{np.percentile(sc, 10):8.4f}{np.percentile(sc, 90):8.4f}"
              f"{rs.mean():7.0f}{rs.std():9.1f}")


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "rec":
        record(sys.argv[2], sys.argv[3], float(sys.argv[4]), sys.argv[5] if len(sys.argv) > 5 else DIR)
    elif len(sys.argv) >= 2 and sys.argv[1] == "cmp":
        compare(sys.argv[2] if len(sys.argv) > 2 else DIR)
    else:
        sys.exit(__doc__)

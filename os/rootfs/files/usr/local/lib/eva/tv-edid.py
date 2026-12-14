#!/usr/bin/env python3
"""The TV's EDID before the UI starts (eva-ui's ExecStartPre): the one the TV
gives when it can be read, else the last good one, else a plain Full HD TV.

2026-12-14: switched on at 13:01, the TV dropped HDMI for 2 s as always, and
after that its EDID did not read (0x6b from every address of the DDC bus). The
kernel then offers only its fallback modes, 1280x720 is not among them, and cog
died with "Failed to initialize DRM" every 11 s for 8 hours: no face, and
no command for the screen could do anything. The picture itself needs no DDC.

Each start asks the TV anew (the override is dropped first), so a TV that
answers again is believed again. Never fails the unit: no debugfs, no answer -
a line in the log and the UI starts as before.
"""
import os
import sys
import time

CONN = "/sys/class/drm/card0-HDMI-A-1/"
OVERRIDE = "/sys/kernel/debug/dri/0/HDMI-A-1/edid_override"
SAVED = "/var/lib/eva/tv.edid"
MODE = "1280x720"                  # COG_PLATFORM_DRM_VIDEO_MODE of eva-ui
TRIES = 4                          # 1 s apart: a TV just switched on may answer late
HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def write(path, data):
    with open(path, "wb", buffering=0) as f:
        f.write(data)


def probe():
    """Ask the connector again -> (its EDID, does it offer the UI's mode)."""
    write(CONN + "status", b"detect")
    return read(CONN + "edid"), MODE in read(CONN + "modes").decode().split()


def valid(edid):
    return (len(edid) >= 128 and len(edid) % 128 == 0 and edid.startswith(HEADER)
            and all(sum(edid[i:i + 128]) % 256 == 0 for i in range(0, len(edid), 128)))


def timing(clock, ha, hf, hs, ht, va, vf, vs, vt, w=1060, h=600):
    """A detailed timing: clock in 10 kHz, active / front porch / sync / total, the picture in mm."""
    hb, vb = ht - ha, vt - va
    return bytes([clock & 255, clock >> 8,
                  ha & 255, hb & 255, (ha >> 8) << 4 | hb >> 8,
                  va & 255, vb & 255, (va >> 8) << 4 | vb >> 8,
                  hf & 255, hs & 255, (vf & 15) << 4 | vs & 15,
                  (hf >> 8) << 6 | (hs >> 8) << 4 | (vf >> 4) << 2 | vs >> 4,
                  w & 255, h & 255, (w >> 8) << 4 | h >> 8, 0, 0, 0x1E])


def plain_tv():
    """EDID of a plain HDMI TV: 1080p and 720p, 60 and 50 Hz."""
    def seal(block):
        block = block.ljust(127, b"\0")
        return block + bytes([-sum(block) & 255])

    base = HEADER + bytes([0x16, 0xC1, 1, 0, 1, 0, 0, 0, 1, 36,     # maker "EVA", 2026
                           1, 3, 0x80, 106, 60, 120, 0x0A,          # EDID 1.3, digital, 106x60 cm
                           0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54,
                           0x20, 0, 0]) + b"\x01" * 16
    base += timing(14850, 1920, 88, 44, 2200, 1080, 4, 5, 1125)
    base += timing(7425, 1280, 110, 40, 1650, 720, 5, 5, 750)
    base += bytes([0, 0, 0, 0xFC, 0]) + b"Eva TV\n".ljust(13)
    base += bytes([0, 0, 0, 0xFD, 0, 23, 76, 15, 80, 17, 0, 10]) + b" " * 6
    base += b"\x01"                                                  # one extension follows
    modes = bytes([0x44, 16, 4, 31, 19])                             # 1080p60, 720p60, 1080p50, 720p50
    hdmi = bytes([0x65, 0x03, 0x0C, 0x00, 0x10, 0x00])               # HDMI, not DVI; address 1.0.0.0
    return seal(base) + seal(bytes([2, 3, 4 + len(modes + hdmi), 0]) + modes + hdmi)


def main():
    if not os.path.exists(OVERRIDE):
        print("tv edid: no debugfs override here, as the TV says")
        return
    write(OVERRIDE, b"reset")
    for i in range(TRIES):
        if i:
            time.sleep(1)
        edid, ok = probe()
        if ok and valid(edid):
            if edid != read(SAVED):
                write(SAVED + ".new", edid)
                os.replace(SAVED + ".new", SAVED)
                print(f"tv edid: read, {len(edid)} bytes, kept")
            return
    saved = read(SAVED)
    for name, edid in (("the last good one", saved), ("a plain Full HD TV", plain_tv())):
        if not valid(edid):
            continue
        write(OVERRIDE, edid)
        _, ok = probe()
        if ok:
            print(f"tv edid: not readable, {name} is used")
            return
    write(OVERRIDE, b"reset")
    print(f"tv edid: not readable and no override gave {MODE}")


if __name__ == "__main__":
    try:
        main()
    except OSError as e:
        print("tv edid:", e)
    sys.exit(0)

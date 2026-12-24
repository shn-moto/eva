"""The map on the TV for «где Иван» said at home (user, 2026-12-24): drawn on the hub from /mesh/places.db - no tile
server on the net sees which place the family looks at. The picture is ready-made (the Station's GPU is weak), the
words over it are HTML (no fonts here, the TV has them). A new point redraws it while it is on the screen."""
import base64
import html
import io
import math
import struct
import threading
import time

from core import mesh, profile, screen, tv
from core.util import log

W, H = 880, 560                       # the view beside her face (skills/screen SHOW_HTML)
SS = 2                                # drawn twice as big, then shrunk: smooth lines
SPAN_M = profile.tune("mesh.map_m", 3500)      # metres across the map
IDLE = profile.tune("mesh.map_idle", 600)      # s on the TV without a word
COL = {"bg": (24, 28, 36), "forest": (28, 58, 42), "park": (34, 70, 48), "water": (32, 74, 116), "wetland": (30, 60, 60)}
ROAD = {1: ((232, 168, 84), 7), 2: ((206, 178, 112), 5.5), 3: ((170, 172, 178), 4.5), 4: ((140, 146, 156), 3.5), 5: ((92, 100, 114), 2.2)}
AREAS = ("forest", "wetland", "park", "water", "pond")
LABELS = {"city": 26, "town": 24, "village": 22, "hamlet": 18, "suburb": 18, "neighbourhood": 15, "quarter": 16}
MARKS = ("station", "airport", "castle", "museum", "peak", "zoo", "stadium", "mall", "hospital", "hut", "attraction", "water", "park",
         "viewpoint", "university", "church")


class View:
    def __init__(self, lat, lon, span, w, h):
        self.lat, self.lon, self.w, self.h = lat, lon, w, h
        self.px = w / span                                       # pixels in a metre
        self.kx = 111320 * math.cos(math.radians(lat)) * self.px
        self.ky = 111320 * self.px
        dx, dy = w / 2 / self.kx, h / 2 / self.ky
        self.box = (lon - dx, lon + dx, lat - dy, lat + dy)

    def xy(self, lat, lon):
        return self.w / 2 + (lon - self.lon) * self.kx, self.h / 2 - (lat - self.lat) * self.ky


def _lines(blob, v, k):
    a = struct.unpack(f"<{len(blob) // 4}i", blob)
    out, cur = [], []
    for i in range(0, len(a), 2):
        if a[i] == mesh.SEP and a[i + 1] == mesh.SEP:
            out.append(cur)
            cur = []
        else:
            x, y = v.xy(a[i + 1] / 1e6, a[i] / 1e6)
            cur.append((x * k, y * k))
    return out + [cur]


def _rows(db, v, kinds, more=""):
    return db.execute("select o.kind, o.name, o.name_ru, o.area, o.cls, o.geom from box b cross join obj o on o.id=b.id where b.x1>=? "
                      f"and b.x0<=? and b.y1>=? and b.y0<=? and o.kind in ({','.join('?' * len(kinds))}) {more}", (*v.box, *kinds)).fetchall()


def picture(db, v, worst=5):
    """The base map -> PNG bytes. worst: the smallest roads drawn (an overview has only the big ones)."""
    from PIL import Image, ImageChops, ImageDraw
    im = Image.new("RGB", (v.w * SS, v.h * SS), COL["bg"])
    dr = ImageDraw.Draw(im)
    areas = _rows(db, v, AREAS)
    areas.sort(key=lambda r: (AREAS.index(r[0]), -(r[3] or 0)))
    for kind, _, _, area, _, geom in areas:
        if not area or area * v.px ** 2 < (4 if worst == 5 else 12):
            continue
        rings = [r for r in _lines(geom, v, SS) if len(r) > 2]
        col = COL["water" if kind == "pond" else kind]
        if len(rings) == 1:
            dr.polygon(rings[0], fill=col)
            continue
        # holes and islands: even-odd over the rings (a clearing in a forest is not forest)
        mask = Image.new("1", im.size)
        for ring in rings:
            one = Image.new("1", im.size)
            ImageDraw.Draw(one).polygon(ring, fill=1)
            mask = ImageChops.logical_xor(mask, one)
        im.paste(col, mask=mask)
    for *_, geom in _rows(db, v, ("river",)) if worst == 5 else ():      # an overview would be all streams
        for ln in _lines(geom, v, SS):
            dr.line(ln, fill=COL["water"], width=3 * SS, joint="curve")
    roads = sorted(_rows(db, v, ("way", "street", "road"), f"and o.cls<={int(worst)}"), key=lambda r: -r[4])
    thin = 1 if worst == 5 else 0.45
    for *_, cls, geom in roads:
        col, w = ROAD[cls]
        for ln in _lines(geom, v, SS):
            dr.line(ln, fill=col, width=max(1, round(w * thin * SS)), joint="curve")
    b = io.BytesIO()
    im.resize((v.w, v.h), Image.LANCZOS).quantize(96).save(b, "PNG", optimize=True)
    return b.getvalue()


def labels(db, v, taken):
    """Names that do not run over each other: settlements, landmarks, streets; -> html."""
    out = []

    def put(x, y, text, size, color, dot=False):
        w, h = len(text) * size * 0.56 + 8, size * 1.25
        box = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
        if box[0] < 4 or box[1] < 4 or box[2] > v.w - 4 or box[3] > v.h - 4 or any(
                box[0] < t[2] and t[0] < box[2] and box[1] < t[3] and t[1] < box[3] for t in taken):
            return
        taken.append(box)
        out.append(f'<b style="left:{x:.0f}px;top:{y:.0f}px;font-size:{size}px;color:{color}">{"• " if dot else ""}{html.escape(text)}</b>')

    for kind, name, *_, geom in sorted(_rows(db, v, tuple(LABELS)), key=lambda r: -LABELS[r[0]]):
        x, y = _lines(geom, v, 1)[0][0]
        put(x, y, name, LABELS[kind], "#fff")
    marks = [r for r in _rows(db, v, MARKS) if r[1] and len(r[1]) < 34]
    for kind, name, _, area, _, geom in sorted(marks, key=lambda r: MARKS.index(r[0]))[:60]:
        ring = _lines(geom, v, 1)[0]
        put(sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring), name, 15,
            "#9fd0ff" if kind == "water" else "#a8e6b4" if kind == "park" else "#ffd9a0", True)
        if len(out) > 28:
            break
    seen = set()
    for _, name, _, _, _, geom in sorted(_rows(db, v, ("street",)), key=lambda r: r[4]):
        ln = _lines(geom, v, 1)[0]
        if name in seen or len(out) > 44:
            continue
        x, y = ln[len(ln) // 2]
        n = len(taken)
        put(x, y, name, 13, "#c3cad6")
        if len(taken) > n:
            seen.add(name)
    return "".join(out)


def face(label):
    """The family member's face from the photo archive as a data URL, for the mark on the map (user, 2026-12-24:
    their place - their face); "" - a plain dot. By the family accounts: the tree has namesakes."""
    import urllib.request

    import photolib
    try:
        pid = next((u["person_id"] for u in photolib.users()
                    if u.get("person_id") and (u.get("person_name") or "").lower() == label.lower()), None)
        fid = pid and photolib.person(pid).get("cover_face_id")
        if not fid:
            return ""
        with urllib.request.urlopen(f"{photolib.API}/faces/{int(fid)}/thumb", timeout=5) as r:
            return "data:image/jpeg;base64," + base64.b64encode(r.read()).decode()
    except (OSError, ValueError) as e:
        log(f"mesh: map: no face: {e!r}")
        return ""


def page(p, title, note, pic=""):
    """-> the whole HTML page for the view. pic: the face on the mark (a data URL)."""
    db = mesh._open(mesh.PLACES)
    try:
        v = View(p["lat"], p["lon"], SPAN_M, W, H)
        home, inset, taken = profile.WEATHER, "", [(W / 2 - 48, H / 2 - 48, W / 2 + 48, H / 2 + 48), (0, H - 60, W, H), (W - 140, H - 84, W, H)]
        far = mesh.metres(home["lat"], home["lon"], p["lat"], p["lon"]) if "lat" in home and "lon" in home else 0
        src = lambda b: "data:image/png;base64," + base64.b64encode(b).decode()
        if far > SPAN_M * 0.35:
            # where it is from home: a small map with both
            iw, ih = 250, 170
            o = View((home["lat"] + p["lat"]) / 2, (home["lon"] + p["lon"]) / 2, max(far * 2.2, 6000), iw, ih)
            hx, hy = o.xy(home["lat"], home["lon"])
            px, py = o.xy(p["lat"], p["lon"])
            inset = (f'<div class="in"><img src="{src(picture(db, o, 3 if far < 15000 else 2 if far < 60000 else 1))}"><i class="h" style="left:{hx:.0f}px;top:{hy:.0f}px">'
                     f'дом</i><i class="p" style="left:{px:.0f}px;top:{py:.0f}px"></i></div>')
            taken.append((W - iw - 20, 0, W, ih + 20))
        base, names = picture(db, v), labels(db, v, taken)
    finally:
        db.close()
    mark = f'<img class="who" src="{pic}">' if pic else '<div class="p big" style="left:50%;top:50%"></div>'
    return f"""<!doctype html><meta charset="utf-8"><style>
body{{margin:0;background:#05070d;color:#fff;font-family:sans-serif;overflow:hidden}}
#m{{position:absolute;left:50%;top:50%;width:{W}px;height:{H}px;margin:-{H // 2}px 0 0 -{W // 2}px;overflow:hidden}}
#m img{{display:block}}
b{{position:absolute;transform:translate(-50%,-50%);white-space:nowrap;font-weight:600;text-shadow:0 0 3px #000,0 0 3px #000,0 1px 4px #000}}
.p{{position:absolute;width:12px;height:12px;margin:-9px 0 0 -9px;border-radius:50%;background:#ff4d4d;border:3px solid #fff}}
.big{{width:20px;height:20px;margin:-14px 0 0 -14px;border-width:4px;box-shadow:0 0 0 16px rgba(255,77,77,.28)}}
#m .who{{position:absolute;left:50%;top:50%;width:72px;height:72px;margin:-40px 0 0 -40px;border-radius:50%;border:4px solid #ff4d4d;object-fit:cover;box-shadow:0 0 0 3px #fff}}
.h{{position:absolute;transform:translate(-50%,-50%);font:700 14px sans-serif;color:#05070d;background:#8fe9ff;border-radius:5px;padding:1px 5px}}
.in{{position:absolute;right:10px;top:10px;border:2px solid #8fe9ff;border-radius:8px;overflow:hidden}}
#t{{position:absolute;left:0;right:0;bottom:0;padding:12px 18px;background:rgba(5,7,13,.86);font-size:24px}}
#t span{{color:#8fe9ff;font-size:19px;margin-left:12px}} #c{{position:absolute;right:10px;bottom:64px;font-size:11px;color:#8b93a3}}
</style><div id="m"><img src="{src(base)}">{names}{mark}{inset}
<div id="c">© OpenStreetMap</div><div id="t">{html.escape(title)}<span>{html.escape(note)}</span></div></div>"""


def presentation(node, label):
    p = mesh.last(node)
    if not p:
        return None
    note = time.strftime("точка %H:%M" if time.time() - p["ts"] < 43200 else "точка %d.%m %H:%M", time.localtime(p["ts"]))
    at_home, dist = mesh.home_part(p["lat"], p["lon"])
    doc = page(p, f"{label}: {'дома' if at_home else dist}", note, face(label))
    return {"kind": "html", "title": f"Где {label}", "html": doc, "full": False, "idle": IDLE, "mesh_ts": p["ts"]}


def show(node, label):
    """The map goes on the TV when it is on, beside the answer (never delays or breaks it), and follows new points."""
    if tv.on() is False:
        return

    def run():
        try:
            t = time.time()
            cur = presentation(node, label)
            if not cur:
                return
            log(f"mesh: map for the TV in {time.time() - t:.1f} s, {len(cur['html']) >> 10} KB")
            screen.present(cur)
            while screen.state["p"] is cur:
                time.sleep(10)
                p = mesh.last(node)
                if p and p["ts"] > cur["mesh_ts"] and screen.state["p"] is cur:
                    new, touched = presentation(node, label), screen.state["touched"]
                    if screen.state["p"] is cur:
                        cur = new
                        screen.present(cur)
                        screen.state["touched"] = touched      # a new point is not a word about the screen: the idle time runs on
        except Exception as e:
            log(f"mesh: map: {e!r}")
    threading.Thread(target=run, daemon=True, name="mesh-map").start()

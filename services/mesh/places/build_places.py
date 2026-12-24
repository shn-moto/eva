"""Step 2 of places.db: the filtered extract -> SQLite with an R-tree, read by app/core/mesh.py.
Offline on purpose: a geocoder on the net would learn where the family is.

    build_places.py out.osm.pbf places.db

obj(id, kind, name, name_ru, area, cls, geom); cls: a road's rank, 1 motorway - 5 lane; geom: int32 pairs (lon, lat) * 1e6, rings / lines separated by a pair of
2^31-1; box - the R-tree over their bounds. Kinds: KINDS below, places by their own value (city, village ...);
"way" and "pond" have no name: only for the map on the TV (app/core/meshmap.py)."""
import math
import os
import sqlite3
import struct
import sys

import osmium
import shapely
from shapely import wkb

SEP = 2 ** 31 - 1
PLACES = {"city", "town", "village", "hamlet", "suburb", "quarter", "neighbourhood", "isolated_dwelling"}
KINDS = (("aeroway", {"aerodrome": "airport"}), ("railway", {"station": "station", "halt": "station"}),
         ("tourism", {"zoo": "zoo", "theme_park": "theme_park", "museum": "museum", "alpine_hut": "hut",
                      "wilderness_hut": "hut", "camp_site": "camp", "viewpoint": "viewpoint", "attraction": "attraction"}),
         ("historic", {"castle": "castle", "ruins": "ruins", "monument": "monument", "fort": "fort", "manor": "manor",
                       "archaeological_site": "ruins"}),
         ("natural", {"peak": "peak", "saddle": "saddle", "cave_entrance": "cave", "water": "water", "beach": "beach",
                      "wood": "forest", "wetland": "wetland"}),
         ("leisure", {"park": "park", "nature_reserve": "reserve", "stadium": "stadium", "water_park": "water_park",
                      "golf_course": "golf", "marina": "marina", "sports_centre": "sports"}),
         ("shop", {"mall": "mall", "department_store": "mall", "supermarket": "shop", "doityourself": "shop"}),
         ("amenity", {"hospital": "hospital", "university": "university", "school": "school", "townhall": "townhall",
                      "place_of_worship": "church", "marketplace": "market", "theatre": "theatre", "fuel": "fuel",
                      "bus_station": "bus_station"}),
         ("landuse", {"forest": "forest", "cemetery": "cemetery", "allotments": "allotments"}))
ROADS = {"motorway": 1, "trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4}
COARSE = {"forest", "water", "pond", "admin8", "admin9", "natpark", "reserve", "wetland"}


def kind_of(t):
    if t.get("boundary") == "national_park":
        return "natpark"
    if t.get("boundary") == "administrative":
        return {"8": "admin8", "9": "admin9"}.get(t.get("admin_level"))
    for key, vals in KINDS:
        k = vals.get(t.get(key))
        if k:
            return k
    return None


def pack(geom):
    parts = []
    for g in getattr(geom, "geoms", [geom]):
        parts += [g.exterior, *g.interiors] if g.geom_type == "Polygon" else [g]
    out = []
    for i, r in enumerate(parts):
        if i:
            out += [SEP, SEP]
        for x, y in r.coords:
            out += [round(x * 1e6), round(y * 1e6)]
    return struct.pack(f"<{len(out)}i", *out)


def main(src, dst):
    tmp = dst + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    db.executescript("pragma journal_mode=off; pragma synchronous=off;"
                     "create table obj(id integer primary key, kind text, name text, name_ru text, area real, cls int, geom blob);"
                     "create virtual table box using rtree(id, x0, x1, y0, y1);")
    wkbf, n, seen, bad = osmium.geom.WKBFactory(), 0, {}, 0

    def add(kind, t, geom, area=0.0, cls=None):
        nonlocal n
        n += 1
        seen[kind] = seen.get(kind, 0) + 1
        x0, y0, x1, y1 = geom.bounds
        db.execute("insert into obj values(?,?,?,?,?,?,?)",
                   (n, kind, t.get("name") or t.get("brand") or t.get("ref"), t.get("name:ru"), area, cls, pack(geom)))
        db.execute("insert into box values(?,?,?,?,?)", (n, x0, x1, y0, y1))

    # the bare nodes of the lines are dropped before Python sees them: 40 M of them took most of the time
    for o in osmium.FileProcessor(src).with_areas().with_filter(osmium.filter.EmptyTagFilter()):
        t = o.tags
        try:
            if o.is_node():
                kind = t.get("place") if t.get("place") in PLACES else kind_of(t)
                if kind and kind != "forest" and (t.get("name") or t.get("brand")):
                    add(kind, t, shapely.Point(o.lon, o.lat))
            elif o.is_way():
                cls = None
                kind = "river" if t.get("waterway") in ("river", "canal", "stream") else None
                if t.get("highway"):
                    cls = ROADS.get(t.get("highway"), 5)
                    # a numbered road is known by its number outside towns, a street by its name
                    kind = "street" if t.get("name") else "road" if cls < 3 and t.get("ref") else "way"
                elif not (t.get("name") or t.get("ref")):
                    kind = None
                if kind:
                    add(kind, t, wkb.loads(wkbf.create_linestring(o), hex=True).simplify(0.00005), cls=cls)
            elif o.is_area():
                kind = kind_of(t)
                named = t.get("name") or t.get("brand")
                if kind == "water" and not named:
                    kind = "pond"
                if not kind or not (named or kind in ("forest", "pond")):
                    continue
                g = wkb.loads(wkbf.create_multipolygon(o), hex=True)
                # square metres, near enough for a rank
                area = g.area * 111320 ** 2 * abs(math.cos(math.radians(g.centroid.y)))
                if kind == "forest" and area < 10000 or kind == "pond" and area < 1000:
                    continue                     # a clump of trees is not «в лесу»
                g = g.simplify(0.00015 if kind in COARSE else 0.00003, preserve_topology=True)
                add(kind, t if named or not t.get("ref") else {}, g, area)
        except (RuntimeError, shapely.errors.ShapelyError):
            bad += 1                             # a broken geometry in the map: skipped, counted
    db.execute("create index obj_kind on obj(kind)")
    db.commit()
    db.close()
    os.replace(tmp, dst)
    print("objects", n, "broken", bad, dict(sorted(seen.items(), key=lambda x: -x[1])), "MB", os.path.getsize(dst) >> 20)


if __name__ == "__main__":
    main(*sys.argv[1:3])

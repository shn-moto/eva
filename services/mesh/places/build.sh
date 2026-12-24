#!/bin/sh
# places.db for «где Иван» - run on the hub, once in a while (the map ages slowly):
#   sh build.sh europe/poland        # Geofabrik's area; ~2 GB down, ~15 min, needs ~5 GB free
set -e
AREA=${1:?area, e.g. europe/poland}
here=$(cd "$(dirname "$0")" && pwd); d=$HOME/eva-data/mesh
mkdir -p "$d/osm" "$d/data"
cp "$here/filter.sh" "$here/build_places.py" "$d/osm/"
[ -n "$SKIP_FILTER" ] || docker run --rm --memory 4g --cpus 4 -e AREA="$AREA" -v "$d/osm:/osm" debian:bookworm-slim sh /osm/filter.sh
docker run --rm --memory 6g --cpus 4 -v "$d/osm:/osm" -v "$d/data:/data" python:3.12-slim sh -c \
  "pip install -q --root-user-action=ignore osmium shapely && python /osm/build_places.py /osm/out.osm.pbf /data/places.db"

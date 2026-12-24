#!/bin/sh
# places.db for «где Иван» - run on the hub, once in a while (the map ages slowly):
#   sh build.sh europe/poland 19.0,49.0,21.0,51.0      # Geofabrik's area; ~2 GB down, needs ~5 GB free;
#                                  # the box (west,south,east,north) keeps only the home's region: minutes, not an hour
#   SKIP_FILTER=1 sh build.sh ...  # another box from the extract filtered before
set -e
AREA=${1:?area, e.g. europe/poland}; BOX=$2
here=$(cd "$(dirname "$0")" && pwd); d=$HOME/eva-data/mesh
mkdir -p "$d/osm" "$d/data"
cp "$here/filter.sh" "$here/build_places.py" "$d/osm/"
[ -n "$SKIP_FILTER" ] || docker run --rm --memory 4g --cpus 4 -e AREA="$AREA" -v "$d/osm:/osm" debian:bookworm-slim sh /osm/filter.sh
docker run --rm --memory 6g --cpus 4 -e BOX="$BOX" -v "$d/osm:/osm" -v "$d/data:/data" python:3.12-slim sh -c '
set -e; apt-get update -qq; apt-get install -y -qq libexpat1 osmium-tool >/dev/null 2>&1; in=/osm/out.osm.pbf
[ -z "$BOX" ] || { osmium extract -O -s smart -b "$BOX" -o /osm/region.osm.pbf $in; in=/osm/region.osm.pbf; }
pip install -q --root-user-action=ignore osmium shapely 2>/dev/null
python /osm/build_places.py $in /data/places.db'

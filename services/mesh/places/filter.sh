#!/bin/sh
# Step 1 of places.db, in a container (build.sh): a country's OpenStreetMap extract, only what a place can be told by.
set -e
cd /osm
apt-get update -qq && apt-get install -y -qq osmium-tool curl ca-certificates >/dev/null
U=https://download.geofabrik.de/$AREA-latest.osm.pbf
# "latest" moves daily: the file and its md5 are taken from the same dated name
N=$(curl -sLI "$U" | tr -d '\r' | sed -n 's/^[Ll]ocation: .*\/\([a-z-]*-[0-9]*\.osm\.pbf\)$/\1/p' | head -1)
[ -n "$N" ] && U=https://download.geofabrik.de/$(dirname "$AREA")/$N
echo "from $U"
curl -fsSL -o in.osm.pbf "$U"
[ "$(curl -fsSL "$U.md5" | cut -d' ' -f1)" = "$(md5sum in.osm.pbf | cut -d' ' -f1)" ] || { echo "md5 differs"; exit 1; }
osmium tags-filter -O -o out.osm.pbf in.osm.pbf \
  n/place=city,town,village,hamlet,suburb,quarter,neighbourhood,isolated_dwelling \
  a/boundary=administrative,national_park,protected_area a/landuse=forest,cemetery,allotments \
  a/natural=wood,water,beach,wetland n/natural=peak,saddle,cave_entrance w/waterway=river,canal,stream \
  w/highway=motorway,trunk,primary,secondary,tertiary,residential,unclassified,living_street,pedestrian \
  nwr/railway=station,halt nwr/aeroway=aerodrome nwr/historic=castle,ruins,monument,fort,archaeological_site,manor \
  nwr/tourism=attraction,museum,viewpoint,alpine_hut,wilderness_hut,camp_site,zoo,theme_park \
  nwr/leisure=park,nature_reserve,stadium,water_park,golf_course,marina,sports_centre \
  nwr/shop=mall,supermarket,doityourself,department_store \
  nwr/amenity=fuel,hospital,university,school,townhall,place_of_worship,marketplace,theatre,bus_station
rm in.osm.pbf

"""What reached home: report.py [hours] [db]. Prints our positions (distance from HOME=lat,lon or the first point) and who was heard."""
import math, os, sqlite3, sys, time
hours = float(sys.argv[1]) if len(sys.argv) > 1 else 24
db = sqlite3.connect('file:%s?mode=ro' % (sys.argv[2] if len(sys.argv) > 2 else '/data/mesh.db'), uri=True)
since = time.time() - hours * 3600


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


rows = db.execute('select ts,node,lat,lon,hops,rssi,snr from position where ts>? order by ts', (since,)).fetchall()
home = tuple(map(float, os.environ['HOME_POS'].split(','))) if os.environ.get('HOME_POS') else (rows[0][2:4] if rows else None)
print('positions:', len(rows))
for ts, node, lat, lon, hops, rssi, snr in rows:
    print(time.strftime('%d.%m %H:%M:%S', time.localtime(ts)), node, '%.5f,%.5f' % (lat, lon), '%.2f km' % km(home, (lat, lon)),
          'hops', hops, 'rssi', rssi, 'snr', snr)
print('heard (node, packets, fewest hops, best rssi):')
for r in db.execute('select node,count(*),min(hops),max(rssi) from heard where ts>? group by node order by 2 desc limit 40', (since,)):
    print(*r)

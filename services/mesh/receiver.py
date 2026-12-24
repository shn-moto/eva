"""Home end of the mesh: listens to a Meshtastic board on USB and stores what it hears in SQLite.

The brain reads the file (app/core/mesh.py: «где Иван»), this container has no network at all.

Stored: positions of OUR nodes only (they come decrypted, the board holds the `family` key); for every other packet
only sender id, type, hops and signal - never texts, never strangers' positions. Nothing is sent to the mesh.
One run = one connection: when the board goes away the process ends and docker starts it again.
"""
import glob, os, sqlite3, sys, threading, time

DB = os.environ.get('DB', '/data/mesh.db')
OURS = set(filter(None, os.environ.get('OUR_NODES', '').split(',')))      # !<8 hex>,... - ~/eva-data/mesh.env
KEEP_DAYS = int(os.environ.get('KEEP_DAYS', '30'))

SCHEMA = """
create table if not exists position(id integer primary key, ts integer, node text, lat real, lon real, alt real,
  fix_ts integer, hops integer, rssi integer, snr real, relay integer, via_mqtt integer, packet integer,
  unique(node, packet));
create table if not exists heard(id integer primary key, ts integer, node text, port text, hops integer,
  rssi integer, snr real, relay integer, via_mqtt integer);
create table if not exists battery(id integer primary key, ts integer, node text, level integer, voltage real);
"""


def open_db(path):
    db = sqlite3.connect(path, check_same_thread=False, timeout=10)
    # not WAL: the brain reads the file from a read-only mount, where WAL's side files cannot be made
    db.execute('pragma journal_mode=delete')
    db.executescript(SCHEMA)
    for t in ('position', 'heard', 'battery'):
        db.execute(f'delete from {t} where ts < ?', (int(time.time()) - KEEP_DAYS * 86400,))
    db.commit()
    return db


def hops_of(p):
    # hopStart is absent when 0 or unknown (old firmware): then the count is unknown, not zero
    start = p.get('hopStart')
    return None if start is None else start - p.get('hopLimit', 0)


def store(db, p, now=None):
    now = int(now or time.time())
    node = p.get('fromId') or '!%08x' % p['from']
    d = p.get('decoded', {})
    port = d.get('portnum', 'ENCRYPTED')
    hops, rssi, snr = hops_of(p), p.get('rxRssi'), p.get('rxSnr')
    relay, mqtt = p.get('relayNode'), int(bool(p.get('viaMqtt')))
    db.execute('insert into heard(ts,node,port,hops,rssi,snr,relay,via_mqtt) values(?,?,?,?,?,?,?,?)',
               (now, node, port, hops, rssi, snr, relay, mqtt))
    if node in OURS:
        pos = d.get('position', {})
        if port == 'POSITION_APP' and 'latitude' in pos and 'longitude' in pos:
            db.execute('insert or ignore into position(ts,node,lat,lon,alt,fix_ts,hops,rssi,snr,relay,via_mqtt,packet) '
                       'values(?,?,?,?,?,?,?,?,?,?,?,?)',
                       (now, node, pos['latitude'], pos['longitude'], pos.get('altitude'), pos.get('time'),
                        hops, rssi, snr, relay, mqtt, p.get('id')))
        m = d.get('telemetry', {}).get('deviceMetrics', {})
        if m:
            db.execute('insert into battery(ts,node,level,voltage) values(?,?,?,?)',
                       (now, node, m.get('batteryLevel'), m.get('voltage')))
    db.commit()
    return node, port, hops, rssi


def find_port():
    ports = sorted(glob.glob('/dev/serial/by-id/*CP210*')) or sorted(glob.glob('/dev/ttyUSB*'))
    return ports[0] if ports else None


def main():
    from pubsub import pub
    import meshtastic.serial_interface as si
    db, lock, gone = open_db(DB), threading.Lock(), threading.Event()
    print('waiting for the board', flush=True)
    while not (port := find_port()):
        time.sleep(3)

    def rx(packet, interface):
        try:
            with lock:
                node, kind, hops, rssi = store(db, packet)
            print('rx', node, kind, 'hops', hops, 'rssi', rssi, flush=True)  # no coordinates in the log
        except Exception as e:
            print('store failed:', type(e).__name__, e, flush=True)

    def lost(interface):
        gone.set()

    pub.subscribe(rx, 'meshtastic.receive')
    pub.subscribe(lost, 'meshtastic.connection.lost')
    iface = si.SerialInterface(port)
    print('connected to !%08x on %s, nodes known: %d' % (iface.myInfo.my_node_num, port, len(iface.nodes or {})), flush=True)
    while not gone.wait(5):
        if not os.path.exists(port):
            break
    print('board gone', flush=True)
    os._exit(1)  # the reader thread may hang on a vanished port


if __name__ == '__main__':
    main()

"""Home end of the mesh: listens to a Meshtastic board (USB, else Wi-Fi) and stores what it hears in SQLite.

The brain reads the file (app/core/mesh.py: «где Иван»), this container has no network at all
unless the board is on Wi-Fi (MESH_HOST: its address; its port 4403 takes one client at a time).

Stored: positions of OUR nodes only (they come decrypted, the board holds the `family` key); for every other packet
only sender id, type, hops and signal - never strangers' positions. Of texts only commands to Eva («@ivan>sos 52.5,13.4»,
user, 2026-12-24): from OUR nodes and in the family channel alone - on the public one anybody can sign as our node.
Sent to the mesh: Eva's answers to them, files she puts into OUT, and after a command without coordinates a request
to that board for its position (to put them into an iPhone shortcut is a puzzle, user 2026-12-24).
One run = one connection: when the board goes away the process ends and docker starts it again.
"""
import glob, json, os, re, socket, sqlite3, sys, threading, time

DB = os.environ.get('DB', '/data/mesh.db')
OURS = set(filter(None, os.environ.get('OUR_NODES', '').split(',')))      # !<8 hex>,... - ~/eva-data/mesh.env
HOST = os.environ.get('MESH_HOST', '').strip()                            # the board on Wi-Fi: address, used when none is on USB
OUT = os.environ.get('OUT', '/out')                                       # answers: *.json {"text"}
FAMILY = os.environ.get('FAMILY_CHANNEL', 'family')
ASK_AT = (0, 20, 60, 200, 400)                                            # s after the command; a board answers once in 3 min
OUT_OLD = 600                                                             # s: a later answer is of no use
WORDS = re.compile(r'(?i)@\w+\s*>\s*(say|скажи|tg|тг|telegram|телеграм)\b')          # words for somebody: app/core/meshmsg.py
KEEP_DAYS = int(os.environ.get('KEEP_DAYS', '30'))

SCHEMA = """
create table if not exists position(id integer primary key, ts integer, node text, lat real, lon real, alt real,
  fix_ts integer, hops integer, rssi integer, snr real, relay integer, via_mqtt integer, packet integer,
  unique(node, packet));
create table if not exists heard(id integer primary key, ts integer, node text, port text, hops integer,
  rssi integer, snr real, relay integer, via_mqtt integer);
create table if not exists command(id integer primary key autoincrement, ts integer, node text, text text, lat real, lon real,
  packet integer, unique(node, packet));
create table if not exists battery(id integer primary key, ts integer, node text, level integer, voltage real);
"""


def open_db(path):
    db = sqlite3.connect(path, check_same_thread=False, timeout=10)
    # not WAL: the brain reads the file from a read-only mount, where WAL's side files cannot be made
    db.execute('pragma journal_mode=delete')
    db.executescript(SCHEMA)
    for t in ('position', 'heard', 'battery', 'command'):
        db.execute(f'delete from {t} where ts < ?', (int(time.time()) - KEEP_DAYS * 86400,))
    db.commit()
    return db


def hops_of(p):
    # hopStart is absent when 0 or unknown (old firmware): then the count is unknown, not zero
    start = p.get('hopStart')
    return None if start is None else start - p.get('hopLimit', 0)


def point(text):
    """Coordinates in a command -> (lat, lon) or None. An iPhone set to Russian writes 52,5 for 52.5."""
    n = [float(x.replace(',', '.')) for x in re.findall(r'-?\d{1,3}[.,]\d+', text)[:2]]
    return tuple(n) if len(n) == 2 and abs(n[0]) <= 90 and abs(n[1]) <= 180 and any(n) else None


def command(db, p, node, now, hops, rssi, snr, relay, mqtt):
    text = (p['decoded'].get('text') or '').strip()
    if not re.match(r'@\w+\s*>', text):
        return
    # words for somebody («@eva>say(1)>купи 1,5 кг и 2,5 л») hold no coordinates of the sender
    lat, lon = (None if WORDS.match(text) else point(text)) or (None, None)
    new = db.execute('insert or ignore into command(ts,node,text,lat,lon,packet) values(?,?,?,?,?,?)',
                     (now, node, text[:200], lat, lon, p.get('id'))).rowcount
    if new and lat is not None:                    # the newest point of the person: the map and «где Иван» take it too
        db.execute('insert or ignore into position(ts,node,lat,lon,fix_ts,hops,rssi,snr,relay,via_mqtt,packet) '
                   'values(?,?,?,?,?,?,?,?,?,?,?)', (now, node, lat, lon, now, hops, rssi, snr, relay, mqtt, p.get('id')))


def store(db, p, now=None, family=None):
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
        if port == 'TEXT_MESSAGE_APP' and family and p.get('channel', 0) == family:
            command(db, p, node, now, hops, rssi, snr, relay, mqtt)
        m = d.get('telemetry', {}).get('deviceMetrics', {})
        if m:
            db.execute('insert into battery(ts,node,level,voltage) values(?,?,?,?)',
                       (now, node, m.get('batteryLevel'), m.get('voltage')))
    db.commit()
    return node, port, hops, rssi


def find_port():
    ports = sorted(glob.glob('/dev/serial/by-id/*CP210*')) or sorted(glob.glob('/dev/ttyUSB*'))
    return ports[0] if ports else None


def open_tcp(host, gone):
    """The board on Wi-Fi. Unlike the library's own class: no silent reconnects (one run = one connection), and a board
    that vanished without a goodbye (power, Wi-Fi) is noticed in about a minute, not in a quarter of an hour."""
    from meshtastic.tcp_interface import TCPInterface

    class Tcp(TCPInterface):
        def myConnect(self):
            s = socket.create_connection((self.hostname, self.portNumber), timeout=10)
            s.settimeout(None)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for opt, val in (('TCP_KEEPIDLE', 30), ('TCP_KEEPINTVL', 10), ('TCP_KEEPCNT', 3), ('TCP_USER_TIMEOUT', 60000)):
                s.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
            self.socket = s

        def _reconnect(self):
            self._wantExit = True
            gone.set()

    # noNodes: without the board's list of the whole mesh. A Heltec V2 with 100 nodes has ~30 KB of memory left on Wi-Fi,
    # chokes on sending it and reboots: 5 minutes of failed connects after each restart (2026-12-29, 12-30)
    return Tcp(host, timeout=60, noNodes=True)


def ask(db, asked, send, now=None):
    """A position request to each board whose fresh command brought no coordinates, until a newer point is here."""
    now = now or time.time()
    for cid, ts, node, text in db.execute('select id, ts, node, text from command where ts>? and lat is null', (now - ASK_AT[-1] - 60,)).fetchall():
        n = asked.get(cid, 0)
        if n >= len(ASK_AT) or WORDS.match(text) or not re.search('sos|сос', text.lower()) or now - ts < ASK_AT[n]:
            continue
        if db.execute('select 1 from position where node=? and ts>=?', (node, ts)).fetchone():
            asked[cid] = len(ASK_AT)
            continue
        asked[cid] = n + 1
        send(node)
        print('asked', node, 'for its position,', n + 1, flush=True)


def answers(send):
    """Eva's answers waiting in OUT go to the family channel, oldest first; a failed one stays for the next time."""
    for f in sorted(glob.glob(os.path.join(OUT, '*.json'))):
        try:
            with open(f, encoding='utf-8') as h:
                text = json.load(h)['text']
            if time.time() - os.path.getmtime(f) < OUT_OLD:
                while len(text.encode()) > 200:    # the radio's limit is in bytes, a Russian letter takes two
                    text = text[:-1]
                send(text)
                print('answer sent', flush=True)
        except (ValueError, KeyError, TypeError) as e:
            print('bad answer:', type(e).__name__, flush=True)
        os.remove(f)


def main():
    from pubsub import pub
    import meshtastic.serial_interface as si
    from meshtastic.protobuf import mesh_pb2, portnums_pb2
    db, lock, gone, chan, asked = open_db(DB), threading.Lock(), threading.Event(), {}, {}

    def rx(packet, interface):
        try:
            with lock:
                node, kind, hops, rssi = store(db, packet, family=chan.get('family'))
            print('rx', node, kind, 'hops', hops, 'rssi', rssi, flush=True)  # no coordinates in the log
        except Exception as e:
            print('store failed:', type(e).__name__, e, flush=True)

    def lost(interface):
        gone.set()

    pub.subscribe(rx, 'meshtastic.receive')
    pub.subscribe(lost, 'meshtastic.connection.lost')
    print('waiting for the board', flush=True)
    iface = None
    while not (port := find_port()) and not iface:
        # straight to the real connection: one opened and closed as a probe hangs the board's API (2026-12-25)
        try:
            iface = HOST and open_tcp(HOST, gone)
        except OSError:
            pass
        if not iface:
            time.sleep(3)
    iface = iface or si.SerialInterface(port)
    print('connected to !%08x on %s, nodes known: %d' % (iface.myInfo.my_node_num, port or 'Wi-Fi', len(iface.nodes or {})), flush=True)
    chan['family'] = next((c.index for c in iface.localNode.channels or [] if c.role and c.settings.name == FAMILY), None)
    print('family channel:', chan['family'], flush=True)     # None or 0 (public): no commands, no answers
    while not gone.wait(2):
        if port and not os.path.exists(port):
            break
        if chan['family']:
            try:
                with lock:
                    ask(db, asked, lambda node: iface.sendData(
                        mesh_pb2.Position(), destinationId=node, portNum=portnums_pb2.PortNum.POSITION_APP,
                        wantResponse=True, channelIndex=chan['family']))
                answers(lambda t: iface.sendText(t, channelIndex=chan['family']))
            except Exception as e:
                print('answer failed:', type(e).__name__, e, flush=True)
    print('board gone', flush=True)
    os._exit(1)  # the reader thread may hang on a vanished board


if __name__ == '__main__':
    main()

"""Ask one of our nodes for its position over the family channel (index 1) and store the answer.
Needs the board for itself: stop eva-mesh first. ask.py !<node>   (a node answers at most once per 3 min)"""
import os, sys, threading, time
sys.path.insert(0, '/app')
import receiver as r
from pubsub import pub
import meshtastic.serial_interface as si
from meshtastic.protobuf import mesh_pb2, portnums_pb2
dest, db, got = sys.argv[1], r.open_db(r.DB), []


def rx(packet, interface):
    node, kind, hops, rssi = r.store(db, packet)
    d = packet.get('decoded', {})
    print('rx', node, kind, 'hops', hops, 'rssi', rssi, 'snr', packet.get('rxSnr'), d.get('routing', {}).get('errorReason', ''), flush=True)
    if node == dest and kind == 'POSITION_APP':
        pos = d.get('position', {})
        got.append('coordinates' if 'latitude' in pos else 'an empty position')
        print('answer has', got[-1], '| fix', time.strftime('%H:%M:%S', time.localtime(pos.get('time', 0))), '| precision', pos.get('precisionBits'), flush=True)


pub.subscribe(rx, 'meshtastic.receive')
port = r.find_port()
iface = si.SerialInterface(port) if port else r.open_tcp(r.HOST, threading.Event())
print('channels:', [(c.index, c.settings.name or 'primary', c.settings.module_settings.position_precision) for c in iface.localNode.channels if c.role], flush=True)
time.sleep(6)
for n in range(2):
    print('ask', n + 1, flush=True)
    iface.sendData(mesh_pb2.Position(), destinationId=dest, portNum=portnums_pb2.PortNum.POSITION_APP, wantResponse=True, channelIndex=1)
    end = time.time() + 15
    while time.time() < end and not got:
        time.sleep(.2)
    if got:
        break
print('RESULT:', got or 'no answer', flush=True)
os._exit(0 if got else 1)

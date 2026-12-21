# Wi-Fi sensing: where people move, without cameras

State of 2026-12-01 (rooms re-made that day: nothing taught). Code: `services/wifi-sense` (hub service + firmware), `services/admin` (page «Датчики», the
tablet page `/teach`). The household's half (addresses, MACs, plan, recordings) is on the hub, not in git.

## What it does, and what it does not

- Tells **in which rooms somebody moves**, several rooms at once, and roughly **where in the room**, and draws it on
  the home's plan (3D and flat).
- Does not count people, does not know who they are, does not see a person who sits still. Names must come from
  elsewhere (voice, faces, phones).
- `phones.py`: which of the family's **own** phones are at home (a journal of came / gone). Nobody else's is kept.

## How it works

1. **Links.** A node (ESP32) measures the channel (CSI, 51 LLTF carriers) of frames it hears from known transmitters:
   the other nodes (ESP-NOW, 40/s, MCS0: the default 1 Mbps carries no CSI), the home's routers (they talk because the
   hub pings devices behind them), **smart plugs** (they answer a ping). A link is `tx>rx`. Everything must sit on one
   2.4 GHz channel: the nodes listen only to it.
2. **Motion, not shape.** The still shape of the channel drifts (a night changes it as much as a person). Three numbers
   a link: the bend over 0.4 s (one wave of a hand), motion over 1.5 s and 3 s.
3. **The zero** (`rooms.Quiet`, `quiet.json`): every night 3-5 o'clock the hub keeps each link's median, spread and how
   far it goes by itself (the 99th percentile); nobody leaves home for it, the cat and the birds are in it. Till the
   first night - by the calm side of the last hour. A node or router marked moved (⇄) loses its links' zero.
   `GET /zero`: each link's zero, how far off it is now, which rooms it sees.
4. **Rooms: a rule, nothing taught** (the user, 2026-12-01: the taught network was of no use). A link sees the rooms its
   line lies in, its ends most; for every set of rooms that may move, links off their zero speak for it and silent
   ones against. So several rooms at once, and a long link through three rooms lights the one whose own links move.
   On the 36 old points, no teaching: the kids' room and the corridor lit most of the time, hall ~ half, study 40 %,
   bathroom never (the node layout of then; nobody knows who else walked). A room no link sees well is «рядом нет линий».
   One link alone lights no room; a lone burst's figure fades in 4 s, each second of motion adds 5 (45 at most).
   «I move here, it shows there»: `GET /trail` keeps the last ten minutes.
5. **The point in the room**: the 15 most alike moments of the points taught in that room, by its own links only, vote; the
   figure walks there on the free floor (`floor.py`). No points - it stands at the room's marker. Crossings of the lines
   were tried: 1.72 m off against 1.83 m of the room's middle - reflections are stronger than the straight line.
6. **The figure** appears at once and fades to nothing in 45 s; 15 s if an empty room lights up right after.

## On / off (2026-12-05)

«Датчики» has a mode list (`POST /switch {"mode"}`, kept in `DATA/switch.json`): **всегда** (on), **когда дома никого**
(away: on only while none of the family's introduced phones is at home, checked every 10 s; never off under a recording or
teaching), **выключены** (off). Off: the hub drops the nodes'
datagrams, pings no plugs or routers, keeps no rooms; the nodes (firmware v9) hear it in their hello within 10 s and stop
their ESP-NOW beacons and measurements (CSI off) - measured: 150 packets in 5 s -> 1, the service's CPU 23 % -> 0.
Recording and teaching are refused while off. The phones and the network journal go on. Back on, every link finds its
floor again (600 frames, ~15 s); the night zero is kept. Away trusts the phones: a phone asleep and not answering
counts as gone (phones.py GONE), so a family member at home with a silent phone does not keep it off.

CPU (py-spy, 2026-12-05): `room_watch` was ~70 % of the service - every link's numbers ten times a second, built from a
deque of shapes and group means in Python. A numpy ring (`Live.recent`) and `np.add.reduceat` give the same numbers
(2e-7) at 0.6 ms a link instead of 1.35; the service 23 % -> 19 % of a core with three nodes.

## A heart-rate strap on a node (firmware v10, 2026-12-21)

`hr.py`. A node named in `DATA/hr/conf.json` {"nodes": [..], "mac": ""} (POST `/hr/conf`) starts BLE (NimBLE) and holds a
heart-rate strap (standard service 0x180D): scans 3 s in 20 while none is held, the first strap held is kept in "mac" and
no other is connected after that. Every notification (bpm, RR intervals in 1/1024 s, contact) goes to the hub as an
`EVH1` datagram, whatever the sensing switch says; the hub writes `DATA/hr/<day>.jsonl`. Several nodes may hold it (a
strap takes 2-3 connections): one writes at a time. `GET /hr/page`: the night - the strap's bpm, a dot a beat, a strip of
beats with their intervals, the long ones (~2x the neighbours = a beat the strap missed, not a pause), low minutes.
No waveform comes over BLE: a rhythm, not an ECG. Nodes without it never start BLE.

BLE and Wi-Fi share one radio, and with both on the Wi-Fi must use modem sleep (the coexistence library aborts
otherwise: v10-v11 looped on a node) - the strap's node switches to it, which costs its CSI: what is left is to be
measured with sensing on. Taken off the list, the node restarts without BLE. `/nodes` "rst" = esp_reset_reason(). A new firmware goes to one node first: `deploy/wifi-sense-fw.sh --node N` ("fw_try" in sense.json).

## Teaching (the tablet page `http://<hub>:8908/teach`)

Stand on a point, tap it on the plan, move until the ring is full (12 s of motion by the near links, 60 s at most).
4-6 points a room, 1.5-2 m apart, a second round on another day. Two beeps = kept; the model is re-made by itself 12 s
after the last point - only the point in the room, rooms are not taught. A point is not taken when a link 3.5 m away
moves more than the near ones a third of the time («ходит кто-то ещё»). Nodes silent for 5 min are not asked for. «Ходят другие»: somebody else walks, only the room's own node is used. A point needs the nodes
within 6.5 m to be heard; a red point was recorded without one and is not taught. «Где я?» shows what is seen now.

On «Датчики»: move the markers of nodes / routers / plugs on the plan («править план»); **⇄** at a node = it was moved,
its links' zeros and older recordings are dropped; nodes silent for 5 min are not drawn; the Wi-Fi button assigns the node's network.

## Traps (each cost an evening of 2026-11-29)

- **A silent node counted as quiet**: a bedroom taught while a node was off made «that node is off» = the bedroom.
- **A rule of one link a room** fails where links cross: two rooms with a router between them answer to each other.
- **A room never taught gives its motion to its neighbours**; one point in a room = the figure never moves.
- **Back-projection on the plan** (sum of the links' ellipses) pulls everybody to the room's middle - not used.
- **A recording read while being written** was remembered as «no point» - files appear whole now.
- Probes of ours took the recorder while the user was teaching - they give way now. Never deploy `wifi-sense` while
  `/teach` is not idle.
- **Airtime**: 2.4 GHz at 20 MHz, not 40 (ping to a node 24 -> 9 ms, worst 206 -> 54). Pinging ten plugs at once doubled
  the latency: each has its own rate (`"<ip>@<rate>"` in `sense.json`).
- Router's Wi-Fi restart: firmware v8 is back in a minute (v7: 5). An extender can hang while powered.
- A phone introduced behind a repeater has the repeater's MAC; on the router itself its own - both are kept.
- Sleeping iPhones answer ARP, not ping. A private Wi-Fi address must be «Fixed», not «Rotating».

## Files

| file | what |
|---|---|
| `sense.py` | the hub service: receiver, pinger, nodes, networks, plan, recordings, `/position`, `/teach*` |
| `rooms.py` | features, the zero, the rooms' rule, the point, the figure's life |
| `floor.py` | the free floor: cells, walking distance, the way |
| `phones.py` | the family's phones at home; `/phone` - the page a phone says whose it is |
| `position.py` | loads recordings; the old camera-taught model of the still shape (not used by the rooms) |
| `esp32/` | firmware (platformio envs per board), `VERSION` up + `deploy/wifi-sense-fw.sh` = update by air |
| hub `~/eva-data/wifi-sense/` | `sense.json` (transmitters, pings), `nodes.json`, `plan.json`, `quiet.json`, `phones.json`, `flat/home.json`, `*.npz` recordings (`old/` = deleted points) |

Recordings: `pt_` a tablet point, `pm_` the same with others walking, `at_` a walk of a place (or by a voice route),
`mix_` a place taught by its own node only, `probe_` ours, never taught.

Numbers of transmitters: 1-5 and 10-31 nodes (20-29 are kept for plugs), 6-9 routers. The firmware takes ids below 32.

## Quality, as measured

See the rule above; live on 2026-12-01 with four nodes: quiet stays quiet, a man in the study lit seven links of its node
and only the study. Nothing is checked with the night zero yet. All the teaching before is in `old/reset-1201`.

## Next

- New nodes with an external antenna (ESP32-S3); port the firmware to S3, one more env. The ESP-NOW rate down to 20/s
  when there are more than five nodes. Teach the home anew after they stand.
- A node for rooms no link crosses (measure: links closer than 1.5 m to the point).
- See what the night zero gives (`/zero`: top), a node for the rooms that are blind.
- Walking between rooms through doors when it is clear who left; who is who (voice / faces / phones); scenarios from
  room motion (listeners, watchers).
- Phones in rooms: BLE (a paired key) - try on one node first, BLE and Wi-Fi share the radio.
- A journal of the Wi-Fi itself (which router or node went and came back).

## The home network's journal (`netwatch.py`, 2026-11-30)

The provider's router hangs and keeps no log. Every 5 s the hub (wired to it) pings the router, the internet, DNS and
the watched devices (`sense.json` "watch" {"name": "ip"}, else the pinged ones and the nodes); `DATA/netlog.jsonl` gets
down / up (with how long) and the router «slow» over the cable (> 150 ms; it answered in 500 ms while choking).
`GET /net` (admin `/api/sense/net`). 1.1.1.1 is answered by the router itself - not an internet check.

# Wi-Fi sensing: where people move, without cameras

State of 2026-11-29. Code: `services/wifi-sense` (hub service + firmware), `services/admin` (page «Датчики», the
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
2. **Motion, not shape.** The still shape of the channel drifts (a night changes it as much as a person); a model of it
   put a man of one room into another. Used are three numbers a link, each against its own quiet: the bend over 0.4 s
   (one wave of a hand), motion over 1.5 s and 3 s (`rooms.py`).
3. **Rooms.** A small network (numpy, 5 x 12 hidden, ~40 s to teach) over all the links, taught on mixtures of the
   recordings (any rooms together). A link that is not heard is **unknown, not quiet** - see the traps.
4. **One moving moment** goes where the 25 nearest taught moments were (half of each place's word; the network is the other half). Points are taught as the room of the plan they stand in (a kitchen spot in the hall is the hall).
5. **The point in the room.** The 15 most alike moments of the taught points vote; the figure stands at their middle
   measured along the free floor and walks there around the cupboards (`floor.py`, from the home's model).
6. **The figure** appears at once and fades to nothing in 45 s; 15 s if an empty room lights up right after.

## Teaching (the tablet page `http://<hub>:8908/teach`)

Stand on a point, tap it on the plan, move until the ring is full (12 s of motion by the near links, 60 s at most).
4-6 points a room, 1.5-2 m apart, a second round on another day. Two beeps = kept; the model is re-made by itself 12 s
after the last point. «Ходят другие»: somebody else walks, only the room's own node is used. A point needs the nodes
within 6.5 m to be heard; a red point was recorded without one and is not taught. «Где я?» shows what is seen now.

On «Датчики»: move the markers of nodes / routers / plugs on the plan («править план»); **⇄** at a node = it was moved,
its links of older recordings are dropped; the Wi-Fi button assigns the node's network.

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
| `rooms.py` | features, the network, the point, the figure's life |
| `floor.py` | the free floor: cells, walking distance, the way |
| `phones.py` | the family's phones at home; `/phone` - the page a phone says whose it is |
| `position.py` | loads recordings; the old camera-taught model of the still shape (not used by the rooms) |
| `esp32/` | firmware (platformio envs per board), `VERSION` up + `deploy/wifi-sense-fw.sh` = update by air |
| hub `~/eva-data/wifi-sense/` | `sense.json` (transmitters, pings), `nodes.json`, `plan.json`, `rooms.json`, `phones.json`, `flat/home.json`, `*.npz` recordings (`old/` = deleted points) |

Recordings: `pt_` a tablet point, `pm_` the same with others walking, `at_` a walk of a place (or by a voice route),
`mix_` a place taught by its own node only, `probe_` ours, never taught.

Numbers of transmitters: 1-5 and 10-31 nodes (20-29 are kept for plugs), 6-9 routers. The firmware takes ids below 32.

## Quality, as measured

Leaving one recording out of the teaching: a neighbouring room is named in a few per cent of the windows, a man sitting
quietly is seen about a third to a half of the time. The point: 0.4-1.1 m within the same recording; other days are not
measured. Nothing is checked against an empty home - that recording is still to be made (label `empty*`).

## Next

- New nodes with an external antenna (ESP32-S3); port the firmware to S3, one more env. The ESP-NOW rate down to 20/s
  when there are more than five nodes. Teach the home anew after they stand.
- A node for rooms no link crosses (measure: links closer than 1.5 m to the point).
- The empty-home recording, a second round of points, the overnight check.
- Walking between rooms through doors when it is clear who left; who is who (voice / faces / phones); scenarios from
  room motion (listeners, watchers).
- Phones in rooms: BLE (a paired key) - try on one node first, BLE and Wi-Fi share the radio.
- A journal of the Wi-Fi itself (which router or node went and came back).

## The home network's journal (`netwatch.py`, 2026-11-30)

The provider's router hangs and keeps no log. Every 5 s the hub (wired to it) pings the router, the internet, DNS and
the watched devices (`sense.json` "watch" {"name": "ip"}, else the pinged ones and the nodes); `DATA/netlog.jsonl` gets
down / up (with how long) and the router «slow» over the cable (> 150 ms; it answered in 500 ms while choking).
`GET /net` (admin `/api/sense/net`). 1.1.1.1 is answered by the router itself - not an internet check.

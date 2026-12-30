# Eva - working on this repo (bootstrap)

Read this first. The household-specific half (hosts, keys, paths on the hub, the DB, the
live state) is in **`CLAUDE.local.md`** next to it - not in git, read it too.

Eva is a home voice assistant. A rooted Yandex Station 1 on our own Debian is the **body**
(mics, speaker, HDMI screen, LED ring, keys); everything that decides or computes runs on
the **hub** (a Linux server with a GPU, docker): the ear, STT, voices, emotions, the brain
(dialog, Claude, skills, Telegram), the router, music, print, the admin page.

## The repo is PUBLIC (github.com/shn-moto/eva)

- Only universal code goes into git. Never commit family names, the address, health, money,
  secrets, voice recordings, device images. Comments and examples use made-up names
  (Иван, Маша, Лиза, Соня, Ольга).
- Household data lives in the private profile (`eva/`, gitignored; format in `eva.example/`):
  `profile.json` (household, speech, services, `tuning.*`), `BOOTSTRAP.md` / `LEGEND.md` /
  `PRIVATE.md` (persona), `names.json`. No hard-coding: a threshold or a name goes to the
  profile, read by `profile.tune(key, default)` / `profile.service(name)`; env `EVA_<KEY>` wins.
- Before every commit: `git diff --cached` scanned for real names and secrets.

## Conventions

- Code, comments, identifiers, logs, commit messages: **English**. Talk to the user: Russian.
- Commits: short message, author `shn-moto <shn-moto@users.noreply.github.com>` (repo-local
  config, already set), **no Co-Authored-By / AI trailer**. Work on `main`.
- Comments say *why* and carry the date and the incident that taught it
  (`(2026-11-26: the TV's cartoon got through)`) - keep that style, it is the project's memory.

## Standing permission: finish the job end to end

The user wants a change done, not discussed: when a task is finished and checked, **commit,
push to origin/main and deploy the affected services without asking** - that is routine here.
Still ask before: deleting data on the hub or the Station, schema changes to shared databases,
touching the other home projects' containers (photolib, finances, power, trading...), anything
that spends money (paid APIs beyond a normal test), and flashing / rebooting the Station's OS.

## Where things run

| part | source | runs as | deploy |
|---|---|---|---|
| brain (dialog, chat, skills, LLM, TTS, listeners) | `app/` (`brain.Dockerfile`) | `eva-brain` on the hub, host net, :8081 | `deploy/linux.sh brain` |
| ear + STT + voices + places | `services/stt` (`hear.py`, `ear_stream.py`, `voices.py`; GigaAM v4 encoder on the GPU, v3 on the CPU as the fallback: `giga_gpu.py`) | `newalisa-stt` :8901, raw mic stream :8912 | `deploy/linux.sh stt` |
| sound events + speech emotion (PANNs, GigaAM-Emo) | `services/voice-events` | `eva-voice-events` :8911 | `deploy/linux.sh voice-events` |
| admin page (journal, voices, places, calendar, listeners; `/read` - phrases read aloud from a phone for the recogniser's training, she stays out of it: `reading.py`, lists in `stt-keep/read/`) | `services/admin` | `eva-admin` :8908 | `deploy/linux.sh admin` |
| eyes: cameras, motion, faces (YuNet CPU, named by photolib `/search/face`), `eye_events`/`eye_faces` | `services/eyes` (cameras: `~/eva-data/eyes/eyes.json`, admin «Глаза»; a Xiaomi camera's own controls - turn, sleep, night, light - by local miIO: `miio_cam.py`, tokens in `~/eva-data/eyes/xiaomi-devices.json`) | `eva-eyes` :8913 | `deploy/linux.sh eyes` |
| RTMP receiver for cameras that push (GoPro live) -> RTSP for the eyes | no source, prebuilt mediamtx | `eva-rtmp` :1935 RTMP, :8555 RTSP (host net) | `deploy/linux.sh rtmp` |
| GoPro kept live over Bluetooth (Open GoPro SDK): starts / restarts its RTMP live stream, follows the eyes' camera switch | `services/gopro` (`~/eva-data/gopro.env`: GOPRO_WIFI_SSID) | `eva-gopro` :8914 /health (host net, D-Bus, apparmor unconfined) | `deploy/linux.sh gopro` |
| extra speakers (a Raspberry Pi: plays sentences, no mic; the robot vacuum too, kind `vacuum`, in its own voice through Locate: `app/core/vacvoice.py`): `say_at_home` `where`, listeners' / scenarios' «Где сказать» | `services/speaker`, the brain's side `app/core/speakers.py` (`speakers.json`, admin «Динамики») | systemd `eva-speaker` :8086 on that box | `deploy/speaker.sh <ssh host> [alsa device]` |
| Wi-Fi sensing: ESP32 nodes on the home Wi-Fi measure the channel to each other, the routers and the smart plugs; in which rooms somebody moves and roughly where; the family's phones at home. **Read `docs/WIFI-SENSE.md` before touching it** | `services/wifi-sense` (`sense.py`, `rooms.py`, `floor.py`, `phones.py`; firmware `esp32/`, by cable once, then by air: raise VERSION, `deploy/wifi-sense-fw.sh`) | `eva-wifi-sense` :8915, UDP :8916 (host net; `~/eva-data/wifi-sense`), admin «Датчики», the tablet page `:8908/teach` | `deploy/linux.sh wifi-sense` (never while `/teach` is not idle) |
| music, media library, films on a DLNA TV (a TV's own remote by its profile: `services/music/renderers/`), the TV's YouTube app started by DIAL (`/dlna/youtube`; what to play and the family's linked accounts: `app/core/youtube.py`) | `services/music` | `newalisa-music` :8904 | `deploy/linux.sh music` |
| where the family is outside the mobile network: a Meshtastic board (on the hub's USB, or on Wi-Fi: `MESH_HOST`) hears their boards (the family's encrypted channel) -> `mesh.db`; commands from that channel (`@ivan>sos`, `sos test`, `ok`; `@eva>say(1)>text` aloud, `@eva>tg>Маша>text` to her Telegram: `app/core/meshmsg.py`) - `app/core/sos.py` in the Telegram process, who is told: profile `mesh.sos`, answers go back by `mesh/out`; «где Иван» by rules (`app/core/mesh.py`): aloud - the place in words from the offline `places.db` (OSM, `services/mesh/places/build.sh`) + a map on the TV (`app/core/meshmap.py`), in Telegram - a button to the household's own web map (profile `mesh.map_url`, a signed link, `WHERE_LINK_SECRET`), without one its live location (`app/telegram.py`). No geocoder or tile server on the net | `services/mesh` (`~/eva-data/mesh.env`: OUR_NODES; names: profile `mesh`) | `eva-mesh`, no network at all | `deploy/linux.sh mesh` |
| names of the home's devices: `<name>.lan` = the address its MAC has now (the router's reservations are full); for the hub and its containers only. **A new address in a config: write the name, not the IP** | `services/names` | `eva-names` :53 on 127.0.0.1 and 172.17.0.1; the list `~/eva-data/names/names.json` | `deploy/linux.sh names` |
| print + office->PDF | `services/print` | `eva-print` :8909 (host net, CUPS) | `deploy/linux.sh print` |
| local router (Qwen3-4B, llama.cpp CUDA) | no source, a prebuilt image | `eva-router` :8906 | `deploy/linux.sh router` |
| GPU arbiter (router off while photolib indexes) | `services/gpu-arbiter` | `eva-gpu-arbiter` :8907 | `deploy/linux.sh gpu-arbiter` |
| body: raw capture, playback, screen, LED, keys | `app/ear.py`, `app/body.py`, `ui/spike/`, `os/rootfs/files` | systemd `eva-ear`, `eva-body` (:8085), `eva-ui` (+ `eva-hdmi`: runs only with a TV on HDMI - "connected" also while it sleeps; the slideshow follows the TV on the network: `core/tv.py`), `eva-ui-http` on the Station | `deploy/station.sh` |

The flow: Station `eva-ear` streams raw capture -> hub `ear_stream.py` (AEC3, Silero VAD, cut)
-> `hear.py` (STT, direction, who, splits, sound verdict; emotion 1-2 s later) -> event stream
`/hear/events` -> brain `core/hub_ear.py` -> `dialog.on_phrase` -> router -> local action or Claude.
Every logged phrase also goes to `core/listeners.py`. The eyes' events (`services/eyes` `/events`) go to
`core/watchers.py` (camera scenarios, the same actions as the listeners).
`{name}` in a scenario's / a listener's text = a random phrase of that set (`core/phrases.py`, `phrases.json`, admin «Фразы»), no Claude.
The board game Имаджинариум (`core/imaginarium.py`): fixed commands by rules before the router, any voice; a move is one Opus call
with the game's own prompt and a camera frame (~$0.025, the switch «платный API» holds), its own screen on the TV. «загадано X» looks at her hand (a card to add), «угадывай» at the table, «объясни свою карту» finds her card on the table - her hand is never shown; the table's camera may be a phone in a hand: «угадывай» takes a burst of fresh shots (~1 s; she says «угу» - the phone may go down), then the round's answers («почему?», «почему не вторая?», her card) come from that shot, never from the camera; while a game is on (`imaginarium.on()`) she does only its commands and only by name - no talk window, router, Claude or listeners (user, 2026-12-12); its page is the TV's home page until «Ева, выходим из игры», the game survives a restart (`imaginarium-game.json`); «угадали двое» / «никто не угадал» (rules, no Claude) goes into the game's diary and moves the next riddle; cameras: admin «Имаджинариум» (`imaginarium.json`; the first one is written from profile tuning `imaginarium.*_camera`).
Telegram -> `brain.py /chat` -> `core/commands.py` first (`@1 text`, `@Name?`, the bot's menu: rules, no Claude;
`commands.json`, admin «Команды»; `(5:00)@V зал -> @1 готово` - at a time / one after another: `core/cmdplan.py`), then the router for a standard command in plain words (`core/simple.py`:
wake the PC, weather, alarm, reminder, timer, indexing, the day's calendar, electricity, YouTube on the TV - the voice uses the same), then `chat.py` (Claude).
The router off (photolib's indexing has the GPU): Telegram's `@` commands go on by rules, the times too (`simple.time_by_rules`), and plain words to the vacuum (`vacuum.by_rules`; aloud too, by her name only); the rest waits.
The vacuum from the admin's plan («Пылесос», mode «убирать щелчком»): a click in an own area / place - only it, else the whole room, after a question.
«За руль» there drives it by hand (app/core/vacdrive.py): the view from the robot on the plan, its live lidar (PLAYER_fprintf.log, 5 scans/s) over it; page silent 0.6 s - it stops, 60 s - home; the brain's `busy` holds a deploy meanwhile. «Вид из робота» - the same picture while it cleans, nothing sent to it. `/drive` on the admin's port - the same as a phone's game screen.
Every start from the dock is preceded by vacrescue.wake(): manual control on the dock without a move, its place compared with the dock's, off - reboot and again; `HOLD` / busy meanwhile. Any way home from the corner's side goes round it: vacdock.round_corner() (GoTo the open place, then home). With his sound off he logs no phrases: read him through vacrescue._said(), never DoSpeaker alone.

## The ear now (2026-11-27) - read before touching it

Reasons and measurements: `docs/EAR-AUDIT-2026-11-26.md` (the end). In short:
- Gain: the mics' PGA **30 dB on the chips** (`os/rootfs/.../station-mics-init.sh`) and
  `MIC_GAIN` **10** on the hub. Measured, not guessed: her echo peaks ~-6 dBFS at the usual volume,
  the ADC's noise meets the mics' at ~31 dB, speech lands near -26 dBFS. 20 dB x32 hissed (WebRTC
  APM gets the ADC-level samples). Judge a change by ear, not by a raw-mic SNR.
- `ear_stream.py`: high-pass -> WebRTC APM (livekit: AEC3 + NS, AGC off) -> Silero -> the cut.
  The reference to AEC3 is **zeroed while the speaker is silent** (`ear.ref_gate`): the tap's own
  noise made AEC3 eat the room's speech (deaf ear, 2026-11-26 21:00).
- Places (admin «Места», `stt-keep/admin-settings.json`): a logical mode per place (mute / only
  from there; a hole up to 15 degrees between two muted places is muted too, 2026-12-27) - drops phrases,
  teaches nothing, her name by a family voice always passes; and the
  **sound null** (`ear_null.py`, per-place checkbox + master switch, off by default) - useful only
  for a direct sound in the room (the TV) under simultaneous speech; rooms behind doors are not
  directional and it colours the voice.
- **The mic board's capture can start one TDM slot off** (Station boot 2026-12-02 21:24, also 11-26):
  mics permuted, two "mics" = silent taps, reference silent - directions flip 180°, one reader's phrases
  cut by "direction", five days blamed on the GPU STT. `ear_stream.SlotGuard` re-frames it by itself
  (`slots:` in the stt log); places marked and the null made in such a period are wrong - re-mark them.
- **«Ева», pause, request** (2026-12-10): a short head + 0.35 s of silence is read at once (`ear_stream._call`,
  raw mics too); her name alone -> `name` event `call` -> the brain lights the ring (`dialog.called_by_ear`) and
  the phrase waits up to 5 s for the request. hear.py reads the raw mics' head when the canceller's text has no
  name (`raw_name`); pieces dropped before STT go to `stt-log/<day>/dropped.jsonl`.
- **Who speaks when** (2026-12-15): pyannote segmentation-3.0 alone (ONNX, `/models/seg`, CPU ~65 ms beside the STT,
  `stt_server.speaker_turns`) cuts a phrase where the voice changes (`seg_cuts`: words on each side; not believed when
  both parts are one family voice) - the CAM++ windows are only the fallback. The voice print is the asking voice's
  stretches only (`hear.voice_spans`: the one at her name, else at the first word). pyannote's whole pipeline loses the
  second voice of short phrases (its clustering drops < 2 s per 10 s window). Bench: `~/diar-bench` on the hub.
  It hears a man against a woman, NOT the women and children of the family against each other (2-10 % at 5 % false).
- **Who speaks: a second look** (2026-12-30, `voices.py` `_signed`): a phrase the plain rule leaves unsigned is signed when the
  whitened prints confirm the nearest voice; only for the voices in `EVA_VOICES_EYE_FOR` (hub `~/eva-data/admin.env`), each put
  there after a check on whole days of the ear, not on the corrected clips alone (they are clean and hide its mistakes).
- **How low a voice goes** (2026-12-30, `services/stt/pitch.py`): a voice is not signed on a phrase lower than its corrected
  phrases ever were (a video's narrator was signed as one of the women 53 times of 61); no upper limit - people shout.
  She learns a print only when the enrolled and corrected ones alone say the same name (`AUTO_OWN_LEAD`).
- **A voice to ignore** (2026-12-30, `voices.py` `ignore`): «-» as the speaker on the admin page - a phrase like that voice
  (>= .73, .10 nearer to it than to any vouched family print) is nobody's; naming the phrase takes the mark back.
- **One person or several** (2026-12-30, `services/stt/purity.py`): every logged phrase read beside the ear by the family's
  prints, whitened; results in `<log>/<day>/mix.jsonl`. The journal's people list and the teaching take clean ones only.
- Voice prints: re-make the correction prints after any change of the chain
  (`tools/reprint_voices.py`); enroll / auto / cluster prints have no clip link.

## Deploy - only from git

```
git push origin main
deploy/linux.sh <service>        # git archive of origin/main -> image <name>:<sha> -> container recreated, health waited
deploy/station.sh --diff          # what would change on the Station
deploy/station.sh                 # app/ + ui/spike + rootfs files -> /opt/eva, affected units restarted
```

- The scripts refuse a commit that is not on origin. They read hosts and keys from
  `deploy/local.env` (gitignored; `local.env.example`). Run them from Git Bash in the repo root.
- **Never `docker cp`** code into a container or edit `/app` there: lost on the next recreate
  (the speaker split was, 2026-11-23).
- Deploy every service whose source changed; a change crossing services (a new event from the
  ear to the brain) needs all of them - **brain last**. `deploy/linux.sh brain` waits until she
  is not mid-answer (`/health` busy=false) - never bypass that.
- A deployed commit is recorded in `~/eva-src/<svc>/DEPLOYED` on the hub, `/opt/eva/DEPLOYED`
  on the Station; the image tag is the short sha (`docker ps` shows it).

After a deploy, check (commands in `CLAUDE.local.md`): the containers are up at the new sha;
the brain's log has `hub ear: connected` and no traceback; then the feature itself in the
service log or `eva_log`. Say plainly what could not be checked live (e.g. no speech yet).

## Traps of 2026-11-28 (each cost an evening)

- **IPv6 loses connections** at home (3 of 25 to Telegram): urllib waits its whole timeout on the dead
  address. `core/util.py` puts IPv4 first for every brain process; a new service that calls out needs the same.
- **A new admin route**: check its path is free (`/api/speakers` was the voices' list - the first one wins,
  silently); a helper put between `@app.get` and its function takes the decorator.
- **Files edited on the admin page** are saved with a `rev` check where a stale page can overwrite
  (`eyes.json`); the same page saves again only after the new rev.
- **A deploy of the brain cuts a dialog in Telegram**: `/health` busy does not see a menu command waiting
  for its text (kept on disk since). Do not deploy while the user is trying the feature out.
  /health busy also covers Eva driving the vacuum out of a slip or rebooting it with its map (2026-12-07: an escape cut halfway).
- **Extra speakers**: one that mutes itself when quiet wakes only on an audible sound (`lead_ms`, knock-knock);
  each has its own clock - the offset is measured, never assumed. Synced music needs Snapcast (not done).
- **Memory of the hub**: cap every cache (`--cache-ram`), one thread per model, `MALLOC_ARENA_MAX=2`.

## Checking without the hub

- Python: `python -m py_compile <files>`; logic of a module: a scratch script that imports it
  from `app/` with stubbed side effects (`core.listeners` with `_act` replaced worked well).
- Admin page: open `services/admin/index.html` in the browser pane and drive it with JS on
  stubbed data (no backend there; `api()` calls fail, set `S.rows` / `LS.items` and render).
- The ear did not hear something: `POST :8901/hear/box` on the hub right after it writes the last
  minute as the ear processed it (mic, reference, AEC3 output, VAD, flags) to `stt-log/ear-box/`;
  per-second energies of input vs output show which stage ate the voice (2026-11-26: AEC3).
  The ear's minute line (`ear: level: ...` in the stt container log) has speech chunks, VAD max,
  mic peak, AEC out/in and ADC clipping while the speaker plays.
- Audio quality is judged by ear: render A/B wavs and let the user listen - a metric on the raw
  mics missed the APM-level hiss that the 30 dB PGA removed (2026-11-26).
- Voice prints after a change of the ear chain: `tools/reprint_voices.py` (inside the stt
  container) re-makes the correction prints from their raw mics, with a leave-one-out check.
- Logs of everything (Station units and hub containers): table `eva_log` in Postgres
  `assistant_memory` (`unit`, `ts`, `msg`). Listener firings are lines `listener <id>: ...`.

## Rules the user set (firm - do not "improve" around them)

- **Station = hardware only.** No DSP there at all (not even AEC/VAD): raw samples go to the
  hub. Never stop a move halfway; after one, audit the Station for anything non-physical.
- **Reaction time is top priority** (phrase end -> first sound, logged as `latency:`).
- **Not said to her - only the listeners work** (2026-12-12): no name, no «Ева» + pause, no talk going on (nor the
  library's tiles she has just opened) -> the router is not even asked (`dialog.on_phrase`). A name lost by the ear is
  mended in the ear; a workaround made before the cause was found is taken out once it is (her look changed without
  the name since 12-10: room talk made her say «Аниме лицо»).
- **A command understood = her attention off at once** (user, 2026-12-24; `dialog.close_talk`): no window after it, in both
  modes. The window (10 s) stays only after Claude's answers - the talk of the smart mode - and after her own question;
  with the paid API off there is no talk at all, commands are short and named. The library's tiles keep their own minute.
- **Over music only her name interrupts**: no unnamed commands, no router exception, no ducking.
- **The switch «платный API» has one way past it** (2026-11-29): `@# text` in Telegram, «Ева, будь умницей, …» aloud - that turn and the same talk going on
  (`cost.forced`; aloud 10 s by the same person, 5 min in Telegram), no router for the asked phrase, the daily limit still holds.
  Nothing else may pass the switch. The switch itself turns by voice (todo 4, 2026-12-04): «Ева, пожалуйста, будь умничкой»
  alone - on (an adult family voice, never a guessed one), «Ева, отдыхай» - off (`dialog.paid_switch`, `cost.set_paid`).
- **Music on / off without a word**: no spoken «Включаю …» / «Выключила» (router, Claude, listeners) -
  the player on the TV shows it and every confirmation is a paid TTS call (2026-11-26).
- **The LED ring and the TV's attention bar light only on her own decisions**: called / held by the
  brain, thinking, speaking, the volume ring. Never on what the ear reports (a voice began, any
  phrase with an open end - the TV's too); those carry `source: "ear"` and stay text on the screen.
- **Every prefix token is paid on each cold cache write** (2026-11-27: 69k tokens = $0.28,
  a $25 month limit hit). Rules, skill prompts and tool descriptions are in English (~25%
  fewer tokens; `core/prompt.py` LANGUAGE keeps her Russian), the persona files stay Russian;
  a skill prompt never restates its tools' descriptions; the cache warm runs only after
  today's first voice turn (`llm.warm_due`). Measure a prompt change with `count_tokens`.
- **Local resources never touch the paid API** (user, 2026-11-27): the media library (browse, open,
  play, the film's pause/stop) runs only through the local router (`dialog.local`, `app/library.py`);
  Claude has no tool for it. A phrase a music listener takes by its words does not go to the dialog
  (`listeners.claims`).
- **Model tiers: router -> Sonnet -> Opus.** Every new tool gets a tier in the same change: a
  router intent (`core/router.py` INTENTS + examples) or `LIGHT_TOOLS`; heavy only if its result
  needs weighing. Printing never reaches Opus. A prompt change costs a cache write - batch them.
- **Actions need evidence in history**: any path that acts without Claude (router, scheduler,
  listener, relay) writes a real tool_use + tool_result into `dialog.history`, else she redoes
  it (double print, 2026-11-26). Side-effect tools get an idempotency guard.
- **Tools are generic, not scripted**: give read access (SQL read-only role, the whole API)
  and let the model reason; writes to the smart home are forbidden. **One exception** (user, 2026-12-06):
  the robot vacuum (`core/vacuum.py`, Valetudo) - start / pause / stop / home / locate on a direct command
  (voice, Telegram, Claude's tool) or a scenario. Nothing else in the house is driven.
- **The admin page saves on each change** (user, 2026-12-10 for the eyes, 2026-12-11 for every view): no common
  «Сохранить» button; a field, a drag, a bin saves at once (chained, rev-checked where the file has a rev); a new row
  that is not whole yet waits on the page with a note. A new view follows the same rule.
- **Admin corrections are enrollment**: a speaker fixed on the admin page trains the voice
  base automatically; never ask a child to enroll by voice.
- Before writing audio/ML code ourselves, look for a ready-made part first.
- **Nothing on the Station may hang or fail for a normal state** (no TV, no network yet, music
  playing): skip quietly (`ExecCondition`), wait with a bound, never `TimeoutStartSec=infinity`.
  Fix units in `os/rootfs/files` and ship by `deploy/station.sh` - never a drop-in only on the device.

## Docs

`docs/ARCHITECTURE.md` (core + skills + presentations), `docs/BRAIN-PLAN.md` (brain on the hub),
`docs/EAR-PLAN.md`, `docs/EAR-AUDIT-2026-11-26.md`, `docs/EMOTION-PLAN.md`, `docs/WIFI-SENSE.md`, `docs/BACKLOG.md`,
`todo.txt` (the user's own list, Russian). `os/README.md`: the Station's boot chain and
partitions. `README.md`: overview and how the Station was rooted. Each skill: `app/skills/<name>/`.
Module docstrings are the reference for their file formats (e.g. `core/listeners.py`).

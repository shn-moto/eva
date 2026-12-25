#!/usr/bin/env bash
# Deploy Eva's services on shn-linux from git - a commit that is on origin.
# Run from Git Bash in the repo root:
#
#   deploy/linux.sh stt|music|router|gpu-arbiter|admin|print|eyes|brain [ref]      # default origin/main
#
# The source of the service is taken from the commit (git archive), built into
# an image tagged with the commit, and the container is recreated with the run
# settings below. Never `docker cp` code into a container: it is lost on the
# next recreate (the speaker split was, 2026-11-23).
# Models and data stay on the server (bind mounts), not in git.
set -euo pipefail

# hosts and keys: deploy/local.env (not in git, see local.env.example)
[ -f deploy/local.env ] && { set -a; . deploy/local.env; set +a; }
HOST=${HOST:?set HOST in deploy/local.env}
HUB_KEY=${HUB_KEY:?set HUB_KEY in deploy/local.env}
HUB_KEY=${HUB_KEY/#\~/$HOME}
SSH=(ssh -i "$HUB_KEY" -o ConnectTimeout=10 "$HOST")

svc=${1:?service: stt | music | router | gpu-arbiter | admin | print | eyes | rtmp | gopro | wifi-sense | mesh | brain | go2rtc | mqtt | espresense | names}
ref=${2:-origin/main}
git fetch -q origin
sha=$(git rev-parse --verify "$ref^{commit}")
git branch -r --contains "$sha" | grep -q "origin/" || { echo "commit $sha is not on origin - push it first" >&2; exit 1; }
short=$(git rev-parse --short "$sha")

case "$svc" in
stt)
    src=services/stt; image=newalisa-stt; name=newalisa-stt; port=8901
    # ~/eva-data/admin.env: ASSISTANT_PG_DSN - the voice base (services/stt/voices.py)
    # 8912: the Station's raw sound stream (ear_stream.py)
    # --gpus + STT_DEVICE=cuda: GigaAM v4's encoder on the card, ~0.9 GB VRAM (services/stt/giga_gpu.py; GIGAAM_GPU_DIR
    # needs encoder.fp16.onnx + rnnt_head.npz from tools/export_giga_encoder.py), v3 on the CPU (GIGAAM_DIR) if it fails
    run="--gpus all -e STT_DEVICE=cuda -p 8901:8901 -p 8912:8912 --add-host=host.docker.internal:host-gateway --env-file \$HOME/eva-data/admin.env -e STT_ENGINE=gigaam-rnnt -e GIGAAM_DIR=/models/giga3-rnnt -e GIGAAM_GPU_DIR=/models/giga4-rnnt -e STT_THREADS=8 \
-e STT_LOG_DIR=/log -v /etc/localtime:/etc/localtime:ro \
-v \$HOME/newalisa-stt-v3/models:/models:ro -v \$HOME/eva-data/stt-log:/log \
-v \$HOME/eva-data/stt-keep:/keep:ro"
    # /keep: the admin page's settings - the places marked there (the TV: services/stt/hear.py)
    cmd="uvicorn stt_server:app --host 0.0.0.0 --port 8901"
    health=/health ;;
voice-events)
    # what a sound is (docs/EMOTION-PLAN.md): PANNs CNN14 on the CPU, its checkpoint in the cache
    src=services/voice-events; image=eva-voice-events; name=eva-voice-events; port=8911
    run="-p 8911:8911 --memory 4g -e THREADS=4 -v \$HOME/eva-data/bench-cache:/root/.cache:ro"
    cmd=""; health=/health ;;
music)
    src=services/music; image=newalisa-music; name=newalisa-music; port=8904
    # /media: the hub's own audio files (a listener names them /media/<name>); /cache: YouTube tracks
    # played once, as mp3 - YouTube took ~9 s to the first sound (2026-11-27)
    # host net: the media library finds DLNA renderers by SSDP multicast and they fetch films from it;
    # /home, /mnt (read-only): the video and music roots chosen on the admin page «Ресурсы» (2026-11-27)
    run="--network host -v /etc/localtime:/etc/localtime:ro -v /media:/media:ro -v /home:/home:ro -v /mnt:/mnt:ro \
-v \$HOME/eva-data/music-cache:/cache -v \$HOME/eva-data/media:/settings"; cmd=""; health=/health ;;
admin)
    # the admin page: phrases with their sound, logs, search, keep / delete (home network only).
    # ~/eva-data/admin.env (not in git): ASSISTANT_PG_DSN=...
    src=services/admin; image=eva-admin; name=eva-admin; port=8908
    run="-p 8908:8908 --add-host=host.docker.internal:host-gateway --env-file \$HOME/eva-data/admin.env -e STT_LOG_DIR=/log -e KEEP_DIR=/keep \
-e PGTZ=\$(cat /etc/timezone) -v /etc/localtime:/etc/localtime:ro \
-v \$HOME/eva-data/stt-log:/log -v \$HOME/eva-data/stt-keep:/keep -v \$HOME/eva-data/brain/data:/brain -v /media:/media \
-v \$HOME/eva-data/media:/settings -v \$HOME/eva-data/eyes:/eyes"
    # /eyes: the cameras' list (eyes.json) and the eyes' event frames / face crops (services/eyes)
    # /brain: the brain's calendar and listeners, edited on the page (app/core/calendar.py, listeners.py)
    cmd=""; health=/api/days ;;
eyes)
    # the cameras (services/eyes/eyes.py): motion, faces, who by photolib; events into assistant_memory.
    # ~/eva-data/eyes: eyes.json (the cameras, edited on the admin page «Глаза») + event frames and face crops
    src=services/eyes; image=eva-eyes; name=eva-eyes; port=8913
    # 8554-8556/udp: a GoPro's preview comes to the asker over UDP (gopro://, eyes.py Reader._gopro)
    run="-p 8913:8913 -p 8554-8556:8554-8556/udp --add-host=host.docker.internal:host-gateway --dns 172.17.0.1 --dns 192.168.1.1 --env-file \$HOME/eva-data/admin.env --cpus 3 \
-v /etc/localtime:/etc/localtime:ro -v \$HOME/eva-data/eyes:/eyes"
    cmd=""; health=/health ;;
gopro)
    # a GoPro kept live for the eyes over Bluetooth (services/gopro): the host's bluetoothd over D-Bus
    # (AppArmor lets a container onto the system bus only unconfined). ~/eva-data/gopro.env (not in git):
    # GOPRO_WIFI_SSID (+ _PASSWORD for a network new to the camera); it streams to eva-rtmp
    src=services/gopro; image=eva-gopro; name=eva-gopro; port=8914
    run="--network host --security-opt apparmor=unconfined -v /var/run/dbus:/var/run/dbus \
-v /etc/localtime:/etc/localtime:ro -v \$HOME/eva-data/eyes:/eyes:ro --env-file \$HOME/eva-data/gopro.env \
-e GOPRO_RTMP=rtmp://${HOST#*@}:1935/live/gopro"
    cmd=""; health=/health ;;
wifi-sense)
    # Wi-Fi sensing (services/wifi-sense): a node on USB (/dev/serial/by-id, found again after a replug: the
    # whole /dev with a rule for the USB serial majors, not one --device), the recordings, the camera teacher.
    # ~/eva-data/wifi-sense/sense.json: the devices behind the routers to ping. Host net: the eyes on 127.0.0.1
    src=services/wifi-sense; image=eva-wifi-sense; name=eva-wifi-sense; port=8915
    run="--network host --cap-add NET_RAW -v /dev:/dev --device-cgroup-rule 'c 166:* rmw' --device-cgroup-rule 'c 188:* rmw' --cpus 4 --memory 2g -v /etc/localtime:/etc/localtime:ro -v \$HOME/eva-data/wifi-sense:/data"
    cmd=""; health=/health ;;
names)
    # <name>.lan -> the address a device's MAC has now (services/names): for the hub and its containers, not the home.
    # ~/eva-data/names/names.json {mac: name} (not in git). A bridge container asks it with --dns 172.17.0.1
    "${SSH[@]}" 'mkdir -p ~/eva-data/names'
    src=services/names; image=eva-names; name=eva-names; port=53
    run="--init --network host --read-only --tmpfs /tmp --memory 100m --cap-drop ALL --cap-add NET_RAW --cap-add NET_BIND_SERVICE --cap-add SETUID --cap-add SETGID \
--cap-add DAC_OVERRIDE --security-opt no-new-privileges --log-opt max-size=5m --log-opt max-file=2 -v /etc/localtime:/etc/localtime:ro -v \$HOME/eva-data/names:/data"
    cmd=""; check="docker logs eva-names 2>&1 | grep -q '^answering'" ;;
mesh)
    # the home end of the Meshtastic mesh (services/mesh): a board on USB, found again after a replug, or on
    # Wi-Fi: MESH_HOST=<its address>; without it the container has no network at all. Positions go to
    # ~/eva-data/mesh/data, read by the brain. ~/eva-data/mesh.env (not in git): OUR_NODES=!..,!.. MESH_HOST=
    # --init: else the tty becomes the container's terminal and a signal from it kills python (2026-12-24).
    # places.db there is made by services/mesh/places/build.sh
    # out: Eva's answers to commands from the mesh; made here, else docker makes it root's
    "${SSH[@]}" 'mkdir -p ~/eva-data/mesh/out'
    src=services/mesh; image=eva-mesh; name=eva-mesh; port=0
    run="--init --network \$(grep -q ^MESH_HOST=. \$HOME/eva-data/mesh.env && echo bridge || echo none) --memory 200m --cap-drop ALL --security-opt no-new-privileges --user \$(id -u):\$(id -g) \
--group-add \$(getent group dialout | cut -d: -f3) --log-opt max-size=5m --log-opt max-file=2 --env-file \$HOME/eva-data/mesh.env \
-v /etc/localtime:/etc/localtime:ro -v /dev:/dev --device-cgroup-rule 'c 188:* rmw' -v \$HOME/eva-data/mesh/data:/data -v \$HOME/eva-data/mesh/out:/out"
    cmd=""; check="docker logs eva-mesh 2>&1 | grep -q 'waiting for the board'" ;;
print)
    # files sent to Eva in Telegram (kept a week) + printing through the home's CUPS
    # (cups_airprint, host network, its default queue)
    src=services/print; image=eva-print; name=eva-print; port=8909
    run="--network host -e CUPS_SERVER=127.0.0.1:631 -e PHOTOLIB_URL=http://127.0.0.1:8000 -v /etc/localtime:/etc/localtime:ro -v \$HOME/eva-data/print-inbox:/files"
    cmd=""; health=/health ;;
brain)
    # Eva's brain (docs/BRAIN-PLAN.md): app/ in a container, Telegram next to it.
    # Host network: the hub's services on 127.0.0.1, the Station's body on the LAN.
    # ~/eva-data/brain/{data,eva,cache,secrets.env} (not in git): the state that
    # was /var/lib/eva on the Station, the private profile, the TTS cache, secrets.
    src=app; image=eva-brain; name=eva-brain; port=8081; dockerfile=brain.Dockerfile
    STATION=${STATION:?set STATION in deploy/local.env}
    run="--network host -e EVA_BODY_URL=http://${STATION#*@}:8085 -e EVA_HEAR_EVENTS=1 -e EVA_LOG_UNIT=eva-brain \
-v /etc/localtime:/etc/localtime:ro -v \$HOME/eva-data/brain/data:/var/lib/eva -v \$HOME/eva-data/brain/eva:/opt/eva/eva:ro \
-v \$HOME/eva-data/mesh/data:/mesh:ro -v \$HOME/eva-data/mesh/out:/mesh-out -v \$HOME/eva-data/brain/cache:/var/cache/eva -v \$HOME/eva-data/brain/secrets.env:/etc/eva/secrets.env:ro"
    cmd=""; health=/health ;;
gpu-arbiter)
    # stops eva-router while photolib indexes (indexing gets the whole GPU), starts it after
    src=services/gpu-arbiter; image=eva-gpu-arbiter; name=eva-gpu-arbiter; port=8907
    run="--network host -v /var/run/docker.sock:/var/run/docker.sock -v \$HOME/eva-data/arbiter:/state \
-e PHOTOLIB_URL=http://127.0.0.1:8000 -e CONTAINERS=eva-router"
    cmd=""; health=/health ;;
router)
    # no source of ours: the prebuilt llama.cpp CUDA server + a model on the server.
    # 8080 inside: the image's own healthcheck asks there (on 8906 docker said "unhealthy")
    # --cache-ram 1024: its host-RAM prompt cache defaults to 8 GB and grew by every new prompt -
    # 3.2 GB in a day, the hub's swap full, earlyoom stopped photolib (2026-11-28)
    # -c 8192 with a q8_0 KV cache (needs flash attention): the prompt grew to 4015 tokens of 4096 with the
    # YouTube intents and the answers came cut - "Unterminated string" (2026-12-05); the same VRAM as 4096 f16
    image=ghcr.io/ggml-org/llama.cpp:server-cuda; name=eva-router; port=8906
    "${SSH[@]}" "docker rm -f $name >/dev/null 2>&1; docker run -d --name $name --restart unless-stopped --gpus all \
-p 8906:8080 -v \$HOME/eva-router/models:/models:ro $image \
-m /models/Qwen3-4B-Instruct-2507-Q4_K_M.gguf --host 0.0.0.0 --port 8080 -ngl 99 -c 8192 -fa on -ctk q8_0 -ctv q8_0 -np 1 --cache-reuse 256 --cache-ram 1024 >/dev/null \
&& for i in \$(seq 60); do curl -sf localhost:$port/health >/dev/null && echo $name up && exit 0; sleep 2; done; echo $name NOT up; exit 1"
    exit $? ;;
rtmp)
    # no source of ours: mediamtx receives cameras that push RTMP (a GoPro's live stream from the home
    # Wi-Fi: rtmp://<hub>:1935/live/<name>) and gives them to the eyes as rtsp://127.0.0.1:8555/live/<name>.
    # 8555, not 8554: the eyes take a GoPro's own UDP preview on 8554-8556/udp (2026-11-28)
    image=bluenviron/mediamtx:latest; name=eva-rtmp; port=9997
    "${SSH[@]}" "docker rm -f $name >/dev/null 2>&1; docker pull -q $image >/dev/null; docker run -d --name $name --restart unless-stopped --network host \
-e MTX_RTMPADDRESS=:1935 -e MTX_RTSPADDRESS=:8555 -e MTX_RTPADDRESS=:8560 -e MTX_RTCPADDRESS=:8561 \
-e MTX_HLS=no -e MTX_WEBRTC=no -e MTX_SRT=no -e MTX_API=yes -e MTX_APIADDRESS=127.0.0.1:9997 $image >/dev/null \
&& for i in \$(seq 30); do curl -sf localhost:$port/v3/paths/list >/dev/null && echo $name up && exit 0; sleep 1; done; echo $name NOT up; docker logs --tail 15 $name; exit 1"
    exit $? ;;
go2rtc)
    # no source of ours: go2rtc gives cameras that only speak their vendor's protocol (Xiaomi Mi Home:
    # signed in once on its page, :1984) as rtsp://<hub>:8564/<name> for the eyes. 8564 / WebRTC 8566:
    # 8554-8556 are the eyes' (GoPro preview) and mediamtx's. ~/eva-data/go2rtc/go2rtc.yaml keeps the
    # streams and the Xiaomi sign-in (written by go2rtc itself; not in git)
    image=alexxit/go2rtc:1.9.14; name=eva-go2rtc; port=1984
    "${SSH[@]}" "mkdir -p ~/eva-data/go2rtc && [ -f ~/eva-data/go2rtc/go2rtc.yaml ] || printf 'api:\n  listen: \":1984\"\nrtsp:\n  listen: \":8564\"\nwebrtc:\n  listen: \":8566\"\nstreams: {}\n' > ~/eva-data/go2rtc/go2rtc.yaml; \
docker rm -f $name >/dev/null 2>&1; docker pull -q $image >/dev/null; docker run -d --name $name --restart unless-stopped --network host \
-v \$HOME/eva-data/go2rtc:/config -v /etc/localtime:/etc/localtime:ro $image >/dev/null \
&& for i in \$(seq 30); do curl -sf localhost:$port/api >/dev/null && echo $name up && exit 0; sleep 1; done; echo $name NOT up; docker logs --tail 15 $name; exit 1"
    exit $? ;;
mqtt)
    # no source of ours: mosquitto for the BLE presence nodes (ESPresense) and their companion. One user, made here once:
    # ~/eva-data/mqtt/eva.env (600, MQTT_USER / MQTT_PASS - never printed), passwd hashed from it. No anonymous clients.
    image=eclipse-mosquitto:2; name=eva-mqtt; port=1883
    "${SSH[@]}" "set -e; d=~/eva-data/mqtt; mkdir -p \$d/data; chmod 700 \$d; \
[ -f \$d/eva.env ] || { umask 077; printf 'MQTT_USER=eva\nMQTT_PASS=%s\n' \$(head -c 18 /dev/urandom | base64 | tr -dc A-Za-z0-9) > \$d/eva.env; }; \
printf 'listener 1883\nallow_anonymous false\npassword_file /mosquitto/config/passwd\npersistence true\npersistence_location /mosquitto/data/\nlog_dest stdout\nlog_type error\nlog_type warning\n' > \$d/mosquitto.conf; \
. \$d/eva.env; rm -f \$d/passwd; touch \$d/passwd; \
docker run --rm -v \$d:/mosquitto/config $image mosquitto_passwd -b /mosquitto/config/passwd \$MQTT_USER \$MQTT_PASS; \
docker run --rm -v \$d:/mosquitto/config $image sh -c 'chown mosquitto:root /mosquitto/config/passwd; chown mosquitto:mosquitto /mosquitto/config/data; chmod 600 /mosquitto/config/passwd'; \
docker rm -f $name >/dev/null 2>&1; docker run -d --name $name --restart unless-stopped -p 1883:1883 \
-v \$d/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro -v \$d/passwd:/mosquitto/config/passwd:ro -v \$d/data:/mosquitto/data $image >/dev/null; \
for i in \$(seq 20); do docker exec $name mosquitto_pub -h 127.0.0.1 -u \$MQTT_USER -P \$MQTT_PASS -t eva/ping -m 1 2>/dev/null && echo $name up && exit 0; sleep 1; done; echo $name NOT up; docker logs --tail 15 $name; exit 1"
    exit $? ;;
espresense)
    # no source of ours: ESPresense-companion - phones' positions on the plan from the BLE presence nodes (MQTT).
    # ~/eva-data/espresense/espresense/config.yaml (600, not in git: the plan, the nodes, the broker's password) is made by
    # services/espresense/make_config.py. Its page :8267.
    image=espresense/espresense-companion:2.6.8; name=eva-espresense; port=8267
    "${SSH[@]}" "docker rm -f $name >/dev/null 2>&1; docker pull -q $image >/dev/null; docker run -d --name $name --restart unless-stopped --network host \
-v \$HOME/eva-data/espresense:/config -v /etc/localtime:/etc/localtime:ro --memory 1g $image >/dev/null \
&& for i in \$(seq 60); do curl -sf localhost:$port/ >/dev/null && echo $name up && exit 0; sleep 1; done; echo $name NOT up; docker logs --tail 25 $name; exit 1"
    exit $? ;;
*) echo "unknown service $svc" >&2; exit 1 ;;
esac

echo "deploying $svc at $short ($(git log -1 --format=%s "$sha"))"
if [ "$svc" = brain ]; then
    # never in the middle of her answer: a restart lost a drawn picture and the turn
    # with it, and the next «распечатай» printed an old photo (2026-11-25)
    "${SSH[@]}" 'for i in $(seq 90); do curl -sf localhost:8081/health | grep -q "\"busy\": true" || exit 0; sleep 2; done; echo "brain still busy after 3 min - deploying anyway"'
fi
if [ "$svc" = music ] && [ -z "${FORCE:-}" ]; then
    # never under a film: the paused film's position lives in the service's memory - a restart left the TV
    # stopped on a black screen and the remote saying nothing plays (2026-12-04). FORCE=1 to deploy anyway.
    # the TV's YouTube app is not ours to lose: it plays on through a restart (2026-12-05)
    st=$("${SSH[@]}" 'curl -sf -m5 localhost:8904/dlna/state' | grep -v '"source": "youtube"' | grep -o '"state": "[a-z]*"' || true)
    case "$st" in *idle*|"") ;; *) echo "a film is on the TV ($st) - not deploying music; FORCE=1 to override" >&2; exit 1 ;; esac
fi
git archive "$sha" "$src" | "${SSH[@]}" "rm -rf ~/eva-src/$svc && mkdir -p ~/eva-src/$svc && tar -x -C ~/eva-src/$svc --strip-components=$(echo "$src" | tr -cd / | wc -c | awk '{print $1+1}')"
# the brain waits again right before the swap: the build takes ~half a minute, and a vacuum escape that began in it
# was cut right after its pause (2026-12-07)
wait=""; [ "$svc" = brain ] && wait='for i in $(seq 90); do curl -sf localhost:8081/health | grep -q "\"busy\": true" || break; sleep 2; done; '
"${SSH[@]}" "cd ~/eva-src/$svc && echo $sha > DEPLOYED && docker build -q -f ${dockerfile:-Dockerfile} -t $image:$short -t $image:latest . >/dev/null \
&& { $wait true; } && docker rm -f $name >/dev/null 2>&1; docker run -d --name $name --restart unless-stopped $run $image:$short $cmd >/dev/null \
&& for i in \$(seq 60); do ${check:-curl -sf localhost:$port$health >/dev/null} && echo $name up at $short && exit 0; sleep 2; done; echo $name NOT up; docker logs --tail 20 $name; exit 1"

# the old images of this service go, the 3 newest kept for a rollback: one per deploy,
# never removed, they filled the hub's disk (2026-12-04: 390 images, 93 % full)
"${SSH[@]}" "docker images $image --format '{{.Tag}}' | grep -vx latest | tail -n +4 | sed 's|^|$image:|' | xargs -r docker rmi >/dev/null 2>&1; true"
# and the build cache: every build added to it and nothing took from it - 62 GB, the disk 100 % full
# (2026-12-05). The newest 5 GB stay, enough for the next build's pip layers.
"${SSH[@]}" "docker builder prune -f --keep-storage 5GB >/dev/null 2>&1; true"

if [ "$svc" = eyes ]; then
    # the GoPro link watchdog on the host (services/eyes/gopro_link.sh), from the user's crontab
    "${SSH[@]}" 'sh ~/eva-src/eyes/install_host.sh'
fi
if [ "$svc" = print ]; then
    # office files -> PDF by the host's own LibreOffice: convert_host.py on the host's
    # system Python, kept alive by the user's crontab (no sudo needed)
    "${SSH[@]}" 'sh ~/eva-src/print/install_host.sh'
fi
if [ "$svc" = names ]; then
    # the hub's own resolver sends *.lan there (sudo, once)
    "${SSH[@]}" 'sh ~/eva-src/names/install_host.sh'
fi

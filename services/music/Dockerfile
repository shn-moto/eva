FROM python:3.12-alpine
# yt-dlp breaks whenever YouTube changes its player: 2026.10.26 could not solve the n-challenge
# and every such track was "This video is not available" (2026-11-27, the Leopold song).
# The floor busts the build cache; music_server.py also updates it daily while running.
# pyytlounge: the TV's YouTube app driven as a cast remote (lounge.py, 2026-12-05)
RUN apk add --no-cache ffmpeg deno && pip install --no-cache-dir -U "yt-dlp[default]>=2026.11.23" yt-dlp-ejs numpy "pyytlounge>=3.6"
COPY music_server.py video.py lounge.py /app/
COPY renderers /app/renderers
CMD ["python", "-u", "/app/music_server.py"]

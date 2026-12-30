FROM python:3.12-slim

# versions pinned to what ran in newalisa-stt:v4 (2026-11-23); yt-dlp-style
# "latest" made the image change under the same Dockerfile
RUN pip install --no-cache-dir faster-whisper==1.2.1 sherpa-onnx==2.0.1 fastapi==0.162.0 \
        "uvicorn[standard]==0.54.0" numpy==2.5.4 "psycopg[binary]==3.2.10" \
        livekit==1.3.0 onnxruntime==1.32.0
# livekit: WebRTC's audio processing (AEC3, noise suppression) for the ear (ear_stream.py)

# onnxruntime-gpu in place of the CPU one (faster-whisper pulls that in): GigaAM's encoder on the GPU
# (giga_gpu.py, 2026-12-05); CUDA 12 + cuDNN 9 come as pip wheels, the host needs only the driver
RUN pip uninstall -y onnxruntime && pip install --no-cache-dir "onnxruntime-gpu[cuda,cudnn]==1.23.2"

# libspeexdsp: the linear echo canceller the ear uses over music (ear_stream.Linear, 2026-11-27)
RUN apt-get update && apt-get install -y --no-install-recommends libspeexdsp1 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY stt_server.py voices.py hear.py rescan.py purity.py pitch.py ear_stream.py ear_null.py giga_gpu.py silero_vad.onnx doa_geometry.json /app/

# OPENBLAS_NUM_THREADS: numpy's small matrix products (the RNNT search's steps) spun 16 threads -
# 27 ms of the search instead of 7 (2026-12-05)
ENV STT_MODEL=small STT_COMPUTE=int8 STT_THREADS=8 OPENBLAS_NUM_THREADS=4
EXPOSE 8901 8912
CMD ["uvicorn", "stt_server:app", "--host", "0.0.0.0", "--port", "8901"]

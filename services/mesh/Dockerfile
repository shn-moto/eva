# The home end of the Meshtastic mesh (receiver.py). Runs without a network: deploy/linux.sh mesh
FROM python:3.12-slim
RUN pip install --no-cache-dir meshtastic==2.7.11
ENV PYTHONUNBUFFERED=1 HOME=/tmp
COPY receiver.py report.py ask.py /app/
CMD ["python", "/app/receiver.py"]

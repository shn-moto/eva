# Wi-Fi sensing: the collector of the net's measurements + the camera teacher (sense.py)
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends iputils-ping libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi uvicorn pyserial numpy onnxruntime opencv-python-headless rtmlib tqdm
COPY *.py *.html /app/
WORKDIR /app
ENV PYTHONUNBUFFERED=1
CMD ["uvicorn", "sense:app", "--host", "0.0.0.0", "--port", "8915", "--log-level", "warning"]

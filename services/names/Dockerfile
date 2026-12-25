# Names of the home's devices by their MACs (names.py): deploy/linux.sh names
FROM python:3.12-alpine
RUN apk add --no-cache dnsmasq iproute2-minimal
ENV PYTHONUNBUFFERED=1
COPY names.py /app/
CMD ["python", "/app/names.py"]

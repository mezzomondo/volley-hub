FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.8.4 /uv /usr/local/bin/uv
# person detector for set lines (YOLOX-tiny, Apache 2.0, github.com/Megvii-BaseDetection/YOLOX), checked by hash
RUN mkdir -p /opt/models && python -c "import hashlib, urllib.request; \
u='https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx'; \
b=urllib.request.urlopen(u, timeout=120).read(); \
assert hashlib.sha256(b).hexdigest()=='427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7', 'bad model hash'; \
open('/opt/models/yolox_tiny.onnx','wb').write(b)"
WORKDIR /app
COPY pyproject.toml ./
COPY volleyhub ./volleyhub
RUN uv pip install --system --no-cache .
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "volleyhub.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]

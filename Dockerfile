FROM python:3.13-slim-trixie

# FFmpeg z Debiana ma wbudowane NVENC (NVIDIA) i VAAPI (AMD/Intel).
# Sterownik NVIDIA dostarcza hostowy NVIDIA Container Toolkit.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg tini mesa-va-drivers; \
    if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      apt-get install -y --no-install-recommends intel-media-va-driver i965-va-driver; \
    fi; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY mediaforge ./mediaforge
COPY docker-entrypoint.sh /usr/local/bin/

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp \
    PORT=8080 \
    DATA_DIR=/mnt/data/mediaforge \
    NVIDIA_DRIVER_CAPABILITIES=video,compute,utility

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD ["python", "-c", "import os,urllib.request as u; u.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/healthz\", timeout=4)"]

ENTRYPOINT ["tini", "--", "docker-entrypoint.sh"]
CMD ["python", "-m", "mediaforge"]

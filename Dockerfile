FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/app/data \
    XDG_CACHE_HOME=/app/data/cache

RUN apt-get update \
 && apt-get install -y --no-install-recommends libusb-1.0-0 v4l-utils curl \
 && rm -rf /var/lib/apt/lists/*

# rclone: Google Drive upload of the datasets (app/sync.py); pinned release, checksum verified.
# (not named RCLONE_*: rclone reads every RCLONE_* environment variable as a command line flag)
ARG RCL_VERSION=v1.76.0
RUN set -eux; arch="$(dpkg --print-architecture)"; f="rclone-${RCL_VERSION}-linux-${arch}.zip"; \
    cd /tmp; curl -fsSLO "https://downloads.rclone.org/${RCL_VERSION}/${f}"; \
    curl -fsSL "https://downloads.rclone.org/${RCL_VERSION}/SHA256SUMS" | grep " ${f}\$" | sha256sum -c -; \
    python -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall('/tmp/rc')" "$f"; \
    install -m 755 /tmp/rc/*/rclone /usr/local/bin/rclone; rm -rf /tmp/rc "/tmp/$f"; rclone version

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning", "--timeout-graceful-shutdown", "10"]

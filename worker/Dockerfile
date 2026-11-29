# fuchikoma worker: Runpod Serverless CPU image running one Pi turn per message.
# Build for linux/amd64 (Runpod hosts are x86_64):
#   docker build --platform linux/amd64 -t fuchikoma-worker:dev worker/
# Debian 13 (trixie): Python 3.13, which mindroom-nio (E2EE) needs (>= 3.12).
FROM node:22-trixie-slim

ARG PI_VERSION=1.4.0
ARG IMAGE_REVISION=dev

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PI_VERSION=${PI_VERSION} \
    IMAGE_REVISION=${IMAGE_REVISION} \
    VOLUME_ROOT=/runpod-volume \
    PI_BIN=/usr/local/bin/pi \
    PI_RUN_AS=pi

# Tools for the agent (git, rg, curl, jq, build basics) plus Python for the handler.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv ca-certificates git curl jq ripgrep procps less \
        build-essential util-linux \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g --omit=dev "@earendil-works/pi-coding-agent@${PI_VERSION}" \
    && npm cache clean --force \
    && PI_SKIP_VERSION_CHECK=1 PI_OFFLINE=1 /usr/local/bin/pi --version

# Unprivileged user that runs Pi. No password, no sudo.
RUN useradd --create-home --uid 1001 --shell /bin/bash pi

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt
COPY handler.py /app/handler.py
COPY core /app/core
COPY adapters /app/adapters
COPY templates /app/templates
# tools/: the one-time E2EE setup tool (python -m tools.e2ee_bootstrap), and
# fuchikoma-image, Pi's image command (system python3, stdlib only; it talks to
# the handler's per-turn socket and holds no key).
COPY tools /app/tools
RUN chmod 755 /app/tools/fuchikoma_image.py \
    && ln -s /app/tools/fuchikoma_image.py /usr/local/bin/fuchikoma-image

# /app is root-owned and read-only to pi; the handler itself runs as root so it
# can read the root-only matrix/ and sessions/ dirs on the volume.
RUN chmod -R go-w /app

CMD ["/opt/venv/bin/python", "-u", "/app/handler.py"]

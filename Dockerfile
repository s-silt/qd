# syntax=docker/dockerfile:1
# Multi-stage slim production image for QD

FROM python:3.12-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libcurl4-openssl-dev \
    && python -m venv /opt/venv \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && find /opt/venv -type d -name "__pycache__" -exec rm -rf {} + \
    && find /opt/venv -type d -name "tests" -exec rm -rf {} +

FROM python:3.12-slim-bookworm AS runtime

LABEL maintainer="sxl"

ARG INSTALL_PLAYWRIGHT=0
ARG INSTALL_APK_DEVICE=0
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PATH="/opt/venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PORT=80

WORKDIR /usr/src/app

COPY --from=builder /opt/venv /opt/venv

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libatomic1 \
    libglib2.0-0 \
    libgomp1 \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && if [ "$INSTALL_APK_DEVICE" = "1" ]; then apt-get install -y --no-install-recommends adb aapt; fi \
    && if [ "$INSTALL_PLAYWRIGHT" = "1" ]; then \
        playwright install --with-deps chromium \
        && python -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); b = p.chromium.launch(); b.close(); p.stop()"; \
    fi \
    && rm -rf /var/lib/apt/lists/* /root/.cache

COPY backup.py chrole.py config.py qd.py run.py web.py worker.py version.json ./
COPY db/ ./db/
COPY libs/ ./libs/
COPY templates/ ./templates/
COPY services/playwright-go/buttons/ ./services/playwright-go/buttons/
COPY web/ ./web/

EXPOSE 80/tcp
VOLUME ["/usr/src/app/config"]

CMD ["python", "run.py"]

ARG REDROID_IMAGE=redroid/redroid:12.0.0-latest
FROM ${REDROID_IMAGE} AS android
# Redroid's init is PID 1. Probe Android using Android's own shell.
HEALTHCHECK --interval=10s --timeout=4s --start-period=60s CMD ["/system/bin/sh", "-c", "[ \"$(getprop sys.boot_completed)\" = 1 ] && cmd package path android >/dev/null"]

FROM python:3.12-slim-bookworm AS guard
RUN apt-get update && apt-get install -y --no-install-recommends adb iptables \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/qd
COPY sandbox_ctl.py ./
COPY --chmod=0755 entrypoint.sh egress_firewall.sh ./
ENTRYPOINT ["/opt/qd/entrypoint.sh"]

FROM mitmproxy/mitmproxy:10.4.2 AS gateway
RUN mkdir -p /home/mitmproxy/qd-capture && chown mitmproxy:mitmproxy /home/mitmproxy/qd-capture
COPY mitm_addon.py /app/mitm_addon.py

#!/bin/sh
# Compliant container egress firewall for QD App Studio sandbox:
# 1) Reject loopback, RFC1918, CGNAT, and cloud metadata destinations BEFORE NAT rules.
# 2) Reject UDP/443 so RFC-compliant HTTP/3 clients cleanly fall back to TCP HTTP/1.1 or HTTP/2.
# 3) Transparently forward public TCP 80/443 traffic to mitmproxy (--mode transparent).
# Note: mitmproxy runs strictly with upstream TLS verification for authorized debuggable builds.
set -eu

MITM_HOST_IP="${MITM_HOST_IP:-172.28.0.10}"
MITM_PORT="${MITM_PORT:-8081}"
APP_UID="${APP_UID:-}"

UID_MATCH=""
if [ -n "$APP_UID" ]; then
  UID_MATCH="-m owner --uid-owner $APP_UID"
fi

# 1. Pre-Routing Anti-SSRF Blocklist (evaluated strictly BEFORE any DNAT rule)
for cidr in 127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10; do
  iptables -t nat -A OUTPUT -d "$cidr" -j RETURN
  iptables -A OUTPUT -d "$cidr" -j REJECT --reject-with icmp-net-unreachable
done

for cidr6 in ::1/128 fc00::/7 fe80::/10; do
  if command -v ip6tables >/dev/null 2>&1; then
    ip6tables -t nat -A OUTPUT -d "$cidr6" -j RETURN || true
    ip6tables -A OUTPUT -d "$cidr6" -j REJECT || true
  fi
done

# Allow traffic already addressed to the isolated mitm-gateway container itself
iptables -t nat -A OUTPUT -d "${MITM_HOST_IP}" -j RETURN

# 2. QUIC UDP/443 Disablement (standards-based HTTP/3 -> TCP TLS fallback)
# shellcheck disable=SC2086
iptables -A OUTPUT $UID_MATCH -p udp --dport 443 -j REJECT --reject-with icmp-port-unreachable
if command -v ip6tables >/dev/null 2>&1; then
  # shellcheck disable=SC2086
  ip6tables -A OUTPUT $UID_MATCH -p udp --dport 443 -j REJECT || true
fi

# 3. Transparent TCP Gateway Redirect to mitmproxy
# shellcheck disable=SC2086
iptables -t nat -A OUTPUT $UID_MATCH -p tcp -m multiport --dports 80,443 -j DNAT --to-destination "${MITM_HOST_IP}:${MITM_PORT}"

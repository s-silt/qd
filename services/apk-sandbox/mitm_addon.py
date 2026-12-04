"""Compliant mitmproxy addon for QD App Studio with strict anti-SSRF egress blocking."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import tempfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit


_IETF_ASSIGNMENTS = ipaddress.IPv4Network("192.0.0.0/24")
_GLOBAL_ANYCAST = (ipaddress.IPv4Address("192.0.0.9"), ipaddress.IPv4Address("192.0.0.10"))


def _ip_is_restricted(ip_obj: ipaddress._BaseAddress) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    elif isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.sixtofour and _ip_is_restricted(ip_obj.sixtofour):
            return True
        if ip_obj.teredo:
            client, server = ip_obj.teredo
            if _ip_is_restricted(client) or _ip_is_restricted(server):
                return True
        # NAT64 64:ff9b::/96 & fc00::/7
        if int(ip_obj) >> 32 == 0x0064FF9B0000000000000000:
            embedded = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            if _ip_is_restricted(embedded):
                return True
    # This standalone gateway uses the same IETF assignment exceptions as libs.security.
    if ip_obj in _IETF_ASSIGNMENTS:
        return ip_obj not in _GLOBAL_ANYCAST
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def block_reason_for_host(host: str) -> Optional[str]:
    clean = (host or "").strip().rstrip(".").strip("[]").lower()
    if not clean or clean == "localhost" or clean.endswith((".local", ".internal", ".localhost")):
        return f"restricted hostname: {host}"
    try:
        ip = ipaddress.ip_address(clean)
        if _ip_is_restricted(ip):
            return f"restricted IP target: {clean}"
        return None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, None, type=socket.SOCK_STREAM)
    except OSError:
        return f"unresolvable host: {clean}"
    for _, _, _, _, sockaddr in infos:
        addr_str = sockaddr[0].split("%")[0]
        ip = ipaddress.ip_address(addr_str)
        if _ip_is_restricted(ip):
            return f"restricted resolved address: {addr_str}"
    return None


def _endpoint(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("Capture URLs must be HTTP(S) endpoints without user information")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return (parsed.scheme, parsed.hostname.lower(), port, parsed.path or "/")


class QDAppStudioAddon:
    """Record timing and status for developer-selected endpoints of a debug app."""

    def __init__(self, urls=None, output=None):
        items = os.getenv("QD_CAPTURE_URLS", "").split(",") if urls is None else urls
        self.urls = {}
        for item in items:
            if not item.strip():
                continue
            url = item.strip()
            if urlsplit(url).query or urlsplit(url).fragment:
                raise ValueError("Capture endpoint configuration must omit query and fragment")
            self.urls[_endpoint(url)] = url
        self.upstreams = {(host, port) for _, host, port, _ in self.urls}
        self.entries = deque(maxlen=1000)
        self.output = Path(output or os.getenv("QD_CAPTURE_HAR_PATH") or Path(tempfile.gettempdir()) / "qd-session.har")

    def _write(self):
        document = {"log": {"version": "1.2", "creator": {"name": "QD App Studio", "version": "1"},
                            "entries": list(self.entries)}}
        pending = self.output.with_suffix(".tmp")
        pending.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        os.replace(pending, self.output)

    def running(self):
        self._write()

    def http_connect(self, flow):
        if (flow.request.host.lower(), flow.request.port) not in self.upstreams:
            self._deny(flow)

    def server_connect(self, data):
        # Pin the checked address before dialing; upstream TLS still verifies
        # the configured hostname. A DNS answer cannot change after the check.
        host, port = data.server.address
        if (host.lower(), port) not in self.upstreams:
            data.server.error = "endpoint is outside the configured debug capture"
            return
        try:
            addresses = [rec[4][0] for rec in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
            if not addresses or any(_ip_is_restricted(ipaddress.ip_address(ip)) for ip in addresses):
                raise ValueError("non-public upstream")
        except (OSError, ValueError):
            data.server.error = "upstream address is unavailable or restricted"
            return
        data.server.sni = host
        data.server.address = (addresses[0], port)

    @staticmethod
    def _deny(flow):
        from mitmproxy import http
        flow.response = http.Response.make(403, b"Endpoint outside this debug capture")

    def request(self, flow):
        try:
            endpoint = _endpoint(flow.request.url)
        except ValueError:
            self._deny(flow)
            return
        if endpoint not in self.urls or block_reason_for_host(endpoint[1]):
            self._deny(flow)
            return
        flow.metadata["qd_endpoint"] = self.urls[endpoint]

    def response(self, flow):
        url = flow.metadata.get("qd_endpoint")
        if not url or flow.response is None or flow.server_conn.timestamp_start is None:
            return
        start = flow.request.timestamp_start
        end = flow.response.timestamp_end
        if start is None or end is None:
            return
        def milliseconds(left, right):
            if left is None or right is None:
                return -1
            return round(max(0.0, right - left) * 1000, 3)

        request_end = flow.request.timestamp_end
        response_start = flow.response.timestamp_start
        # Store the allowlisted URL, not client query parameters, header values,
        # cookies or bodies. All observed timing and status values come from the flow.
        self.entries.append({
            "startedDateTime": datetime.fromtimestamp(start, timezone.utc).isoformat(),
            "time": milliseconds(start, end),
            "request": {"method": flow.request.method, "url": url, "httpVersion": flow.request.http_version,
                        "headers": [], "cookies": [], "queryString": [], "headersSize": -1, "bodySize": -1},
            "response": {"status": flow.response.status_code, "statusText": flow.response.reason or "",
                         "httpVersion": flow.response.http_version, "headers": [], "cookies": [],
                         "content": {"size": len(flow.response.raw_content) if flow.response.raw_content is not None else -1, "mimeType":
                                     flow.response.headers.get("content-type", "").split(";")[0]},
                         "redirectURL": "", "headersSize": -1, "bodySize": -1},
            "cache": {}, "timings": {"send": milliseconds(start, request_end),
                                    "wait": milliseconds(request_end, response_start),
                                    "receive": milliseconds(response_start, end)},
        })
        self._write()


addons = [QDAppStudioAddon()]

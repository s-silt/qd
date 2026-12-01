"""Compliant mitmproxy addon for QD App Studio with strict anti-SSRF egress blocking."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import urllib.request
from typing import Optional
from urllib.parse import urlsplit

_INGEST_URL = os.getenv("QD_STUDIO_INGEST_URL", "").strip()
_STATIC_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".css", ".mp4", ".mp3")
_STATIC_MIMES = ("image/", "font/", "video/", "audio/", "text/css")
_SENSITIVE_HEADERS = frozenset({"cookie", "set-cookie", "authorization", "x-auth-token"})


def _ip_is_restricted(ip_obj: ipaddress._BaseAddress) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped and _ip_is_restricted(ip_obj.ipv4_mapped):
            return True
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


def _is_static_noise(url: str, ctype: str) -> bool:
    low_ctype = (ctype or "").split(";")[0].strip().lower()
    if any(low_ctype.startswith(p) for p in _STATIC_MIMES):
        return True
    path = urlsplit(url).path.lower()
    return path.endswith(_STATIC_EXTS)


class QDAppStudioAddon:
    """Block private/metadata SSRF egress and forward debuggable app HTTP flows."""

    def request(self, flow) -> None:  # pragma: no cover - invoked by mitmproxy runtime
        host = flow.request.pretty_host or flow.request.host
        reason = block_reason_for_host(host)
        if reason:
            from mitmproxy import http  # type: ignore
            flow.response = http.Response.make(403, f"QD Sandbox SSRF Guard: {reason}".encode("utf-8"), {"Content-Type": "text/plain; charset=utf-8"})

    def response(self, flow) -> None:  # pragma: no cover - invoked by mitmproxy runtime
        if not _INGEST_URL or not flow.response:
            return
        url = flow.request.pretty_url
        ctype = flow.response.headers.get("content-type", "")
        if _is_static_noise(url, ctype):
            return
        hdrs = [
            {"name": k, "value": "[REDACTED]" if k.lower() in _SENSITIVE_HEADERS else v}
            for k, v in flow.request.headers.items(multi=True)
        ]
        payload = {
            "method": flow.request.method,
            "url": url,
            "status": int(flow.response.status_code),
            "duration_ms": round((time.time() - (flow.request.timestamp_start or time.time())) * 1000, 1),
            "mime": ctype.split(";")[0].strip(),
            "headers": hdrs,
            "body": (flow.request.get_text(strict=False) or "")[:8192],
            "response_body": (flow.response.get_text(strict=False) or "")[:8192],
        }
        try:
            req = urllib.request.Request(
                _INGEST_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=2.0).close()
        except Exception:
            pass


addons = [QDAppStudioAddon()]

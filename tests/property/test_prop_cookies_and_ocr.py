"""Property-based tests for CookieSession serialization and OCR URL SSRF boundaries (Hypothesis, 500 examples)."""

from __future__ import annotations

import socket
from unittest.mock import patch

from hypothesis import given, settings, strategies as st
from tornado.httpclient import HTTPRequest

from libs.cookie_utils import CookieSession
from libs.security import resolve_url_blocked_reason

SAFE_SETTINGS = settings(max_examples=500, deadline=None)

COOKIE_NAMES = st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,15}", fullmatch=True)
COOKIE_VALS = st.from_regex(r"[A-Za-z0-9_\-\.]{1,32}", fullmatch=True)


@SAFE_SETTINGS
@given(pairs=st.dictionaries(COOKIE_NAMES, COOKIE_VALS, max_size=8))
def test_prop_cookie_session_json_roundtrip(pairs: dict[str, str]) -> None:
    jar1 = CookieSession()
    jar1.update(pairs)
    serialized = jar1.to_json()
    assert isinstance(serialized, list)

    jar2 = CookieSession()
    jar2.from_json(serialized)
    assert jar2.to_dict() == pairs


@SAFE_SETTINGS
@given(
    name=COOKIE_NAMES,
    val=COOKIE_VALS,
    target_host=st.sampled_from(["other.example.org", "sub.other.org"]),
)
def test_prop_cookie_domain_isolation(name: str, val: str, target_host: str) -> None:
    jar = CookieSession()
    jar.set(name=name, value=val, domain="allowed.example.com", path="/")
    req = HTTPRequest(url=f"https://{target_host}/signin")
    hdr = jar.get_cookie_header(req)
    assert not hdr or name not in hdr

    ok_req = HTTPRequest(url="https://allowed.example.com/signin")
    ok_hdr = jar.get_cookie_header(ok_req)
    assert ok_hdr and f"{name}={val}" in ok_hdr


@SAFE_SETTINGS
@given(
    scheme=st.sampled_from(["file", "gopher", "javascript", "data", "ftp"]),
    payload=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/:._-@", max_size=32),
)
def test_prop_non_http_ocr_and_url_schemes_blocked_or_rejected(scheme: str, payload: str) -> None:
    url = f"{scheme}://{payload}"
    # parse_url extracts scheme; resolve_url_blocked_reason blocks empty-host / loopback forms cleanly without raising
    with patch("libs.security.socket.getaddrinfo", side_effect=socket.gaierror("offline")):
        reason = resolve_url_blocked_reason(url)
    assert isinstance(reason, str)

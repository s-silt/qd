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


@settings(max_examples=180, deadline=None)
@given(events=st.lists(st.tuples(
    st.sampled_from(["/", "/account"]), st.integers(-1, 120),
    st.booleans(), st.booleans(), st.integers(0, 10_000)
), min_size=2, max_size=12))
def test_set_cookie_stream_matches_scope_and_expiry_model(events):
    from libs.rolling_session import merge_rfc6265_cookies

    now = 1_800_000_000
    headers, expected = [], {}
    for path, age, expires_first, secure, serial in events:
        # The expired Expires attribute deliberately conflicts with Max-Age.
        expires = "Expires=Thu, 01 Jan 1970 00:00:01 GMT"
        lifetime = [expires, f"Max-Age={age}"]
        if not expires_first:
            lifetime.reverse()
        attrs = [f"sid=v{serial}", f"Path={path}", "HttpOnly", *lifetime]
        if secure:
            attrs.append("Secure")
        headers.append("; ".join(attrs))
        if age <= 0:
            expected.pop(path, None)
        else:
            expected[path] = (f"v{serial}", now + age, secure)
    jar = merge_rfc6265_cookies([], headers, request_url="https://app.example.invalid/home", now=now)
    actual = {c["path"]: (c["value"], c["expires"], c.get("secure", False)) for c in jar}
    assert len(jar) == len(actual) and actual == expected
    assert all(c["httpOnly"] and c["domain"] == "app.example.invalid" for c in jar)
    replay = merge_rfc6265_cookies(jar, headers, request_url="https://app.example.invalid/home", now=now)
    assert {c["path"]: c for c in replay} == {c["path"]: c for c in jar}

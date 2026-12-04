"""Property-based tests for SSRF guards and URL parsing (Hypothesis, 500 examples)."""

from __future__ import annotations

import ipaddress
import socket
from unittest.mock import patch

from hypothesis import example, given, settings, strategies as st

from libs.parse_url import parse_url
from libs.security import resolve_blocked_reason, resolve_url_blocked_reason

SAFE_SETTINGS = settings(max_examples=500, deadline=None)


@st.composite
def ipv4_loopback_strs(draw) -> str:
    ip = ipaddress.IPv4Address(
        (127 << 24)
        | (draw(st.integers(0, 255)) << 16)
        | (draw(st.integers(0, 255)) << 8)
        | draw(st.integers(0, 255))
    )
    fmt = draw(st.sampled_from(["dotted", "decimal", "hex", "octal_first", "trailing_dot"]))
    a, b, c, d = str(ip).split(".")
    if fmt == "dotted":
        return str(ip)
    if fmt == "decimal":
        return str(int(ip))
    if fmt == "hex":
        return hex(int(ip))
    if fmt == "octal_first":
        return f"0{int(a):o}.{b}.{c}.{d}"
    return f"{ip}."


@st.composite
def embedded_ipv6_loopback_strs(draw) -> str:
    b1 = draw(st.integers(0, 255))
    b2 = draw(st.integers(0, 255))
    b3 = draw(st.integers(1, 254))
    ipv4 = ipaddress.IPv4Address(f"127.{b1}.{b2}.{b3}")
    raw = int(ipv4)
    kind = draw(st.sampled_from(["mapped", "sixtofour", "nat64", "teredo", "loopback6"]))
    if kind == "loopback6":
        return "::1"
    if kind == "mapped":
        return f"::ffff:{ipv4}"
    if kind == "sixtofour":
        hi, lo = (raw >> 16) & 0xFFFF, raw & 0xFFFF
        return f"2002:{hi:x}:{lo:x}::1"
    if kind == "nat64":
        hi, lo = (raw >> 16) & 0xFFFF, raw & 0xFFFF
        return f"64:ff9b::{hi:x}:{lo:x}"
    # Teredo client IPv4 is bitwise-inverted in bottom 32 bits of 2001:0000::/32
    inv = (~raw) & 0xFFFFFFFF
    hi, lo = (inv >> 16) & 0xFFFF, inv & 0xFFFF
    return f"2001:0:4136:e378:8000:63bf:{hi:x}:{lo:x}"


@SAFE_SETTINGS
@given(ip_str=ipv4_loopback_strs())
def test_prop_loopback_ipv4_variants_always_blocked(ip_str: str) -> None:
    assert resolve_blocked_reason(ip_str, public_only=False) != ""
    assert resolve_blocked_reason(ip_str, public_only=True) != ""
    assert resolve_url_blocked_reason(f"http://{ip_str}/path") != ""


@SAFE_SETTINGS
@given(ip6_str=embedded_ipv6_loopback_strs())
def test_prop_embedded_ipv6_loopback_always_blocked(ip6_str: str) -> None:
    assert resolve_blocked_reason(ip6_str, public_only=False) != ""
    assert resolve_blocked_reason(f"[{ip6_str}]", public_only=False) != ""
    assert resolve_url_blocked_reason(f"http://[{ip6_str}]:8080/signin") != ""


@SAFE_SETTINGS
@given(
    left=ipv4_loopback_strs(),
    right=st.from_regex(r"[a-z]{3,8}\.example\.com", fullmatch=True),
    path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-?=", max_size=24),
)
def test_prop_backslash_authority_confusion_blocked(left: str, right: str, path: str) -> None:
    url = f"http://{left}\\@{right}/{path}"
    assert resolve_url_blocked_reason(url) != ""
    parsed = parse_url(url)
    assert parsed is None or "\\" not in (parsed.get("host") or "")


@SAFE_SETTINGS
@given(
    scheme=st.sampled_from(["http", "https", "socks5", "ftp", ""]),
    host=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789.-:[]@\\/", max_size=30),
    port=st.integers(min_value=-10, max_value=120000),
    tail=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/?=&%#", max_size=30),
)
def test_prop_parse_url_and_ssrf_never_raise_on_arbitrary_inputs(
    scheme: str, host: str, port: int, tail: str
) -> None:
    url = f"{scheme}://{host}:{port}/{tail}" if scheme else f"{host}:{port}/{tail}"
    parsed = parse_url(url)
    assert parsed is None or isinstance(parsed, dict)
    if parsed is not None and parsed.get("port") is not None:
        assert 0 <= parsed["port"] <= 65535
    with patch("libs.security.socket.getaddrinfo", side_effect=socket.gaierror("offline")):
        reason = resolve_url_blocked_reason(url)
    assert isinstance(reason, str)


@settings(max_examples=120, deadline=None)
@given(
    host=st.one_of(ipv4_loopback_strs(), embedded_ipv6_loopback_strs().map(lambda s: f"[{s}]")),
    userinfo=st.sampled_from(["", "name@", "example.invalid:password@", "name%40host@", "first@second@"]),
    tail=st.sampled_from(["/", ":443/p?u=@else", "/path#public.invalid", "\\@public.invalid/"]),
)
@example(host="[::ffff:127.0.0.1]", userinfo="example.invalid@", tail="/")
@example(host="2130706433", userinfo="", tail="/")
def test_url_with_obscured_loopback_authority_is_rejected(host, userinfo, tail):
    # A permissive DNS stub ensures an accidentally ignored IP literal cannot
    # pass only because a lookup raised an error. No socket is opened.
    with patch("libs.security.socket.getaddrinfo", return_value=[]):
        assert resolve_url_blocked_reason(f"https://{userinfo}{host}{tail}"), "restricted authority accepted"

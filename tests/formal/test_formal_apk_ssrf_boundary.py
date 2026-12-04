"""Formal Z3 + Hypothesis verification of App Studio & MITM sandbox SSRF egress guards."""

from __future__ import annotations

import importlib.util
import ipaddress
import pathlib
import socket

from hypothesis import given, settings
from hypothesis import strategies as st
import z3

from libs import security
from libs.apk_workbench import check_sandbox_egress
from libs.utils import is_lan

_ADDON_PATH = pathlib.Path(__file__).resolve().parents[2] / "services" / "apk-sandbox" / "mitm_addon.py"
_SPEC = importlib.util.spec_from_file_location("mitm_addon", _ADDON_PATH)
assert _SPEC and _SPEC.loader
_MITM_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MITM_MOD)


def test_mapped_ipv4_uses_ipv4_policy_for_literals_and_dns(monkeypatch):
    # Reproduce the pre-fix stdlib flag even on newer Python patch releases.
    monkeypatch.setattr(ipaddress.IPv6Address, "is_reserved", property(lambda ip: True))
    monkeypatch.setattr(security, "BLOCK_PRIVATE_IP", False)
    for address, default_blocked, public_only_blocked, private in (
        ("8.8.8.8", False, False, False),
        ("10.1.2.3", False, True, True),
        ("127.0.0.1", True, True, True),
        ("169.254.169.254", True, True, True),
        ("100.64.0.1", False, True, False),
        ("192.0.0.8", False, True, True),
        ("192.0.0.9", False, False, False),
        ("192.0.0.10", False, False, False),
        ("192.0.0.11", False, True, True),
    ):
        mapped = f"::ffff:{address}"
        assert is_lan(address) == is_lan(mapped) == private
        aaaa = [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (mapped, 0, 0, 0))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, reply=aaaa, **kwargs: reply)
        for host in (mapped, "mapped.test"):
            url = f"http://[{host}]/" if host == mapped else f"http://{host}/"
            assert bool(security.resolve_blocked_reason(host)) == default_blocked
            assert bool(security.resolve_blocked_reason(host, public_only=True)) == public_only_blocked
            assert bool(security.resolve_url_blocked_reason(url)) == default_blocked
            assert bool(check_sandbox_egress(url)) == public_only_blocked
            assert bool(_MITM_MOD.block_reason_for_host(host)) == public_only_blocked
            with monkeypatch.context() as config:
                config.setattr(security, "BLOCK_PRIVATE_IP", True)
                assert bool(security.resolve_blocked_reason(host)) == (default_blocked or private)


def _z3_ipv4_restricted(v4: z3.BitVecRef) -> z3.BoolRef:
    b0 = z3.Extract(31, 24, v4)
    b1 = z3.Extract(23, 16, v4)
    is_loopback = b0 == 127
    is_rfc1918_10 = b0 == 10
    is_rfc1918_172 = z3.And(b0 == 172, z3.UGE(b1, 16), z3.ULE(b1, 31))
    is_rfc1918_192 = z3.And(b0 == 192, b1 == 168)
    is_link_local = z3.And(b0 == 169, b1 == 254)  # includes 169.254.169.254 metadata
    is_cgnat = z3.And(b0 == 100, z3.UGE(b1, 64), z3.ULE(b1, 127))
    is_unspec_net = b0 == 0
    return z3.Or(
        is_loopback,
        is_rfc1918_10,
        is_rfc1918_172,
        is_rfc1918_192,
        is_link_local,
        is_cgnat,
        is_unspec_net,
    )


def test_formal_z3_sandbox_egress_embedded_ipv4_proof() -> None:
    """Prove via Z3 BitVec(32) that all restricted IPv4 ranges remain blocked across IPv6 embeddings."""
    ipv4 = z3.BitVec("ipv4", 32)
    is_restricted = _z3_ipv4_restricted(ipv4)

    # 128-bit IPv6 BitVec embeddings derived directly from ipv4:
    # 1) ::ffff:v4 (IPv4-mapped)
    v6_mapped = z3.Concat(z3.BitVecVal(0xFFFF, 96), ipv4)
    # 2) 64:ff9b::v4 (NAT64)
    v6_nat64 = z3.Concat(z3.BitVecVal(0x0064FF9B << 64, 96), ipv4)
    # 3) 2002:v4::1 (6to4 embeds v4 in bits 111..80)
    v6_6to4 = z3.Concat(z3.BitVecVal(0x2002, 16), ipv4, z3.BitVecVal(1, 80))
    # 4) 2001:0:...:client where client = ~ipv4 (Teredo low 32 bits)
    v6_teredo = z3.Concat(z3.BitVecVal(0x20010000 << 64, 96), ~ipv4)

    rec_mapped = z3.Extract(31, 0, v6_mapped)
    rec_nat64 = z3.Extract(31, 0, v6_nat64)
    rec_6to4 = z3.Extract(111, 80, v6_6to4)
    rec_teredo = ~z3.Extract(31, 0, v6_teredo)

    all_blocked = z3.And(
        _z3_ipv4_restricted(rec_mapped),
        _z3_ipv4_restricted(rec_nat64),
        _z3_ipv4_restricted(rec_6to4),
        _z3_ipv4_restricted(rec_teredo),
    )

    solver = z3.Solver()
    solver.add(is_restricted, z3.Not(all_blocked))
    assert solver.check() == z3.unsat


_RESTRICTED_V4 = st.one_of(
    st.tuples(st.just(127), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(10), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(172), st.integers(16, 31), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(192), st.just(168), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(169), st.just(254), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(100), st.integers(64, 127), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(0), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
)


@given(octets=_RESTRICTED_V4, trailing_dot=st.booleans(), use_https=st.booleans())
@settings(max_examples=300, deadline=None)
def test_prop_restricted_ipv4_blocked_everywhere(octets, trailing_dot: bool, use_https: bool) -> None:
    """Property check: private/loopback/link-local/metadata IPv4 literals fail both egress & addon guards."""
    ip_str = ".".join(map(str, octets))
    host = f"{ip_str}." if trailing_dot else ip_str
    scheme = "https" if use_https else "http"

    assert check_sandbox_egress(f"{scheme}://{host}/api/v1") is not None
    assert _MITM_MOD.block_reason_for_host(host) is not None

    # Embedded IPv6 forms (mapped & NAT64) must also be blocked consistently
    packed = int(ipaddress.IPv4Address(ip_str))
    nat64 = ipaddress.IPv6Address((0x0064FF9B << 96) | packed)
    mapped = ipaddress.IPv6Address((0xFFFF << 32) | packed)
    assert check_sandbox_egress(f"{scheme}://[{nat64}]/metadata") is not None
    assert _MITM_MOD.block_reason_for_host(str(nat64)) is not None
    assert _MITM_MOD.block_reason_for_host(str(mapped)) is not None


@given(scheme=st.sampled_from(["api", "file", "ftp", "ws", "wss", "javascript", "gopher", "data"]))
@settings(max_examples=40, deadline=None)
def test_prop_non_http_schemes_blocked_by_sandbox(scheme: str) -> None:
    """App Studio sandbox ingestion only permits http/https public origins."""
    assert check_sandbox_egress(f"{scheme}://8.8.8.8/path") is not None


def test_metadata_internal_and_credential_confusion_blocked() -> None:
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/iam/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://service.internal/admin",
        "http://devbox.local/status",
        "https://user:pass@8.8.8.8/api",
        "https://8.8.8.8\\@127.0.0.1/",
        "http://localhost:8080/",
    ):
        assert check_sandbox_egress(bad_url) is not None

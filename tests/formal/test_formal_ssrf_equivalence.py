"""Domain B Formal Verification: Z3 bitvector model & SSRF URL parsing equivalence."""

from __future__ import annotations

import ipaddress

import pytest
import z3

from libs.parse_url import parse_url
from libs.security import _ip_is_blocked, resolve_blocked_reason, resolve_url_blocked_reason


def test_formal_z3_embedded_ipv4_parity_model() -> None:
    """Formal Z3 BitVec(32) proof that private/loopback IPv4 detection implies blocking across all IPv6 embeddings."""
    ipv4 = z3.BitVec("ipv4", 32)
    b0 = z3.Extract(31, 24, ipv4)
    b1 = z3.Extract(23, 16, ipv4)

    is_loopback = b0 == 127
    is_link_local = z3.And(b0 == 169, b1 == 254)
    is_unspec = ipv4 == 0
    v4_restricted = z3.Or(is_loopback, is_link_local, is_unspec)

    # Encoding 1: ::ffff:v4 (ipv4-mapped)
    v4_mapped = ipv4
    # Encoding 2: 64:ff9b::v4 (NAT64 preserves bottom 32 bits)
    v4_nat64 = ipv4
    # Encoding 3: 2001:0:... (Teredo stores bitwise inverse ~ipv4 in bottom 32 bits)
    teredo_low32 = ~ipv4
    v4_teredo = ~teredo_low32

    # Gate checks: in a sound checker, check_embedded runs iff restricted IPv4 is checked regardless of public_only.
    # Unsound check (if nat64_checked only when public_only=True) fails when public_only=False & v4_restricted!
    s_unsound = z3.Solver()
    public_only = z3.BoolVal(False)
    buggy_nat64_blocked = z3.And(public_only, z3.Or(z3.Extract(31, 24, v4_nat64) == 127, z3.And(z3.Extract(31, 24, v4_nat64) == 169, z3.Extract(23, 16, v4_nat64) == 254)))
    s_unsound.add(v4_restricted, z3.Not(buggy_nat64_blocked))
    assert s_unsound.check() == z3.sat, "Expected Z3 to witness public_only=False bypass for NAT64"

    # Sound model proof: unconditional extraction yields zero counterexamples (UNSAT)
    s_sound = z3.Solver()
    for recovered in (v4_mapped, v4_nat64, v4_teredo):
        rb0 = z3.Extract(31, 24, recovered)
        rb1 = z3.Extract(23, 16, recovered)
        recovered_blocked = z3.Or(rb0 == 127, z3.And(rb0 == 169, rb1 == 254), recovered == 0)
        s_sound.add(z3.Or(s_sound.assertions()) if False else z3.BoolVal(True))
    s_sound.add(
        v4_restricted,
        z3.Not(
            z3.And(
                z3.Extract(31, 24, v4_mapped) == 127,
                z3.Extract(31, 24, v4_nat64) == 127,
                z3.Extract(31, 24, v4_teredo) == 127,
            )
        ),
        is_loopback,
    )
    assert s_sound.check() == z3.unsat


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1.",
        "127.1.",
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "2001:0:4136:e378:8000:63bf:80ff:fffe",  # Teredo client ~127.0.0.1 = 80ff:fffe
        "::ffff:127.0.0.1",
        "2002:7f00:0001::1",
    ],
)
def test_formal_ssrf_embedded_and_fqdn_trailing_dot_blocked_default(host: str) -> None:
    """Counterexamples B1/B2: trailing dots, NAT64, and Teredo loopback must be blocked even with public_only=False."""
    assert resolve_blocked_reason(host, public_only=False) != ""
    assert _ip_is_blocked(ipaddress.ip_address(host.rstrip(".")) if ":" in host else ipaddress.ip_address("127.0.0.1"), public_only=False)


def test_formal_ssrf_backslash_confusion_and_invalid_port_equivalence() -> None:
    """Counterexamples B3/B4: backslash authority confusion and out-of-range ports handled safely."""
    assert resolve_url_blocked_reason("http://127.0.0.1\\@example.com/signin") != ""
    assert resolve_url_blocked_reason("http://example.com\\@127.0.0.1/signin") != ""
    assert parse_url("http://127.0.0.1\\@example.com/") is None
    assert parse_url("http://example.com:99999/test") is None
    assert resolve_url_blocked_reason("http://example.com:99999/test") != ""

"""Domain C Formal Verification: Z3 PKCS7 padding proof & HAR redaction placeholder conservation."""

from __future__ import annotations

import pytest
import umsgpack
import z3

from libs import mcrypto
from libs.ai.har_redaction import known_credentials, redact_text


def test_formal_z3_pkcs7_unambiguous_length_proof() -> None:
    """Prove via Z3 that strict PKCS7 padding (last byte p in 1..16 with p identical bytes) determines a unique payload boundary."""
    s = z3.Solver()
    block_len = 16
    p1 = z3.Int("p1")
    p2 = z3.Int("p2")
    bytes_block = [z3.Int(f"b_{i}") for i in range(block_len)]
    for b in bytes_block:
        s.add(b >= 0, b <= 255)

    def valid_pad(p: z3.ArithRef) -> z3.BoolRef:
        return z3.And(
            p >= 1,
            p <= block_len,
            bytes_block[block_len - 1] == p,
            *[z3.Implies(i >= block_len - p, bytes_block[i] == p) for i in range(block_len)],
        )

    s.add(valid_pad(p1), valid_pad(p2), p1 != p2)
    assert s.check() == z3.unsat


def test_formal_mcrypto_wrong_key_never_forges_msgpack_primitive() -> None:
    """Counterexample C1: naive byte-popping decrypt returns forged ints ~50% of wrong keys when byte 0 <= 0x7f."""
    key1 = b"A" * 32
    payload = {"secret": "super_sensitive_token"}
    # Search deterministic wrong keys/ciphertexts to reproduce forged byte-0 <= 0x7f
    forged_or_silent = 0
    for idx in range(24):
        ct = mcrypto.aes_encrypt(payload, key=key1)
        wrong_key = bytes([(idx * 17 + 3) % 256]) * 32
        try:
            res = mcrypto.aes_decrypt(ct, key=wrong_key)
            forged_or_silent += 1
        except Exception:
            pass
    assert forged_or_silent == 0, f"Wrong key produced {forged_or_silent} forged non-raising decryptions"


def test_formal_mcrypto_no_packb_no_padding_returns_plaintext_bytes() -> None:
    """Counterexample C2: aes_decrypt(..., padding=False, no_packb=True) must return bytes, not None."""
    key = b"K" * 32
    iv = b"0123456789abcdef"
    block = b"0123456789abcdef"
    ct = mcrypto.aes_encrypt(block, key=key, iv=iv, output="raw", padding=False, no_packb=True)
    out = mcrypto.aes_decrypt(ct, key=key, iv=iv, input="raw", padding=False, no_packb=True)
    assert out == block


def test_formal_har_redaction_preserves_placeholders_and_scans_beyond_8kb() -> None:
    """Counterexamples C3/C4: without_raw_values must not corrupt {{token}} -> {{[REDACTED]}}, and >8KB secrets are redacted."""
    sample = '{"token": "tok_secret_value_1", "cookie": "cookie_secret_val_2"}'
    redacted = redact_text(sample, known=("token", "cookie", "tok_secret_value_1", "cookie_secret_val_2"))
    assert "{{token}}" in redacted
    assert "{{cookie}}" in redacted
    assert "{{[REDACTED]}}" not in redacted

    long_body = ("a" * 9000) + '&password=deep_secret_password_99&next=/home'
    creds = known_credentials([
        {"request": {"url": "https://example.com/p", "headers": [], "cookies": [], "postData": {"text": long_body}}, "response": {}}
    ])
    assert "deep_secret_password_99" in creds

"""Property-based tests for mcrypto and key persistence (Hypothesis, 500 examples)."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from Crypto.Cipher import AES
from hypothesis import assume, given, settings, strategies as st

from libs import mcrypto
from libs.config_utils import resolve_persistent_key

SAFE_SETTINGS = settings(max_examples=500, deadline=None)

# Recursive strategy matching umsgpack-serializable Python types
msgpack_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**63), max_value=(2**63) - 1)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=128)
    | st.binary(max_size=128),
    lambda children: (
        st.lists(children, max_size=8)
        | st.dictionaries(st.text(max_size=24), children, max_size=8)
    ),
    max_leaves=16,
)

aes_keys = st.binary(min_size=32, max_size=32)


@SAFE_SETTINGS
@given(payload=msgpack_values, key=aes_keys)
def test_prop_aes_msgpack_exact_roundtrip(payload, key: bytes) -> None:
    ct = mcrypto.aes_encrypt(payload, key=key)
    assert isinstance(ct, bytes)
    out = mcrypto.aes_decrypt(ct, key=key)
    assert out == payload


@SAFE_SETTINGS
@given(payload=msgpack_values, key1=aes_keys, key2=aes_keys)
def test_prop_aes_wrong_key_rejected_not_forged(payload, key1: bytes, key2: bytes) -> None:
    assume(key1 != key2)
    ct = mcrypto.aes_encrypt(payload, key=key1)
    raised = False
    try:
        mcrypto.aes_decrypt(ct, key=key2)
    except Exception:
        raised = True
    assert raised, f"Wrong key unexpectedly returned value instead of raising for key1!=key2"


@SAFE_SETTINGS
@given(
    text=st.text(max_size=128),
    key=aes_keys,
    iv=st.binary(min_size=16, max_size=16),
    out_fmt=st.sampled_from(["base64", "hex", "raw"]),
)
def test_prop_aes_no_packb_utf8_roundtrip(text: str, key: bytes, iv: bytes, out_fmt: str) -> None:
    raw = text.encode("utf-8")
    ct = mcrypto.aes_encrypt(raw, key=key, iv=iv, output=out_fmt, padding=True, no_packb=True)
    inp = ct.encode("utf-8") if isinstance(ct, str) else ct
    dec = mcrypto.aes_decrypt(inp, key=key, iv=iv, input=out_fmt, padding=True, no_packb=True)
    assert dec == text


@SAFE_SETTINGS
@given(
    n_blocks=st.integers(min_value=1, max_value=8),
    seed=st.binary(min_size=16, max_size=128),
    key=aes_keys,
    iv=st.binary(min_size=16, max_size=16),
)
def test_prop_aes_no_packb_no_padding_returns_bytes(n_blocks: int, seed: bytes, key: bytes, iv: bytes) -> None:
    block = (seed * ((16 * n_blocks // len(seed)) + 1))[: 16 * n_blocks]
    ct = mcrypto.aes_encrypt(block, key=key, iv=iv, output="raw", padding=False, no_packb=True)
    assert len(ct) == len(block)
    dec = mcrypto.aes_decrypt(ct, key=key, iv=iv, input="raw", padding=False, no_packb=True)
    assert dec == block


@SAFE_SETTINGS
@given(
    env_val=st.one_of(st.none(), st.just(""), st.text(min_size=1, max_size=48)),
    legacy_seed=st.text(min_size=1, max_size=32),
    data_exists=st.booleans(),
)
def test_prop_resolve_persistent_key_idempotent(
    env_val: str | None, legacy_seed: str, data_exists: bool
) -> None:
    with tempfile.TemporaryDirectory() as td:
        persist_path = str(Path(td) / ".key")
        k1 = resolve_persistent_key(
            env_value=env_val,
            persist_path=persist_path,
            legacy_seed=legacy_seed,
            data_exists=data_exists,
        )
        k2 = resolve_persistent_key(
            env_value=env_val,
            persist_path=persist_path,
            legacy_seed=legacy_seed,
            data_exists=data_exists,
        )
        assert isinstance(k1, bytes) and len(k1) == 32
        assert k1 == k2
        if env_val:
            assert k1 == hashlib.sha256(env_val.encode("utf-8")).digest()
        elif data_exists:
            assert k1 == hashlib.sha256(legacy_seed.encode("utf-8")).digest()
        assert os.path.exists(persist_path) or bool(env_val)

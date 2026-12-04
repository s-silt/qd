"""Compatibility vectors produced by the historical storage and template APIs."""

import pytest

from libs import mcrypto, utils
from libs._utils import crypto


KEY = b"K" * 32
IV = b"I" * 16
PAYLOAD = {"site": "example", "binary": b"\x00\xff"}
CIPHER_IV = "c420fdb9c3cab57761f8e49f5c83221e465f1a2ed22266538de01df812975e949210c410" + IV.hex()
CURRENT = bytes.fromhex("93" + CIPHER_IV + "c410b17e0d347b355b6cc90e82cec2256331")
OLD_HMAC = bytes.fromhex("93" + CIPHER_IV + "c410c178f61e7108bc36ea70e668e2172acc")
OLD_PAIR = bytes.fromhex("92" + CIPHER_IV)


@pytest.mark.parametrize("record", [OLD_PAIR, OLD_HMAC, CURRENT], ids=["legacy-pair", "legacy-hmac", "current"])
def test_persisted_ciphertext_formats(record):
    assert mcrypto.aes_decrypt(record, KEY) == PAYLOAD
    assert crypto.aes_decrypt(record, KEY) == PAYLOAD
    assert mcrypto.aes_encrypt(PAYLOAD, KEY, IV) == CURRENT


def test_historical_password_and_raw_wire_formats():
    record = bytes.fromhex(
        "93c42006f748f0f2f67d87d1dcdf604e7b5a43d86a8e80b0e134d81eadbf1e8829a629"
        "c41073737373737373737373737373737373cd03e8"
    )
    assert mcrypto.password_hash("fixture", salt=b"s" * 16, iterations=1000) == record
    assert mcrypto.password_hash("fixture", salt=record) == record
    encoded = "7e+8wIZPMC03m4wWobUjvQ==\n"
    assert utils._aes_encrypt("données", KEY.decode(), iv=IV) == encoded
    assert crypto._aes_decrypt(encoded, KEY.decode(), iv=IV.decode()) == "données"


def test_crypto_imports_share_state(monkeypatch):
    assert mcrypto.aes_encrypt is crypto.aes_encrypt
    assert mcrypto.PasslibHash is crypto.PasslibHash
    assert utils.get_hash is crypto.get_hash
    marker = object()
    monkeypatch.setattr(mcrypto, "PASSLIB_AVAILABLE", marker)
    assert crypto.PASSLIB_AVAILABLE is marker

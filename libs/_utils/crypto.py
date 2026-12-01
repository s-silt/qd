#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Crypto / encoding / hashing helpers extracted from libs/utils.py
# pylint: disable=broad-exception-raised

import base64
import hashlib
import hmac
import secrets
import time
import uuid
from binascii import (a2b_base64, a2b_hex, a2b_qp, a2b_uu, b2a_base64, b2a_hex,
                      b2a_qp, b2a_uu, crc32, crc_hqx)
from hashlib import sha1
from typing import Optional, Union

from Crypto.Cipher import AES

from libs.convert import to_bytes, to_native, to_text
from libs.mcrypto import aes_decrypt, aes_encrypt, passlib_or_crypt

try:
    from hashlib import md5 as _md5  # pylint: disable=ungrouped-imports
except ImportError:
    # Assume we're running in FIPS mode here
    _md5 = None  # type: ignore

# Re-export binascii names so callers can grab them from crypto too
__all__ = [
    'a2b_base64', 'a2b_hex', 'a2b_qp', 'a2b_uu',
    'b2a_base64', 'b2a_hex', 'b2a_qp', 'b2a_uu',
    'crc32', 'crc_hqx',
    'secure_hash_s', 'md5string', 'get_hash', 'get_encrypted_password',
    'b64encode', 'b64decode',
    'to_uuid',
    'switch_mode', '_aes_encrypt', '_aes_decrypt',
    'hmac_sha256', 'hmac_sha512', 'aes_gcm_encrypt', 'rsa_encrypt',
    'uuid4', 'timestamp_ms', 'nonce',
]


def secure_hash_s(value, hash_func=sha1):
    ''' Return a secure hash hex digest of data. '''

    digest = hash_func()
    value = to_bytes(value, errors='surrogate_or_strict')
    digest.update(value)
    return digest.hexdigest()


def md5string(value):
    if _md5 is None:
        raise ValueError('MD5 not available. Possibly running in FIPS mode')
    return secure_hash_s(value, _md5)


def get_hash(value, hashtype='sha1'):
    try:
        h = hashlib.new(hashtype)
    except Exception as e:
        # hash is not supported?
        raise e

    h.update(to_bytes(value, errors='surrogate_or_strict'))
    return h.hexdigest()


def get_encrypted_password(password, hashtype='sha512', salt=None, salt_size=None, rounds=None, ident=None):
    passlib_mapping = {
        'md5': 'md5_crypt',
        'blowfish': 'bcrypt',
        'sha256': 'sha256_crypt',
        'sha512': 'sha512_crypt',
    }

    hashtype = passlib_mapping.get(hashtype, hashtype)
    return passlib_or_crypt(password, hashtype, salt=salt, salt_size=salt_size, rounds=rounds, ident=ident)


def b64encode(value, encoding='utf-8'):
    return to_text(base64.b64encode(to_bytes(value, encoding=encoding, errors='surrogate_or_strict')))


def b64decode(value, encoding='utf-8'):
    return to_text(base64.b64decode(to_bytes(value, errors='surrogate_or_strict')), encoding=encoding)


def to_uuid(value, namespace=uuid.NAMESPACE_URL):
    uuid_namespace = namespace
    if not isinstance(uuid_namespace, uuid.UUID):
        try:
            uuid_namespace = uuid.UUID(namespace)
        except (AttributeError, ValueError) as e:
            raise Exception(f"Invalid value '{to_native(namespace)}' for 'namespace': {to_native(e)}") from e
    # uuid.uuid5() requires bytes on Python 2 and bytes or text or Python 3
    return to_text(uuid.uuid5(uuid_namespace, to_native(value, errors='surrogate_or_strict')))


def switch_mode(mode):
    mode = mode.upper()
    if mode == 'CBC':
        return AES.MODE_CBC
    elif mode == 'ECB':
        return AES.MODE_ECB
    elif mode == 'CFB':
        return AES.MODE_CFB
    elif mode == 'OFB':
        return AES.MODE_OFB
    elif mode == 'CTR':
        return AES.MODE_CTR
    elif mode == 'OPENPGP':
        return AES.MODE_OPENPGP
    elif mode == 'GCM':
        return AES.MODE_GCM
    elif mode == 'CCM':
        return AES.MODE_CCM
    elif mode == 'SIV':
        return AES.MODE_SIV
    elif mode == 'OCB':
        return AES.MODE_OCB
    elif mode == 'EAX':
        return AES.MODE_EAX
    else:
        raise Exception(f'Invalid AES mode: {mode}')


def _aes_encrypt(word: str, key: str, mode='CBC', iv: Union[str, bytes, None] = None, output_format='base64', padding=True, padding_style='pkcs7', no_packb=True):
    if key is None:
        raise Exception('key is required')
    if isinstance(iv, str):
        iv = iv.encode("utf-8")
    mode = switch_mode(mode)
    return aes_encrypt(word.encode("utf-8"), key.encode("utf-8"), mode=mode, iv=iv, output=output_format, padding=padding, padding_style=padding_style, no_packb=no_packb)


def _aes_decrypt(word: str, key: str, mode='CBC', iv: Union[str, bytes, None] = None, input_format='base64', padding=True, padding_style='pkcs7', no_packb=True):
    if key is None:
        raise Exception('key is required')
    if isinstance(iv, str):
        iv = iv.encode("utf-8")
    mode = switch_mode(mode)
    return aes_decrypt(word.encode("utf-8"), key.encode("utf-8"), mode=mode, iv=iv, input=input_format, padding=padding, padding_style=padding_style, no_packb=no_packb)


def _format_digest(raw: bytes, output: str = 'hex') -> str:
    fmt = (output or 'hex').lower()
    if fmt == 'base64':
        return base64.b64encode(raw).decode('ascii')
    return raw.hex()


def hmac_sha256(msg: Union[str, bytes], key: Union[str, bytes], output: str = 'hex') -> str:
    mac = hmac.new(to_bytes(key), to_bytes(msg), hashlib.sha256).digest()
    return _format_digest(mac, output)


def hmac_sha512(msg: Union[str, bytes], key: Union[str, bytes], output: str = 'hex') -> str:
    mac = hmac.new(to_bytes(key), to_bytes(msg), hashlib.sha512).digest()
    return _format_digest(mac, output)


def aes_gcm_encrypt(
    plaintext: Union[str, bytes],
    key: Union[str, bytes],
    nonce: Union[str, bytes, None] = None,
    aad: Union[str, bytes] = b'',
    output: str = 'base64',
) -> str:
    key_bytes = to_bytes(key)
    nonce_bytes = secrets.token_bytes(12) if nonce is None or nonce == '' else to_bytes(nonce)
    cipher = AES.new(key_bytes, AES.MODE_GCM, nonce=nonce_bytes)
    aad_bytes = to_bytes(aad) if aad else b''
    if aad_bytes:
        cipher.update(aad_bytes)
    ct, tag = cipher.encrypt_and_digest(to_bytes(plaintext))
    return _format_digest(nonce_bytes + ct + tag, output)


def rsa_encrypt(
    plaintext: Union[str, bytes],
    pubkey_pem: Union[str, bytes],
    scheme: str = 'pkcs1_v1_5',
    output: str = 'base64',
) -> str:
    from Crypto.Cipher import PKCS1_OAEP, PKCS1_v1_5
    from Crypto.PublicKey import RSA

    rsa_key = RSA.import_key(to_bytes(pubkey_pem))
    if (scheme or '').lower() in ('oaep', 'pkcs1_oaep'):
        cipher = PKCS1_OAEP.new(rsa_key)
    else:
        cipher = PKCS1_v1_5.new(rsa_key)
    ct = cipher.encrypt(to_bytes(plaintext))
    return _format_digest(ct, output)


def uuid4() -> str:
    return str(uuid.uuid4())


def timestamp_ms() -> int:
    return int(time.time() * 1000)


def nonce(length: int = 16) -> str:
    n = max(1, min(int(length), 256))
    return secrets.token_hex((n + 1) // 2)[:n]


def totp(
    secret: Union[str, bytes],
    digits: int = 6,
    period: int = 30,
    timestamp: Optional[float] = None,
) -> str:
    """Generate RFC 6238 TOTP code from a Base32 shared secret."""
    raw = to_text(secret).strip().replace(" ", "").replace("-", "").upper()
    if not raw:
        raise ValueError("TOTP secret is empty")
    padded = raw + "=" * (-len(raw) % 8)
    key = base64.b32decode(padded, casefold=True)
    step = max(1, int(period))
    ts = time.time() if timestamp is None else float(timestamp)
    counter = int(ts // step)
    msg = counter.to_bytes(8, "big")
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = (
        ((digest[offset] & 0x7F) << 24)
        | ((digest[offset + 1] & 0xFF) << 16)
        | ((digest[offset + 2] & 0xFF) << 8)
        | (digest[offset + 3] & 0xFF)
    )
    d = max(4, min(int(digits), 10))
    return f"{binary % (10 ** d):0{d}d}"

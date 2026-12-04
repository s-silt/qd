"""Storage encryption, password records, and the crypto filters used by QD templates."""

import base64
import hashlib
import hmac
import os
import random
import re
import secrets
import string
import sys
import time
import uuid
from binascii import (a2b_base64, a2b_hex, a2b_qp, a2b_uu, b2a_base64, b2a_hex,
                      b2a_qp, b2a_uu, crc32, crc_hqx)
from collections import namedtuple
from hashlib import sha1
from typing import Optional, Union

import umsgpack
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

import config
from libs.convert import to_bytes, to_native, to_text

try:
    from hashlib import md5 as _md5  # pylint: disable=ungrouped-imports
except ImportError:
    # Assume we're running in FIPS mode here
    _md5 = None  # type: ignore

# The legacy mcrypto module had no __all__; its public imports were also
# available to wildcard callers. Keep those names alongside the filter API.
__all__ = [
    "aes_decrypt", "aes_encrypt", "password_hash", "legacy_client_verifier",
    "random_password", "random_salt", "passlib_or_crypt", "BaseHash", "CryptHash", "PasslibHash",
    "DEFAULT_PASSWORD_LENGTH", "ASCII_LOWERCASE", "ASCII_UPPERCASE", "ASCII_LETTERS",
    "DIGITS", "DEFAULT_PASSWORD_CHARS", "PASSLIB_E", "CRYPT_E", "HAS_CRYPT", "PASSLIB_AVAILABLE",
    "passlib", "HasRawSalt", "PrefixWrapper", "bcrypt64", "Crypto", "AES", "pad", "unpad",
    "base64", "hashlib", "hmac", "os", "random", "re", "string", "sys", "namedtuple",
    "umsgpack", "config", "to_bytes", "to_text",
    "a2b_base64", "a2b_hex", "a2b_qp", "a2b_uu", "b2a_base64", "b2a_hex", "b2a_qp",
    "b2a_uu", "crc32", "crc_hqx", "secure_hash_s", "md5string", "get_hash",
    "get_encrypted_password", "b64encode", "b64decode", "to_uuid", "switch_mode",
    "_aes_encrypt", "_aes_decrypt", "hmac_sha256", "hmac_sha512", "aes_gcm_encrypt",
    "rsa_encrypt", "uuid4", "timestamp_ms", "nonce", "totp",
]


def _legacy_tag(key: bytes, data: bytes) -> bytes:
    return hmac.digest(key, data, hashlib.sha256)[:16]


def _compute_tag(key: bytes, data: bytes) -> bytes:
    """Fast 16-byte keyed MAC; uses OpenSSL BLAKE2s when key fits 32B else HMAC-SHA256."""
    if 0 < len(key) <= 32:
        return hashlib.blake2s(data, key=key, digest_size=16).digest()
    return _legacy_tag(key, data)


def _cipher(key, mode, iv):
    if mode in (AES.MODE_ECB, AES.MODE_CTR):
        return AES.new(key, mode)
    return AES.new(key, mode, iv)


def password_hash(word, salt=None, iterations=config.pbkdf2_iterations):
    if salt is None:
        salt = os.urandom(16)
    elif len(salt) > 16:
        _, salt, iterations = umsgpack.unpackb(salt)

    word = umsgpack.packb(word)

    rawhash = hashlib.pbkdf2_hmac('sha1', word, salt, iterations, 32)

    return umsgpack.packb([rawhash, salt, iterations])


def legacy_client_verifier(password, password_record):
    """PBKDF2 verifier for clients whose wire credential is a hex MD5 digest."""
    wire_credential = hashlib.md5(password.encode('utf-8')).hexdigest()
    return password_hash(wire_credential, password_record)


def aes_encrypt(word, key=config.aes_key, iv=None, output='base64', padding=True, padding_style='pkcs7', mode=AES.MODE_CBC, no_packb=False):
    if iv is None:
        iv = os.urandom(16)

    if not no_packb:
        word = umsgpack.packb(word)

    if padding:
        word = pad(word, AES.block_size, padding_style)

    ciphertext = _cipher(key, mode, iv).encrypt(word)
    if no_packb:
        output = output.lower()
        if output == 'base64':
            return base64.encodebytes(ciphertext).decode('utf-8')
        elif output == 'hex':
            return ciphertext.hex()
        return ciphertext
    mac = _compute_tag(bytes(key), (iv or b'') + ciphertext)
    return umsgpack.packb([ciphertext, iv, mac])


def aes_decrypt(word, key=config.aes_key, iv=None, input='base64', padding=True, padding_style='pkcs7', mode=AES.MODE_CBC, no_packb=False):
    if iv is None and not no_packb:
        unpacked = umsgpack.unpackb(word)
        if len(unpacked) == 3:
            word, iv, mac = unpacked
            key_bytes = bytes(key)
            data = (iv or b'') + word
            expected_mac = _compute_tag(key_bytes, data)
            if not hmac.compare_digest(expected_mac, mac):
                # Fallback check in case ciphertext was authenticated with HMAC-SHA256
                if not hmac.compare_digest(_legacy_tag(key_bytes, data), mac):
                    raise ValueError('Invalid ciphertext authentication tag')
        else:
            word, iv = unpacked

    if no_packb:
        input = input.lower()
        if input == 'base64':
            word = base64.decodebytes(word)
        elif input == 'hex':
            word = a2b_hex(word)

    plaintext = _cipher(key, mode, iv).decrypt(word)
    if padding:
        plaintext = unpad(plaintext, AES.block_size, padding_style)
    if no_packb:
        return plaintext.decode('utf-8') if padding else plaintext
    return umsgpack.unpackb(plaintext)


DEFAULT_PASSWORD_LENGTH = 20
ASCII_LOWERCASE = string.ascii_lowercase
ASCII_UPPERCASE = string.ascii_uppercase
ASCII_LETTERS = ASCII_LOWERCASE + ASCII_UPPERCASE
DIGITS = string.digits
DEFAULT_PASSWORD_CHARS = to_text(ASCII_LETTERS + DIGITS + ".,:-_", errors='strict')  # characters included in auto-generated passwords
PASSLIB_E = CRYPT_E = None
HAS_CRYPT = False
PASSLIB_AVAILABLE = None
passlib = None  # type: ignore
HasRawSalt = PrefixWrapper = bcrypt64 = None  # type: ignore


def _ensure_passlib() -> bool:
    global PASSLIB_AVAILABLE, PASSLIB_E, passlib, HasRawSalt, PrefixWrapper, bcrypt64
    if PASSLIB_AVAILABLE is not None:
        return bool(PASSLIB_AVAILABLE)
    try:
        import passlib as _pl  # type: ignore
        import passlib.hash  # type: ignore
        from passlib.utils.handlers import HasRawSalt as _HRS, PrefixWrapper as _PW  # type: ignore
        try:
            from passlib.utils.binary import bcrypt64 as _b64  # type: ignore
        except ImportError:
            from passlib.utils import bcrypt64 as _b64  # type: ignore
        passlib = _pl
        HasRawSalt = _HRS
        PrefixWrapper = _PW
        bcrypt64 = _b64
        PASSLIB_AVAILABLE = True
    except Exception as e:
        PASSLIB_E = e
        PASSLIB_AVAILABLE = False
    return bool(PASSLIB_AVAILABLE)

try:
    import Crypto
    HAS_CRYPT = True
except Exception as e:
    CRYPT_E = e


def random_password(length=DEFAULT_PASSWORD_LENGTH, chars=DEFAULT_PASSWORD_CHARS, seed=None):
    '''Return a random password string of length containing only chars

    :kwarg length: The number of characters in the new password.  Defaults to 20.
    :kwarg chars: The characters to choose from.  The default is all ascii
        letters, ascii digits, and these symbols ``.,:-_``
    '''
    if not isinstance(chars, str):
        raise Exception(f'{chars} ({type(chars)}) is not a text_type')

    random_generator = random.SystemRandom() if seed is None else random.Random(seed)
    return ''.join(random_generator.choice(chars) for dummy in range(length))


def random_salt(length=8):
    """Return a salt from the ASCII crypt alphabet."""
    salt_chars = ASCII_LETTERS + DIGITS + './'
    return random_password(length=length, chars=salt_chars)


class BaseHash(object):
    algo = namedtuple('algo', ['crypt_id', 'salt_size', 'implicit_rounds', 'salt_exact', 'implicit_ident'])
    algorithms = {
        'md5_crypt': algo(crypt_id='1', salt_size=8, implicit_rounds=None, salt_exact=False, implicit_ident=None),
        'bcrypt': algo(crypt_id='2b', salt_size=22, implicit_rounds=12, salt_exact=True, implicit_ident='2b'),
        'sha256_crypt': algo(crypt_id='5', salt_size=16, implicit_rounds=535000, salt_exact=False, implicit_ident=None),
        'sha512_crypt': algo(crypt_id='6', salt_size=16, implicit_rounds=656000, salt_exact=False, implicit_ident=None),
    }

    def __init__(self, algorithm):
        self.algorithm = algorithm


class CryptHash(BaseHash):
    def __init__(self, algorithm):
        super(CryptHash, self).__init__(algorithm)

        if not HAS_CRYPT:
            raise Exception("crypt.crypt cannot be used as the 'crypt' python library is not installed or is unusable.", orig_exc=CRYPT_E)

        if sys.platform.startswith('darwin'):
            raise Exception("crypt.crypt not supported on Mac OS X/Darwin, install passlib python module")

        if algorithm not in self.algorithms:
            raise Exception(f"crypt.crypt does not support '{self.algorithm}' algorithm")
        self.algo_data = self.algorithms[algorithm]

    def hash(self, secret, salt=None, salt_size=None, rounds=None, ident=None):
        salt = self._salt(salt, salt_size)
        rounds = self._rounds(rounds)
        ident = self._ident(ident)
        return self._hash(secret, salt, rounds, ident)

    def _salt(self, salt, salt_size):
        salt_size = salt_size or self.algo_data.salt_size
        ret = salt or random_salt(salt_size)
        if re.search(r'[^./0-9A-Za-z]', ret):
            raise Exception("invalid characters in salt")
        if (self.algo_data.salt_exact and len(ret) != self.algo_data.salt_size) or (not self.algo_data.salt_exact and len(ret) > self.algo_data.salt_size):
            raise Exception("invalid salt size")
        return ret

    def _rounds(self, rounds):
        return None if rounds == self.algo_data.implicit_rounds else rounds

    def _ident(self, ident):
        if not ident:
            return self.algo_data.crypt_id
        if self.algorithm == 'bcrypt':
            return ident
        return None

    def _hash(self, secret, salt, rounds, ident):
        saltstring = f"${ident}" if ident else ""
        if rounds:
            saltstring += f"$rounds={rounds}"

        saltstring += f"${salt}"

        # Older backends return None for an invalid salt; newer ones raise OSError.
        try:
            result = Crypto.crypt(secret, saltstring)  # pylint: disable=no-member
            orig_exc = None
        except OSError as e:
            result = None
            orig_exc = e

        if not result:
            raise Exception(
                f"crypt.crypt does not support '{self.algorithm}' algorithm"  ,
                orig_exc=orig_exc,
            )

        return result


class PasslibHash(BaseHash):
    def __init__(self, algorithm):
        super(PasslibHash, self).__init__(algorithm)

        if not _ensure_passlib():
            raise Exception(f"passlib must be installed and usable to hash with '{algorithm}'" , orig_exc=PASSLIB_E)

        try:
            self.crypt_algo = getattr(passlib.hash, algorithm)
        except Exception as e:
            raise Exception(f"passlib does not support '{algorithm}' algorithm") from e

    def hash(self, secret, salt=None, salt_size=None, rounds=None, ident=None):
        salt = self._clean_salt(salt)
        rounds = self._clean_rounds(rounds)
        ident = self._clean_ident(ident)
        return self._hash(secret, salt=salt, salt_size=salt_size, rounds=rounds, ident=ident)

    def _clean_ident(self, ident):
        if not ident:
            data = self.algorithms.get(self.algorithm)
            return data.implicit_ident if data else None
        return ident if self.algorithm == 'bcrypt' else None

    def _clean_salt(self, salt):
        if not salt:
            return None
        elif issubclass(self.crypt_algo.wrapped if isinstance(self.crypt_algo, PrefixWrapper) else self.crypt_algo, HasRawSalt):
            ret = to_bytes(salt, encoding='ascii', errors='strict')
        else:
            ret = to_text(salt, encoding='ascii', errors='strict')

        # Ensure the salt has the correct padding
        if self.algorithm == 'bcrypt':
            ret = bcrypt64.repair_unused(ret)

        return ret

    def _clean_rounds(self, rounds):
        algo_data = self.algorithms.get(self.algorithm)
        return rounds or (algo_data.implicit_rounds if algo_data else None)

    def _hash(self, secret, salt, salt_size, rounds, ident):
        options = dict(salt=salt, salt_size=salt_size, rounds=rounds, ident=ident)
        settings = {name: value for name, value in options.items() if value}

        # starting with passlib 1.7 'using' and 'hash' should be used instead of 'encrypt'
        if hasattr(self.crypt_algo, 'hash'):
            result = self.crypt_algo.using(**settings).hash(secret)
        elif hasattr(self.crypt_algo, 'encrypt'):
            result = self.crypt_algo.encrypt(secret, **settings)
        else:
            raise Exception(f"installed passlib version {passlib.__version__} not supported")

        if not result:
            raise Exception(f"failed to hash with algorithm '{self.algorithm}'")

        return to_text(result, errors='strict')


def passlib_or_crypt(secret, algorithm, salt=None, salt_size=None, rounds=None, ident=None):
    if _ensure_passlib():
        backend = PasslibHash
    elif HAS_CRYPT:
        backend = CryptHash
    else:
        raise Exception("Unable to encrypt nor hash, either crypt or passlib must be installed.", orig_exc=CRYPT_E)
    return backend(algorithm).hash(secret, salt=salt, salt_size=salt_size, rounds=rounds, ident=ident)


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
    return secure_hash_s(value, lambda: hashlib.new(hashtype))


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
    if mode in ('CBC', 'ECB', 'CFB', 'OFB', 'CTR', 'OPENPGP', 'GCM', 'CCM', 'SIV', 'OCB', 'EAX'):
        return getattr(AES, 'MODE_' + mode)
    raise Exception(f'Invalid AES mode: {mode}')


def _template_cipher_args(word, key, mode, iv):
    if key is None:
        raise Exception('key is required')
    if isinstance(iv, str):
        iv = iv.encode("utf-8")
    return word.encode("utf-8"), key.encode("utf-8"), switch_mode(mode), iv


def _aes_encrypt(word: str, key: str, mode='CBC', iv: Union[str, bytes, None] = None, output_format='base64', padding=True, padding_style='pkcs7', no_packb=True):
    plaintext, key, mode, iv = _template_cipher_args(word, key, mode, iv)
    return aes_encrypt(plaintext, key, mode=mode, iv=iv, output=output_format,
                       padding=padding, padding_style=padding_style, no_packb=no_packb)


def _aes_decrypt(word: str, key: str, mode='CBC', iv: Union[str, bytes, None] = None, input_format='base64', padding=True, padding_style='pkcs7', no_packb=True):
    ciphertext, key, mode, iv = _template_cipher_args(word, key, mode, iv)
    return aes_decrypt(ciphertext, key, mode=mode, iv=iv, input=input_format,
                       padding=padding, padding_style=padding_style, no_packb=no_packb)


def _format_digest(raw: bytes, output: str = 'hex') -> str:
    fmt = (output or 'hex').lower()
    if fmt == 'base64':
        return base64.b64encode(raw).decode('ascii')
    return raw.hex()


def _hmac_digest(msg, key, algorithm, output):
    return _format_digest(hmac.digest(to_bytes(key), to_bytes(msg), algorithm), output)


def hmac_sha256(msg: Union[str, bytes], key: Union[str, bytes], output: str = 'hex') -> str:
    return _hmac_digest(msg, key, hashlib.sha256, output)


def hmac_sha512(msg: Union[str, bytes], key: Union[str, bytes], output: str = 'hex') -> str:
    return _hmac_digest(msg, key, hashlib.sha512, output)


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
    binary = int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff
    d = max(4, min(int(digits), 10))
    return f"{binary % (10 ** d):0{d}d}"

# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-07 17:36:17

import time

import umsgpack
from Crypto.Hash import MD5
from sqlalchemy import VARBINARY, Column, Integer, String, text
from sqlalchemy.dialects.mysql import INTEGER, TINYINT

import db.basedb as basedb
from db.basedb import AlchemyMixin, BaseDB, config, singleflight_call
from libs import mcrypto as crypto
from libs import utils

_USERKEY_CACHE: dict[tuple[int, int], bytes] = {}
_USER_ROW_CACHE: dict[tuple[int, int, tuple | None], dict] = {}
_EMPTY_LIST_ENC_CACHE: dict[tuple[int, int], bytes] = {}
_INFLIGHT_KEYS: dict[tuple[int, int], object] = {}
_INFLIGHT_ROWS: dict[tuple[int, int, tuple | None], object] = {}


def _epoch() -> int:
    return id(basedb.engine)


def _mark_dirty(sql_session, uid: int) -> None:
    if sql_session is not None and sql_session.in_transaction():
        dirty = getattr(sql_session, '_qd_dirty_users', None)
        if dirty is None:
            dirty = set()
            setattr(sql_session, '_qd_dirty_users', dirty)
        dirty.add(uid)


def _is_dirty(sql_session, uid: int) -> bool:
    if sql_session is not None and sql_session.in_transaction():
        dirty = getattr(sql_session, '_qd_dirty_users', None)
        return bool(dirty and uid in dirty)
    return False


def _invalidate_user_cache(uid, sql_session=None) -> None:
    try:
        key_id = int(uid)
    except (TypeError, ValueError):
        return
    ep = _epoch()
    _USERKEY_CACHE.pop((ep, key_id), None)
    _EMPTY_LIST_ENC_CACHE.pop((ep, key_id), None)
    for k in [k for k in _USER_ROW_CACHE if k[0] == ep and k[1] == key_id]:
        _USER_ROW_CACHE.pop(k, None)
    _mark_dirty(sql_session, key_id)


class User(BaseDB, AlchemyMixin):
    '''
    User DB

    id, email, email_verified, password, userkey, nickname, role, ctime, mtime, atime, cip, mip, aip
    '''
    __tablename__ = 'user'

    id = Column(Integer, primary_key=True)
    email = Column(String(256), nullable=False, unique=True, index=True)
    email_verified = Column(TINYINT(1), nullable=False, server_default=text("'0'"))
    password = Column(VARBINARY(128), nullable=False)
    password_md5 = Column(VARBINARY(128), nullable=False, server_default=text("''"))
    userkey = Column(VARBINARY(128), nullable=False)
    ctime = Column(INTEGER, nullable=False)
    mtime = Column(INTEGER, nullable=False)
    atime = Column(INTEGER, nullable=False)
    cip = Column(VARBINARY(16), nullable=False)
    mip = Column(VARBINARY(16), nullable=False)
    aip = Column(VARBINARY(16), nullable=False)
    skey = Column(String(128), nullable=False, server_default=text("''"))
    barkurl = Column(String(128), nullable=False, server_default=text("''"))
    wxpusher = Column(String(128), nullable=False, server_default=text("''"))
    noticeflg = Column(INTEGER, nullable=False, server_default=text("'1'"))
    logtime = Column(String(1024), nullable=False, server_default=text('\'{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}\''))
    status = Column(String(1024), nullable=False, server_default=text("'Enable'"))
    diypusher = Column(String(1024), nullable=False, server_default=text("''"))
    qywx_token = Column(String(1024), nullable=False, server_default=text("''"))
    tg_token = Column(String(1024), nullable=False, server_default=text("''"))
    dingding_token = Column(String(1024), nullable=False, server_default=text("''"))
    qywx_webhook = Column(String(1024), nullable=False, server_default=text("''"))
    push_batch = Column(String(1024), nullable=False, server_default=text('\'{"sw":false,"time":0,"delta":86400}\''))
    nickname = Column(String(64), unique=True, index=True)
    role = Column(String(128))

    class UserDBException(Exception):
        pass

    class NoUserException(UserDBException):
        pass

    class DeplicateUser(UserDBException):
        pass

    class UserNameError(UserDBException):
        pass

    @staticmethod
    def check_nickname(nickname):
        if isinstance(nickname, str):
            nickname = nickname.encode('utf8')
        return len(nickname) < 64

    async def add(self, email, password, ip, sql_session=None):
        user = await self.get(email=email, fields=('id',), sql_session=sql_session)
        if user is not None:
            raise self.DeplicateUser('duplicate username')

        now = time.time()
        if isinstance(ip, str):
            ip_version = utils.is_ip(ip)
            ip = utils.ip2varbinary(ip, ip_version)
        userkey = umsgpack.unpackb(crypto.password_hash(password))[0]

        pw_hash = crypto.password_hash(password)
        password_md5_hash = crypto.password_hash(MD5.new(password.encode('utf-8')).hexdigest(), pw_hash)

        insert = dict(
            email=email,
            email_verified=0,
            password=crypto.aes_encrypt(pw_hash, userkey),
            userkey=crypto.aes_encrypt(userkey),
            nickname=None,
            role=None,
            ctime=now,
            mtime=now,
            atime=now,
            cip=ip,
            mip=ip,
            aip=ip,
            password_md5=password_md5_hash,
        )
        return await self._insert(User(**insert), sql_session=sql_session)

    async def challenge(self, email, password, sql_session=None):
        user = await self.get(email=email, fields=('id', 'password'), sql_session=sql_session)
        if user is None:
            return False
        pw_hash = await self.decrypt(user['id'], user['password'], sql_session=sql_session)
        return pw_hash == crypto.password_hash(password, pw_hash)

    async def challenge_md5(self, email, password_md5, sql_session=None):
        user = await self.get(email=email, fields=('id', 'password', 'password_md5'), sql_session=sql_session)
        if user is not None and user['password_md5'] != '':
            pw_hash = await self.decrypt(user['id'], user['password'], sql_session=sql_session)
            if crypto.password_hash(password_md5, pw_hash) == user['password_md5']:
                return True
        return False

    async def mod(self, id, sql_session=None, **kwargs):
        assert 'id' not in kwargs, 'id not modifiable'
        assert 'email' not in kwargs, 'email not modifiable'
        assert 'userkey' not in kwargs, 'userkey not modifiable'

        if 'password' in kwargs:
            raw_password = kwargs['password']
            pw_hash = crypto.password_hash(raw_password)
            kwargs['password'] = await self.encrypt(id, pw_hash, sql_session=sql_session)
            if 'password_md5' not in kwargs and isinstance(raw_password, str):
                kwargs['password_md5'] = crypto.password_hash(
                    MD5.new(raw_password.encode('utf-8')).hexdigest(), pw_hash
                )

        if 'token' in kwargs:
            kwargs['token'] = await self.encrypt(id, crypto.password_hash(kwargs['token']), sql_session=sql_session)

        result = await self._crud_mod(User, User.id == id, sql_session=sql_session, **kwargs)
        _invalidate_user_cache(id, sql_session)
        return result

    async def __getuserkey(self, id, sql_session=None):
        ep = _epoch()
        try:
            uid = int(id)
        except (TypeError, ValueError):
            uid = id
        if isinstance(uid, int) and not _is_dirty(sql_session, uid):
            ck = (ep, uid)
            cached = _USERKEY_CACHE.get(ck)
            if cached is not None:
                return cached

            async def _load_key():
                row = await self.get(id=id, fields=('userkey',), sql_session=sql_session)
                key = crypto.aes_decrypt(row['userkey'])
                if not _is_dirty(sql_session, uid):
                    if len(_USERKEY_CACHE) >= 4096:
                        _USERKEY_CACHE.clear()
                    _USERKEY_CACHE[ck] = key
                return key

            return await singleflight_call(_INFLIGHT_KEYS, ck, _load_key)
        row = await self.get(id=id, fields=('userkey',), sql_session=sql_session)
        return crypto.aes_decrypt(row['userkey'])

    async def encrypt(self, id, data, sql_session=None):
        if data == [] and isinstance(data, list) and id:
            try:
                ck = (_epoch(), int(id))
            except (TypeError, ValueError):
                ck = None
            if ck is not None and not _is_dirty(sql_session, ck[1]):
                cached_blob = _EMPTY_LIST_ENC_CACHE.get(ck)
                if cached_blob is not None:
                    return cached_blob
                userkey = await self.__getuserkey(id, sql_session=sql_session)
                blob = crypto.aes_encrypt([], userkey)
                if len(_EMPTY_LIST_ENC_CACHE) >= 4096:
                    _EMPTY_LIST_ENC_CACHE.clear()
                _EMPTY_LIST_ENC_CACHE[ck] = blob
                return blob
        userkey = await self.__getuserkey(id, sql_session=sql_session) if id else config.aes_key
        try:
            return crypto.aes_encrypt(data, userkey)
        except Exception as exc:
            raise self.UserDBException('encrypt error') from exc

    async def decrypt(self, id, data, sql_session=None):
        userkey = await self.__getuserkey(id, sql_session=sql_session) if id else config.aes_key
        try:
            tmp = crypto.aes_decrypt(data, userkey)
            if isinstance(tmp, dict):
                return {
                    (k.decode('utf-8') if isinstance(k, bytes) else k): v
                    for k, v in tmp.items()
                }
            return tmp
        except Exception as exc:
            raise self.UserDBException('decrypt error') from exc

    async def get(self, id=None, email=None, fields=None, one_or_none=False, first=True, to_dict=True, sql_session=None):
        if id is not None and not email:
            can_cache = to_dict and not one_or_none and first
            uid = int(id) if str(id).isdigit() else None
            if can_cache and uid is not None and not _is_dirty(sql_session, uid):
                ck = (_epoch(), uid, tuple(fields) if fields is not None else None)
                cached = _USER_ROW_CACHE.get(ck)
                if cached is not None:
                    return dict(cached)

                async def _load_row():
                    res = await self._crud_get(
                        User, User.id == id, fields=fields, one_or_none=one_or_none,
                        first=first, to_dict=to_dict, sql_session=sql_session,
                    )
                    if res is not None and not _is_dirty(sql_session, uid):
                        if len(_USER_ROW_CACHE) >= 4096:
                            _USER_ROW_CACHE.clear()
                        _USER_ROW_CACHE[ck] = dict(res)
                    return res

                res = await singleflight_call(_INFLIGHT_ROWS, ck, _load_row)
                return dict(res) if res is not None else None
            return await self._crud_get(
                User, User.id == id, fields=fields, one_or_none=one_or_none,
                first=first, to_dict=to_dict, sql_session=sql_session,
            )
        if email:
            return await self._crud_get(
                User, User.email == email, fields=fields, one_or_none=one_or_none,
                first=first, to_dict=to_dict, sql_session=sql_session,
            )
        raise self.UserDBException('get user need id or email')

    async def list(self, fields=None, limit=None, to_dict=True, sql_session=None, **kwargs):
        return await self._crud_list(
            User, fields=fields, limit=limit, to_dict=to_dict, sql_session=sql_session, **kwargs
        )

    def delete(self, id, sql_session=None):
        _invalidate_user_cache(id, sql_session)
        return self._crud_delete(User, User.id == id, sql_session=sql_session)

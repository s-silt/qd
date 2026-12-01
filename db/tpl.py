#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-07 22:27:07

import time

from sqlalchemy import INTEGER, Column, Integer, String, Text, text
from sqlalchemy.dialects.mysql import MEDIUMBLOB, TINYINT

import db.basedb as basedb
from db.basedb import AlchemyMixin, BaseDB, singleflight_call

_TPL_ROW_CACHE: dict[tuple[int, int, tuple | None], dict] = {}
_INFLIGHT_TPLS: dict[tuple[int, int, tuple | None], object] = {}


def _epoch() -> int:
    return id(basedb.engine)


def _invalidate_tpl_cache(tpl_id, sql_session=None) -> None:
    try:
        tid = int(tpl_id)
    except (TypeError, ValueError):
        return
    ep = _epoch()
    for k in [k for k in _TPL_ROW_CACHE if k[0] == ep and k[1] == tid]:
        _TPL_ROW_CACHE.pop(k, None)
    if sql_session is not None and sql_session.in_transaction():
        dirty = getattr(sql_session, '_qd_dirty_tpls', None)
        if dirty is None:
            dirty = set()
            setattr(sql_session, '_qd_dirty_tpls', dirty)
        dirty.add(tid)


def _is_dirty(sql_session, tid: int) -> bool:
    if sql_session is not None and sql_session.in_transaction():
        dirty = getattr(sql_session, '_qd_dirty_tpls', None)
        return bool(dirty and tid in dirty)
    return False


class Tpl(BaseDB, AlchemyMixin):
    '''
    tpl db

    id, userid, siteurl, sitename, banner, disabled, public, fork, har, tpl, variables, interval, note, ctime, mtime, atime, last_success
    '''
    __tablename__ = 'tpl'

    id = Column(Integer, primary_key=True)
    disabled = Column(TINYINT(1), nullable=False, server_default=text("'0'"))
    public = Column(TINYINT(1), nullable=False, server_default=text("'0'"))
    lock = Column(TINYINT(1), nullable=False, server_default=text("'0'"))
    browser = Column(TINYINT(1), nullable=False, server_default=text("'0'"))
    success_count = Column(INTEGER, nullable=False, server_default=text("'0'"))
    failed_count = Column(INTEGER, nullable=False, server_default=text("'0'"))
    ctime = Column(INTEGER, nullable=False)
    mtime = Column(INTEGER, nullable=False)
    atime = Column(INTEGER, nullable=False)
    updateable = Column(INTEGER, nullable=False, server_default=text("'0'"))
    _groups = Column(String(256), nullable=False, server_default=text("'None'"))
    userid = Column(INTEGER)
    siteurl = Column(String(256))
    sitename = Column(String(128))
    banner = Column(String(1024))
    fork = Column(INTEGER)
    har = Column(MEDIUMBLOB)
    tpl = Column(MEDIUMBLOB)
    variables = Column(Text)
    init_env = Column(Text)
    interval = Column(INTEGER)
    note = Column(String(1024))
    last_success = Column(INTEGER)
    tplurl = Column(String(1024), server_default=text("''"))

    def add(self, userid, har, tpl, variables, init_env, interval=None, sql_session=None, *, browser=False):
        now = time.time()
        insert = dict(
            userid=userid,
            siteurl=None,
            sitename=None,
            banner=None,
            disabled=0,
            public=0,
            browser=browser,
            fork=None,
            har=har,
            tpl=tpl,
            variables=variables,
            init_env=init_env,
            interval=interval,
            ctime=now,
            mtime=now,
            atime=now,
            last_success=None,
        )
        return self._insert(Tpl(**insert), sql_session=sql_session)

    def mod(self, id, sql_session=None, **kwargs):
        _invalidate_tpl_cache(id, sql_session)
        return self._crud_mod(Tpl, Tpl.id == id, sql_session=sql_session, **kwargs)

    async def get(self, id, fields=None, one_or_none=False, first=True, to_dict=True, sql_session=None, *, for_update=False):
        assert id, 'need id'
        tid = int(id) if str(id).isdigit() else None
        can_cache = to_dict and not for_update and not one_or_none and first and tid is not None
        if can_cache and not _is_dirty(sql_session, tid):
            ck = (_epoch(), tid, tuple(fields) if fields is not None else None)
            cached = _TPL_ROW_CACHE.get(ck)
            if cached is not None:
                return dict(cached)

            async def _load_tpl():
                res = await self._crud_get(
                    Tpl, Tpl.id == id, fields=fields, one_or_none=one_or_none,
                    first=first, to_dict=to_dict, for_update=for_update, sql_session=sql_session,
                )
                if res is not None and not _is_dirty(sql_session, tid):
                    if len(_TPL_ROW_CACHE) >= 2048:
                        _TPL_ROW_CACHE.clear()
                    _TPL_ROW_CACHE[ck] = dict(res)
                return res

            res = await singleflight_call(_INFLIGHT_TPLS, ck, _load_tpl)
            return dict(res) if res is not None else None
        return await self._crud_get(
            Tpl, Tpl.id == id, fields=fields, one_or_none=one_or_none,
            first=first, to_dict=to_dict, for_update=for_update, sql_session=sql_session,
        )

    async def incr_success(self, id, sql_session=None):
        now_ts = int(time.time())
        result = await self._execute(
            text('UPDATE tpl SET success_count=success_count+1, last_success=:last_success WHERE id=:id').bindparams(
                id=int(id), last_success=now_ts
            ),
            sql_session=sql_session,
        )
        self._note_incr(id, succ_d=1, fail_d=0, last_success=now_ts)
        return result.rowcount

    async def incr_failed(self, id, sql_session=None):
        result = await self._execute(
            text('UPDATE tpl SET failed_count=failed_count+1 WHERE id=:id').bindparams(id=int(id)),
            sql_session=sql_session,
        )
        self._note_incr(id, succ_d=0, fail_d=1, last_success=None)
        return result.rowcount

    @staticmethod
    def _note_incr(id, succ_d: int = 0, fail_d: int = 0, last_success=None) -> None:
        tid = int(id)
        ep = _epoch()
        for ck, row in list(_TPL_ROW_CACHE.items()):
            if ck[0] == ep and ck[1] == tid:
                if 'success_count' in row and succ_d:
                    row['success_count'] = (row['success_count'] or 0) + succ_d
                if 'failed_count' in row and fail_d:
                    row['failed_count'] = (row['failed_count'] or 0) + fail_d
                if 'last_success' in row and last_success is not None:
                    row['last_success'] = last_success

    async def list(self, fields=None, limit=None, to_dict=True, sql_session=None, **kwargs):
        return await self._crud_list(
            Tpl, fields=fields, limit=limit, to_dict=to_dict, sql_session=sql_session, **kwargs
        )

    def delete(self, id, sql_session=None):
        _invalidate_tpl_cache(id, sql_session)
        return self._crud_delete(Tpl, Tpl.id == id, sql_session=sql_session)

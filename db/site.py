#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 19:53:09

from sqlalchemy import INTEGER, Column, Integer, Text, text

import db.basedb as basedb
from db.basedb import AlchemyMixin, BaseDB, singleflight_call

_SITE_ROW_CACHE: dict[tuple[int, int, tuple | None], dict] = {}
_INFLIGHT_SITES: dict[tuple[int, int, tuple | None], object] = {}


def _epoch() -> int:
    return id(basedb.engine)


def _invalidate_site_cache(site_id, sql_session=None) -> None:
    try:
        sid = int(site_id)
    except (TypeError, ValueError):
        return
    ep = _epoch()
    for k in [k for k in _SITE_ROW_CACHE if k[0] == ep and k[1] == sid]:
        _SITE_ROW_CACHE.pop(k, None)
    if sql_session is not None and sql_session.in_transaction():
        dirty = getattr(sql_session, '_qd_dirty_sites', None)
        if dirty is None:
            dirty = set()
            setattr(sql_session, '_qd_dirty_sites', dirty)
        dirty.add(sid)


def _is_dirty(sql_session, sid: int) -> bool:
    if sql_session is not None and sql_session.in_transaction():
        dirty = getattr(sql_session, '_qd_dirty_sites', None)
        return bool(dirty and sid in dirty)
    return False


class Site(BaseDB, AlchemyMixin):
    '''
    Site db

    regEn
    '''
    __tablename__ = 'site'

    id = Column(Integer, primary_key=True)
    regEn = Column(INTEGER, nullable=False, server_default=text("'1'"))
    MustVerifyEmailEn = Column(INTEGER, nullable=False, server_default=text("'0'"))
    logDay = Column(INTEGER, nullable=False, server_default=text("'365'"))
    repos = Column(Text, nullable=False)

    def add(self, sql_session=None):
        return self._insert(Site(regEn=1), sql_session=sql_session)

    def mod(self, id, sql_session=None, **kwargs):
        assert id, 'need id'
        _invalidate_site_cache(id, sql_session)
        return self._crud_mod(Site, Site.id == id, sql_session=sql_session, **kwargs)

    async def get(self, id, fields=None, one_or_none=False, first=True, to_dict=True, sql_session=None):
        assert id, 'need id'
        sid = int(id) if str(id).isdigit() else None
        can_cache = to_dict and not one_or_none and first and sid is not None
        if can_cache and not _is_dirty(sql_session, sid):
            ck = (_epoch(), sid, tuple(fields) if fields is not None else None)
            cached = _SITE_ROW_CACHE.get(ck)
            if cached is not None:
                return dict(cached)

            async def _load_site():
                res = await self._crud_get(
                    Site, Site.id == id, fields=fields, one_or_none=one_or_none,
                    first=first, to_dict=to_dict, sql_session=sql_session,
                )
                if res is not None and not _is_dirty(sql_session, sid):
                    if len(_SITE_ROW_CACHE) >= 256:
                        _SITE_ROW_CACHE.clear()
                    _SITE_ROW_CACHE[ck] = dict(res)
                return res

            res = await singleflight_call(_INFLIGHT_SITES, ck, _load_site)
            return dict(res) if res is not None else None
        return await self._crud_get(
            Site, Site.id == id, fields=fields, one_or_none=one_or_none,
            first=first, to_dict=to_dict, sql_session=sql_session,
        )

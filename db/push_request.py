#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 20:12:27

import time

from sqlalchemy import INTEGER, Column, Integer, String, text
from sqlalchemy.dialects.mysql import TINYINT

from db.basedb import AlchemyMixin, BaseDB


class PushRequest(BaseDB, AlchemyMixin):
    '''
    push request db

    id, from_tplid, from_userid, to_tplid, to_userid, status, msg, ctime, mtime, atime
    '''
    __tablename__ = 'push_request'

    id = Column(Integer, primary_key=True)
    from_tplid = Column(INTEGER, nullable=False)
    from_userid = Column(INTEGER, nullable=False)
    status = Column(TINYINT, nullable=False, server_default=text("'0'"))
    ctime = Column(INTEGER, nullable=False)
    mtime = Column(INTEGER, nullable=False)
    atime = Column(INTEGER, nullable=False)
    to_tplid = Column(INTEGER)
    to_userid = Column(INTEGER)
    msg = Column(String(1024))

    PENDING = 0
    CANCEL = 1
    REFUSE = 2
    ACCEPT = 3

    class NOTSET(object):
        pass

    def add(self, from_tplid, from_userid, to_tplid, to_userid, msg='', sql_session=None):
        now = time.time()
        insert = dict(
            from_tplid=from_tplid,
            from_userid=from_userid,
            to_tplid=to_tplid,
            to_userid=to_userid,
            status=PushRequest.PENDING,
            msg=msg,
            ctime=now,
            mtime=now,
            atime=now,
        )
        return self._insert(PushRequest(**insert), sql_session=sql_session)

    def mod(self, id, sql_session=None, **kwargs):
        for each in ('id', 'from_tplid', 'from_userid', 'to_userid', 'ctime'):
            assert each not in kwargs, f'{each} not modifiable'
        kwargs['mtime'] = time.time()
        return self._crud_mod(PushRequest, PushRequest.id == id, sql_session=sql_session, **kwargs)

    def get(self, id, fields=None, one_or_none=False, first=True, to_dict=True, sql_session=None):
        assert id, 'need id'
        return self._crud_get(
            PushRequest, PushRequest.id == id, fields=fields, one_or_none=one_or_none,
            first=first, to_dict=to_dict, sql_session=sql_session,
        )

    def list(self, fields=None, limit=1000, to_dict=True, sql_session=None, **kwargs):
        return self._crud_list(
            PushRequest, fields=fields, limit=limit, to_dict=to_dict,
            order_by=PushRequest.mtime.desc(), sql_session=sql_session, **kwargs,
        )

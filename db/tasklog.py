#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 20:18:29

import time

from sqlalchemy import INTEGER, Column, Integer, Text
from sqlalchemy.dialects.mysql import TINYINT

from db.basedb import AlchemyMixin, BaseDB


class Tasklog(BaseDB, AlchemyMixin):
    '''
    task log db

    id, taskid, success, ctime, msg
    '''
    __tablename__ = 'tasklog'

    id = Column(Integer, primary_key=True)
    taskid = Column(INTEGER, nullable=False)
    success = Column(TINYINT(1), nullable=False)
    ctime = Column(INTEGER, nullable=False)
    msg = Column(Text)

    def add(self, taskid, success, msg='', sql_session=None):
        return self._insert(
            Tasklog(taskid=taskid, success=success, msg=msg, ctime=time.time()),
            sql_session=sql_session,
        )

    def list(self, fields=None, limit=1000, to_dict=True, sql_session=None, **kwargs):
        return self._crud_list(
            Tasklog, fields=fields, limit=limit, to_dict=to_dict,
            order_by=Tasklog.ctime.desc(), sql_session=sql_session, **kwargs,
        )

    def delete_for_task(self, taskid, *, before=None, success=None, sql_session=None):
        """Delete matching logs without applying the display limit."""
        conditions = [Tasklog.taskid == taskid]
        if before is not None:
            conditions.append(Tasklog.ctime < before)
        if success is not None:
            conditions.append(Tasklog.success == success)
        return self._crud_delete(Tasklog, *conditions, sql_session=sql_session)

    def delete(self, id, sql_session=None):
        if isinstance(id, (list, tuple, set)):
            ids = list(id)
            if not ids:
                return None
            return self._crud_delete(Tasklog, Tasklog.id.in_(ids), sql_session=sql_session)
        return self._crud_delete(Tasklog, Tasklog.id == id, sql_session=sql_session)

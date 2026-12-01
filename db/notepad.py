# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: a76yyyy<q981331502@163.com>
# Created on 2022-08-12 18:41:09

from sqlalchemy import Column, Integer, Text

from db.basedb import AlchemyMixin, BaseDB


class Notepad(BaseDB, AlchemyMixin):
    '''
    Site db

    regEn
    '''
    __tablename__ = 'notepad'
    id = Column(Integer, primary_key=True)
    userid = Column(Integer, nullable=False)
    notepadid = Column(Integer, nullable=False)
    content = Column(Text)

    def add(self, insert, sql_session=None):
        return self._insert(Notepad(**insert), sql_session=sql_session)

    def mod(self, userid, notepadid, sql_session=None, **kwargs):
        assert userid, 'need userid'
        assert notepadid, 'need notepadid'
        return self._crud_mod(
            Notepad, Notepad.userid == userid, Notepad.notepadid == notepadid, sql_session=sql_session, **kwargs
        )

    def get(self, userid, notepadid, fields=None, one_or_none=False, first=True, to_dict=True, sql_session=None):
        assert userid, 'need userid'
        assert notepadid, 'need notepadid'
        return self._crud_get(
            Notepad, Notepad.userid == userid, Notepad.notepadid == notepadid,
            fields=fields, one_or_none=one_or_none, first=first, to_dict=to_dict, sql_session=sql_session,
        )

    def list(self, fields=None, limit=1000, to_dict=True, sql_session=None, **kwargs):
        return self._crud_list(Notepad, fields=fields, limit=limit, to_dict=to_dict, sql_session=sql_session, **kwargs)

    def delete(self, userid, notepadid, sql_session=None):
        return self._crud_delete(
            Notepad, Notepad.userid == userid, Notepad.notepadid == notepadid, sql_session=sql_session
        )

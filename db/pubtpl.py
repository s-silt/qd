#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 19:53:09

from sqlalchemy import Column, Integer, Text

from db.basedb import AlchemyMixin, BaseDB


class Pubtpl(BaseDB, AlchemyMixin):
    """
    Site db

    regEn
    """

    __tablename__ = "pubtpl"
    id = Column(Integer, primary_key=True)
    name = Column(Text)
    author = Column(Text)
    comments = Column(Text)
    content = Column(Text)
    filename = Column(Text)
    date = Column(Text)
    version = Column(Text)
    url = Column(Text)
    update = Column(Text)
    reponame = Column(Text)
    repourl = Column(Text)
    repoacc = Column(Text)
    repobranch = Column(Text)
    commenturl = Column(Text)

    def add(self, insert, sql_session=None):
        return self._insert(Pubtpl(**insert), sql_session=sql_session)

    def mod(self, id, sql_session=None, **kwargs):
        assert id, "need id"
        return self._crud_mod(Pubtpl, Pubtpl.id == id, sql_session=sql_session, **kwargs)

    def get(self, id, fields=None, one_or_none=False, first=True, to_dict=True, sql_session=None):
        assert id, "need id"
        return self._crud_get(
            Pubtpl,
            Pubtpl.id == id,
            fields=fields,
            one_or_none=one_or_none,
            first=first,
            to_dict=to_dict,
            sql_session=sql_session,
        )

    def list(self, fields=None, limit=1000, to_dict=True, sql_session=None, **kwargs):
        return self._crud_list(Pubtpl, fields=fields, limit=limit, to_dict=to_dict, sql_session=sql_session, **kwargs)

    async def latest(self, *, fields, sql_session=None, **filters):
        """The editor identifies an upstream template by repository and filename, even after renames."""
        columns = tuple(dict.fromkeys((*fields, "filename", "reponame", "version", "id")))
        rows = await self.list(fields=columns, limit=None, sql_session=sql_session, **filters)
        latest = {}
        for row in rows:
            key = (row["reponame"], row["filename"])
            version = str(row["version"] or "")
            rank = (int(version) if version.isdecimal() else 0, row["id"])
            if key not in latest or rank > latest[key][0]:
                latest[key] = (rank, row)
        return [row for _, row in latest.values()]

    def delete(self, id, sql_session=None):
        return self._crud_delete(Pubtpl, Pubtpl.id == id, sql_session=sql_session)

    def clear(self, *, reponame=None, sql_session=None):
        where = () if reponame is None else (Pubtpl.reponame == reponame,)
        return self._crud_delete(Pubtpl, *where, sql_session=sql_session)

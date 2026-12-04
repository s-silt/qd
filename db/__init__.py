#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 20:28:15

import asyncio
from collections import defaultdict
import functools
import importlib
import time
from typing import Any, Dict, List, Optional, Tuple

from db.write_batcher import WriteBatcher


class TaskState:
    BROWSER_READY = 1
    BROWSER_VERIFY = 2
    BROWSER_GROUP = 'AI 签到'


_LAZY_SUBMODULES = {
    'basedb': 'db.basedb',
    'db_converter': 'db.db_converter',
    'AlchemyMixin': 'db.basedb:AlchemyMixin',
    'Notepad': 'db.notepad:Notepad',
    'Pubtpl': 'db.pubtpl:Pubtpl',
    'PushRequest': 'db.push_request:PushRequest',
    'RedisDB': 'db.redisdb:RedisDB',
    'Site': 'db.site:Site',
    'Task': 'db.task:Task',
    'Tasklog': 'db.tasklog:Tasklog',
    'Tpl': 'db.tpl:Tpl',
    'User': 'db.user:User',
}


def __getattr__(name: str) -> Any:
    spec = _LAZY_SUBMODULES.get(name)
    if spec is None:
        raise AttributeError(f"module 'db' has no attribute {name!r}")
    if ':' in spec:
        mod_name, attr_name = spec.split(':', 1)
        return getattr(importlib.import_module(mod_name), attr_name)
    return importlib.import_module(spec)


class DB:
    @functools.cached_property
    def _alchemy(self):
        from db.basedb import AlchemyMixin
        return AlchemyMixin()

    @functools.cached_property
    def user(self):
        from db.user import User
        return User()

    @functools.cached_property
    def tpl(self):
        from db.tpl import Tpl
        return Tpl()

    @functools.cached_property
    def task(self):
        from db.task import Task
        return Task()

    @functools.cached_property
    def tasklog(self):
        from db.tasklog import Tasklog
        return Tasklog()

    @functools.cached_property
    def push_request(self):
        from db.push_request import PushRequest
        return PushRequest()

    @functools.cached_property
    def redis(self):
        from db.redisdb import RedisDB
        return RedisDB()

    @functools.cached_property
    def site(self):
        from db.site import Site
        return Site()

    @functools.cached_property
    def pubtpl(self):
        from db.pubtpl import Pubtpl
        return Pubtpl()

    @functools.cached_property
    def notepad(self):
        from db.notepad import Notepad
        return Notepad()

    @functools.cached_property
    def batcher(self):
        return WriteBatcher(self)

    def __getattr__(self, name: str) -> Any:
        if name in ('sql_session', 'transaction', '_execute', '_get', '_insert', '_update', '_insert_or_update', '_delete', 'to_dict', '_crud_get', '_crud_list', '_crud_mod', '_crud_delete', '_select_cols'):
            return getattr(self._alchemy, name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute {name!r}")

    async def flush(self) -> None:
        if 'batcher' in self.__dict__:
            await self.batcher.flush()

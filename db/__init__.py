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


class WriteBatcher:
    """Coalesce high-frequency background worker bookkeeping into bulk executemany batches."""

    def __init__(self, db: "DB", batch_size: int = 500, flush_delay: float = 0.015) -> None:
        self.db = db
        self.batch_size = batch_size
        self.flush_delay = flush_delay
        self._lock = asyncio.Lock()
        self._task_mods: Dict[int, Dict[str, Any]] = {}
        self._tasklogs: List[Tuple[int, bool, str]] = []
        self._tpl_incrs: Dict[int, List[Any]] = {}
        self._clear_tasks: Dict[int, float] = {}
        self.pending_next: Dict[int, Optional[float]] = {}
        self._timer: Optional[asyncio.TimerHandle] = None
        self._flush_task: Optional[asyncio.Task] = None

    def enqueue_post_execution(
        self,
        task_id: int,
        task_fields: Dict[str, Any],
        log_success: bool,
        log_msg: str,
        tpl_id: Optional[int] = None,
        clear_before_ts: Optional[float] = None,
    ) -> None:
        existing = self._task_mods.get(task_id)
        if existing is None:
            self._task_mods[task_id] = dict(task_fields)
        else:
            existing.update(task_fields)
        self.pending_next[task_id] = task_fields.get("next")
        self._tasklogs.append((task_id, bool(log_success), log_msg))
        if tpl_id:
            entry = self._tpl_incrs.get(tpl_id)
            if entry is None:
                entry = [0, 0, None]
                self._tpl_incrs[tpl_id] = entry
            if log_success:
                entry[0] += 1
                now_int = int(time.time())
                if entry[2] is None or now_int > entry[2]:
                    entry[2] = now_int
            else:
                entry[1] += 1
        if clear_before_ts is not None:
            prev = self._clear_tasks.get(task_id)
            if prev is None or clear_before_ts > prev:
                self._clear_tasks[task_id] = clear_before_ts

        if len(self._tasklogs) >= self.batch_size:
            self._schedule_flush_soon()
        elif self._timer is None:
            try:
                loop = asyncio.get_running_loop()
                self._timer = loop.call_later(self.flush_delay, self._schedule_flush_soon)
            except RuntimeError:
                pass

    def _schedule_flush_soon(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._flush_task is None or self._flush_task.done():
            try:
                self._flush_task = asyncio.create_task(self.flush())
            except RuntimeError:
                pass

    async def flush(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        async with self._lock:
            while self._task_mods or self._tasklogs or self._tpl_incrs or self._clear_tasks:
                task_mods = self._task_mods
                tasklogs = self._tasklogs
                tpl_incrs = self._tpl_incrs
                clear_tasks = self._clear_tasks
                self._task_mods = {}
                self._tasklogs = []
                self._tpl_incrs = {}
                self._clear_tasks = {}

                committed_next = {tid: fields.get("next") for tid, fields in task_mods.items()}
                now = time.time()
                from sqlalchemy import bindparam, delete, insert, update
                from db.task import Task
                from db.tasklog import Tasklog
                from db.tpl import Tpl

                async with self.db.transaction() as sql_session:
                    if task_mods:
                        grouped: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
                        for tid, fields in task_mods.items():
                            vals = dict(fields)
                            vals.setdefault("mtime", now)
                            cols = tuple(sorted(vals.keys()))
                            param_row = {"b_id": tid}
                            for c in cols:
                                param_row[f"v_{c}"] = vals[c]
                            grouped[cols].append(param_row)
                        for cols, rows in grouped.items():
                            stmt = (
                                update(Task)
                                .where(Task.id == bindparam("b_id"))
                                .values(**{c: bindparam(f"v_{c}") for c in cols})
                            )
                            await sql_session.execute(
                                stmt, rows, execution_options={"synchronize_session": False}
                            )
                    if tasklogs:
                        await sql_session.execute(
                            insert(Tasklog),
                            [
                                {"taskid": tid, "success": 1 if ok else 0, "msg": msg, "ctime": now}
                                for tid, ok, msg in tasklogs
                            ],
                        )
                    for tpl_id, (succ_d, fail_d, last_ts) in tpl_incrs.items():
                        values: Dict[str, Any] = {}
                        if succ_d:
                            values["success_count"] = Tpl.success_count + succ_d
                            if last_ts is not None:
                                values["last_success"] = last_ts
                        if fail_d:
                            values["failed_count"] = Tpl.failed_count + fail_d
                        if values:
                            await sql_session.execute(
                                update(Tpl).where(Tpl.id == tpl_id).values(**values)
                            )
                            self.db.tpl._note_incr(tpl_id, succ_d=succ_d, fail_d=fail_d, last_success=last_ts)
                    if clear_tasks:
                        min_cutoff = min(clear_tasks.values())
                        await sql_session.execute(
                            delete(Tasklog).where(
                                Tasklog.taskid.in_(list(clear_tasks.keys())),
                                Tasklog.ctime < min_cutoff,
                            )
                        )
                for tid, val in committed_next.items():
                    if self.pending_next.get(tid) == val:
                        self.pending_next.pop(tid, None)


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

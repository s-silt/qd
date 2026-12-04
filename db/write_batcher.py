"""Batch scheduled task updates, logs and template counters in one transaction."""

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from db import DB

logger = logging.getLogger(__name__)


@dataclass
class _Writes:
    task_fields: dict = field(default_factory=dict)
    logs: list = field(default_factory=list)
    template_counts: dict = field(default_factory=dict)
    cutoffs: dict = field(default_factory=dict)

    async def commit(self, db):
        from sqlalchemy import bindparam, delete, insert, update
        from db.task import Task
        from db.tasklog import Tasklog
        from db.tpl import Tpl

        now = time.time()
        async with db.transaction() as session:
            grouped = defaultdict(list)
            for task_id, fields in self.task_fields.items():
                values = {"mtime": now, **fields}
                row = {f"v_{name}": value for name, value in values.items()}
                row["b_id"] = task_id
                grouped[tuple(sorted(values))].append(row)
            for columns, rows in grouped.items():
                stmt = update(Task.__table__).where(Task.id == bindparam("b_id")).values(
                    {name: bindparam(f"v_{name}") for name in columns}
                )
                await session.execute(stmt, rows)

            await session.execute(insert(Tasklog), [
                {"taskid": task_id, "success": int(success), "msg": msg, "ctime": now}
                for task_id, success, msg in self.logs
            ])
            for tpl_id, (successes, failures, last_success) in self.template_counts.items():
                values = {}
                if successes:
                    values.update(success_count=Tpl.success_count + successes, last_success=last_success)
                if failures:
                    values["failed_count"] = Tpl.failed_count + failures
                await session.execute(update(Tpl).where(Tpl.id == tpl_id).values(**values))

            if self.cutoffs:
                stmt = delete(Tasklog.__table__).where(
                    Tasklog.taskid == bindparam("tid"), Tasklog.ctime < bindparam("cutoff")
                )
                await session.execute(stmt, [
                    {"tid": tid, "cutoff": cutoff} for tid, cutoff in self.cutoffs.items()
                ])


class WriteBatcher:
    """Coalesce background writes. A rolled-back batch stays ahead of newer arrivals."""

    def __init__(self, db: "DB", batch_size: int = 500, flush_delay: float = 0.015) -> None:
        self.db = db
        self.batch_size = batch_size
        self.flush_delay = flush_delay
        self.pending_next: Dict[int, Optional[float]] = {}
        self._queued = _Writes()
        self._in_flight: Optional[_Writes] = None
        self._timer: Optional[asyncio.TimerHandle] = None
        self._flush_task: Optional[asyncio.Task] = None

    @property
    def _tasklogs(self):
        return self._queued.logs

    def enqueue_post_execution(
        self,
        task_id: int,
        task_fields: Dict[str, Any],
        log_success: bool,
        log_msg: str,
        tpl_id: Optional[int] = None,
        clear_before_ts: Optional[float] = None,
    ) -> None:
        queued = self._queued
        queued.task_fields.setdefault(task_id, {}).update(task_fields)
        self.pending_next[task_id] = queued.task_fields[task_id].get("next")
        queued.logs.append((task_id, bool(log_success), log_msg))
        if tpl_id:
            counts = queued.template_counts.setdefault(tpl_id, [0, 0, None])
            if log_success:
                counts[0] += 1
                counts[2] = max(counts[2] or 0, int(time.time()))
            else:
                counts[1] += 1
        if clear_before_ts is not None:
            queued.cutoffs[task_id] = max(queued.cutoffs.get(task_id, clear_before_ts), clear_before_ts)

        if len(queued.logs) >= self.batch_size:
            self._schedule_flush_soon()
        else:
            self._schedule_after(self.flush_delay)

    def _schedule_after(self, delay):
        if self._timer is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._timer = loop.call_later(delay, self._schedule_flush_soon)

    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _schedule_flush_soon(self) -> None:
        self._cancel_timer()
        if self._flush_task is None or self._flush_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._flush_task = loop.create_task(self._drain())
            self._flush_task.add_done_callback(self._flush_finished)

    def _flush_finished(self, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Could not commit queued task updates. The batch is pending for retry.", exc_info=error)
            if self._flush_task is task:
                self._schedule_after(max(1.0, self.flush_delay))

    async def flush(self) -> None:
        # All callers wait for the same transaction. Cancelling a waiter cannot
        # cancel the driver between a successful commit and its acknowledgement.
        while self._in_flight is not None or self._queued.logs:
            self._schedule_flush_soon()
            await asyncio.shield(self._flush_task)

    async def _drain(self) -> None:
        from db.tpl import _invalidate_tpl_cache

        while self._in_flight is not None or self._queued.logs:
            if self._in_flight is None:
                self._in_flight, self._queued = self._queued, _Writes()
            batch = self._in_flight
            await batch.commit(self.db)
            self._in_flight = None
            for task_id in batch.task_fields:
                if task_id not in self._queued.task_fields:
                    self.pending_next.pop(task_id, None)
            for tpl_id in batch.template_counts:
                _invalidate_tpl_cache(tpl_id)
        self._cancel_timer()

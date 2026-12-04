"""Consumer/producer queue and legacy batch loops around a worker's task executor."""

import asyncio
import logging
import time
from typing import Dict

from tornado import gen
from tornado.concurrent import Future

import config
from db import DB

logger_worker = logging.getLogger("QD.Worker")


class TaskRunResult:
    """一次签到 attempt 的终态。调度循环只读它，不在 runner 里重判业务成败。"""

    def __init__(self, success: bool, task_id, reason: str = ""):
        self.success = bool(success)
        self.task_id = task_id
        self.reason = reason

    def __bool__(self) -> bool:
        return self.success


class QueueLoop:
    def __init__(self, db: DB):
        logger_worker.info('Queue Worker start...')
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max(config.queue_num * 32, 2048))
        self.task_lock: Dict = {}
        self._recent_next: Dict[int, float] = {}
        self._keepalive_due: Dict[int, float] = {}
        self.success = 0
        self.failed = 0
        self._stopping = False
        self._in_flight = 0
        self._bg_tasks: list = []
        super().__init__(db)

    async def stop(self, drain_timeout: float = 5.0) -> None:
        self._stopping = True
        deadline = time.monotonic() + max(0.1, float(drain_timeout))
        while (self._in_flight > 0 or not self.queue.empty()) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        for t in self._bg_tasks:
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        if hasattr(self.db, 'flush'):
            await self.db.flush()
        await self.fetcher.close()

    async def __call__(self):
        self._bg_tasks = [asyncio.create_task(self.producer())] + [
            asyncio.create_task(self.runner(i)) for i in range(config.queue_num)
        ]

        while not self._stopping:
            sleep = asyncio.sleep(config.push_batch_delta)
            if self.success or self.failed:
                logger_worker.info('Last %d seconds, %d task done. %d success, %d failed' ,
                                   config.push_batch_delta, self.success + self.failed, self.success, self.failed)
                self.success = 0
                self.failed = 0
            if config.push_batch_sw:
                await self.push_batch()
            try:
                from libs.signin_sessions import reap_idle_sidecars
                await reap_idle_sidecars()
            except Exception as exc:
                logger_worker.debug('reap_idle_sidecars skipped: %s', exc)
            await sleep

    async def runner(self, id):
        logger_worker.debug('Runner %d started' , id)
        while not (self._stopping and self.queue.empty()):
            try:
                task = await asyncio.wait_for(self.queue.get(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
            logger_worker.debug(
                'Runner %d get task: %s, running...' , id, task['id'])
            self._in_flight += 1
            done = False
            try:
                done = await self.do(task)
            except Exception as e:
                logger_worker.error(
                    'Runner %d get task: %s, failed! %s' , id, task['id'], str(e), exc_info=config.traceback_print)
                # NOTES#4: 异常路径也要写 last_result，避免残留上一任务终态。
                self.last_result = TaskRunResult(False, task.get("id"), str(e))
                done = False
            finally:
                self._in_flight = max(0, self._in_flight - 1)
                if done:
                    self.success += 1
                    self._recent_next[task['id']] = time.time() + 10.0
                    self.task_lock.pop(task['id'], None)
                else:
                    self.failed += 1
                    self.task_lock[task['id']] = False
                self.queue.task_done()
            # Drain immediately when queued work remains; throttle only when idle.
            if self.queue.empty():
                await asyncio.sleep(config.check_task_loop / 1000.0)
            else:
                await asyncio.sleep(0)

    async def producer(self):
        logger_worker.debug('Schedule Producer started')
        while not self._stopping:
            try:
                now = time.time()
                if self._keepalive_due:
                    for ka_tid, (due_ts, iv_sec) in list(self._keepalive_due.items()):
                        if now >= due_ts:
                            self._keepalive_due[ka_tid] = (now + iv_sec, iv_sec)
                            ka_task = await self.db.task.get(ka_tid)
                            if ka_task and not ka_task.get('disabled'):
                                asyncio.create_task(self.run_keepalive_once(ka_task))
                            else:
                                self._keepalive_due.pop(ka_tid, None)
                pending_next = getattr(getattr(self.db, 'batcher', None), 'pending_next', None)
                if len(self._recent_next) > 4096:
                    self._recent_next = {k: v for k, v in self._recent_next.items() if v > now}
                tasks = await self.db.task.scan(now=now)
                unlock_tasks = 0
                if tasks is not None and len(tasks) > 0:
                    for task in tasks:
                        tid = task['id']
                        if self.task_lock.get(tid, False):
                            continue
                        if pending_next and tid in pending_next:
                            nxt = pending_next[tid]
                            if nxt is None or nxt > now:
                                continue
                        if self._recent_next.get(tid, 0.0) > now:
                            continue
                        self.task_lock[tid] = True
                        unlock_tasks += 1
                        await self.queue.put(task)
                    if unlock_tasks > 0:
                        logger_worker.debug(
                            'Scaned %d task, put in Queue...', unlock_tasks)
            except Exception as e:
                logger_worker.error(
                    'Schedule Producer get tasks failed! %s', e, exc_info=config.traceback_print)
            await asyncio.sleep(config.check_task_loop / 1000.0)

# 旧版本批量任务定时执行
# 建议仅当新版 Queue 生产者消费者定时执行功能失效时使用


class BatchLoop:
    def __init__(self, db: DB):
        logger_worker.info('Batch Worker start...')
        super().__init__(db)
        self.running = False

    def __call__(self):
        if not self.running:
            self.running = gen.convert_yielded(self.run())

            def done(future: Future):
                self.running = False
                success, failed = future.result()
                if success or failed:
                    logger_worker.info('%d task done. %d success, %d failed',
                                       success + failed, success, failed)
            self.running.add_done_callback(done)

    async def run(self):
        running = []
        success = 0
        failed = 0
        try:
            tasks = await self.db.task.scan()
            if tasks is not None and len(tasks) > 0:
                for task in tasks:
                    running.append(asyncio.ensure_future(self.do(task)))
                    if len(running) >= 50:
                        logger_worker.debug(
                            'scaned %d task, waiting...', len(running))
                        result = await asyncio.gather(*running[:10])
                        for each in result:
                            if each:
                                success += 1
                            else:
                                failed += 1
                        running = running[10:]
                logger_worker.debug('scaned %d task, waiting...', len(running))
                result = await asyncio.gather(*running)
                for each in result:
                    if each:
                        success += 1
                    else:
                        failed += 1
            if config.push_batch_sw:
                await self.push_batch()
        except Exception as e:
            logger_worker.exception(e)
        return (success, failed)

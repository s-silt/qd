"""Retry policy and calculation of future scheduled task times."""

import asyncio
import datetime
import functools
import json
import logging
import random
import re
import time
from typing import Optional

import config
from libs.funcs import Cal

logger_worker = logging.getLogger("QD.Worker")


@functools.lru_cache(maxsize=512)
def _parse_json_cached(raw: str):
    return json.loads(raw)


class WorkerSchedule:
    # 退避下限: 防止短 interval 模板被一次短暂宕机在几分钟内烧光重试 (#24)
    MIN_BACKOFF = 60

    @staticmethod
    def _is_temporary_error(exc) -> bool:
        """Heuristically decide whether *exc* is a transient (retry-able) error.

        Network/timeout/connection failures and HTTP 5xx / 429 responses are
        treated as temporary so a brief outage cannot permanently disable a
        task (#24).  Anything else (wrong password, captcha, parse error, ...)
        is considered permanent.
        """
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
            return True
        msg = str(exc).lower()
        keywords = (
            'timeout', 'timed out', 'connection', 'reset by peer', 'temporarily',
            'temporary', 'too many requests', 'bad gateway', 'service unavailable',
            'gateway timeout', 'cannot connect', 'connect call failed', 'unreachable',
            # 中文站点常在 HTTP 200 正文里返回瞬时业务错误(签到接口 code!=0), 这些也应重试,
            # 而非当成永久失败在 8 次退避后禁用一个其实健康的每日签到任务。
            # 注意: 只收录"明确指向服务器繁忙/限流"的短语; 刻意不收 "请稍后再试"/"稍后重试" 这类
            # 泛化后缀 —— 它们同样常挂在永久失败上(如 "密码错误, 请稍后再试"), 会把永久失败误判为
            # 瞬时→无限重试永不禁用(Codex#2)。
            '系统繁忙', '服务繁忙', '服务器繁忙', '操作频繁', '过于频繁',
            '访问频繁', '请求频繁', '网络异常', '当前访问人数较多',
        )
        if any(k in msg for k in keywords):
            return True
        # HTTP 5xx / 429 状态码: 必须带 code=/status/http/错误码 上下文才算瞬时, 避免把渲染进
        # 异常文本的 Request URL 或响应体里恰好出现的三位数字(如 ?score=500 / "amount":530)
        # 误判为瞬时错误 -> effective_retry_count=-1 无限重试、永不自动禁用(掩盖真正的永久失败)。
        if re.search(r'(?:\bcode\b|\bstatus\b|\bhttp\b|错误码|状态码)[\s:=/]*(?:429|5\d\d)\b', msg):
            return True
        return False

    @classmethod
    def failed_count_to_time(
        cls,
        last_failed_count: int,
        retry_count: int = config.task_max_retry_count,
        retry_interval: Optional[int] = None,
        interval: Optional[int] = None,
        is_temporary: bool = False,
    ) -> Optional[int]:
        """Return seconds until the next retry, or None if no more retries.

        Args:
            last_failed_count: how many times this task has failed consecutively.
            retry_count: maximum allowed retries (-1 = unlimited).
            retry_interval: fixed retry interval in seconds (overrides back-off table).
            interval: tpl-level execution interval used to cap the next wait time.
            is_temporary: when True the failure is transient (network/5xx); the
                retry budget is treated as unlimited so a short outage cannot
                permanently disable the task.  Explicit ``retry_count == 0``
                (user disabled retries) is always honoured.

        Returns:
            Seconds to wait before next attempt, or None if the task should be disabled.
        """
        last_failed_count = max(0, int(last_failed_count or 0))
        if retry_count is not None and retry_count < -1:
            retry_count = 0
        explicit_interval = retry_interval if (retry_interval is not None and retry_interval > 0) else None

        # Temporary failures never exhaust the budget (unless the user disabled
        # retries entirely with retry_count == 0).
        effective_retry_count = retry_count
        if is_temporary and retry_count != 0:
            effective_retry_count = -1

        next = None
        if last_failed_count < effective_retry_count or effective_retry_count == -1:
            if explicit_interval:
                next = explicit_interval
            else:
                if last_failed_count == 0:
                    next = 10 * 60
                elif last_failed_count == 1:
                    next = 110 * 60
                elif last_failed_count == 2:
                    next = 4 * 60 * 60
                elif last_failed_count == 3:
                    next = 6 * 60 * 60
                elif last_failed_count < effective_retry_count or effective_retry_count == -1:
                    next = 11 * 60 * 60
                else:
                    next = None
        elif effective_retry_count == 0:
            next = None

        if next:
            if not explicit_interval:
                if interval is None:
                    interval = 12 * 60 * 60
                next = min(next, interval)
                # 退避下限, 防止短 interval 把退避压平到几秒钟 (#24)
                next = max(next, cls.MIN_BACKOFF)
            elif is_temporary:
                # 用户自定义 retry_interval 一般原样尊重(见 test_backoff_floor_not_applied_to_
                # explicit_retry_interval)。但当错误被判为瞬时时 effective_retry_count 已被置为 -1
                # (无限重试), 极小的 retry_interval(如 5s) 会退化成"几秒一次、永不停"的自伤循环 ——
                # 唯独这个危险组合下强制 MIN_BACKOFF 下限。
                next = max(next, cls.MIN_BACKOFF)
        return next

    @staticmethod
    def fix_next_time(next: float, gmt_offset=time.timezone / 60, *, now: Optional[float] = None) -> float:
        """
        fix next time to 2:00 - 21:00 (local time), while tpl interval is unset.

        Args:
            next (float): next timestamp
            gmt_offset (float, optional): gmt offset in minutes. Defaults to time.timezone/60.

        Returns:
            next (float): fixed next timestamp
        """
        if now is None:
            now = time.time()
        was_future = next > now
        date = datetime.datetime.fromtimestamp(next, tz=datetime.timezone.utc)
        local_date = date - datetime.timedelta(minutes=gmt_offset)
        if local_date.hour < 2:
            next += 2 * 60 * 60
        if local_date.hour > 21:
            shifted = next - 3 * 60 * 60
            # Never shift a future schedule backward into the past; advance to next morning window instead.
            next = (next + 4 * 60 * 60) if (was_future and shifted <= now) else shifted
        return next

    async def _safe_advance_next(self, task, tpl, success):
        """善后写库失败时, 尽力把 task.next 推到未来, 防止 producer ~500ms 紧抓重跑。

        这是"判定与善后解耦"的补齐: 判定不回退没错, 但调度用的 next 恰恰也写在那个
        可能失败的善后事务里。此处用一个只写 next 的最小独立事务兜底, 本身再失败也仅记
        日志(此时 QueueWorker.runner 末尾的 check_task_loop 限速仍能避免 CPU 打满)。

        成功任务用正常的成功调度(按天/interval)推进 —— 否则 interval-less(每日/cron)任务
        会被短兜底提前到当天再签一次, 造成重复签到(Codex#1); 失败或算不出时退到 interval 或 24h。
        """
        try:
            next_ts = None
            if success:
                try:
                    next_ts = self._cal_success_next(task, tpl)
                except Exception:
                    next_ts = None
            if not next_ts or next_ts <= time.time():
                interval = tpl['interval'] if tpl else None
                next_ts = time.time() + max(interval if interval else 24 * 60 * 60, self.MIN_BACKOFF)
            async with self.db.transaction() as sql_session:
                changed = await self.db.task.mod(
                    task['id'],
                    next=next_ts,
                    mtime=time.time(),
                    expected={key: task.get(key) for key in (
                        ('browser_state', 'browser_session', 'disabled', 'newontime', 'next') if task.get('browser_state')
                        else ('init_env', 'env', 'session', 'disabled', 'next'))},
                    sql_session=sql_session,
                )
            if changed == 0:
                logger_worker.warning('taskid:%s changed during run; discarded fallback schedule', task['id'])
                return
            logger_worker.warning('taskid:%s next advanced by fallback after bookkeeping failure',
                                  task.get('id'))
        except Exception as e:
            logger_worker.error('taskid:%s safe advance next failed: %s',
                                task.get('id'), e, exc_info=config.traceback_print)

    def _cal_success_next(self, task, tpl):
        """Compute the next run timestamp for a successful task.

        cal_next_ts returns ``{'r': error}`` without a ``'ts'`` key when the
        ontime/cron expression is invalid; in that case we degrade to the
        interval-based schedule instead of raising KeyError.
        """
        now = time.time()
        raw_ontime = task["newontime"]
        newontime = dict(_parse_json_cached(raw_ontime)) if isinstance(raw_ontime, str) else json.loads(raw_ontime)
        caltool = Cal()
        if newontime.get('sw'):
            if 'mode' not in newontime:
                newontime['mode'] = 'ontime'
            if newontime['mode'] == 'ontime':
                newontime['date'] = (datetime.datetime.now(
                ) + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            next = caltool.cal_next_ts(newontime).get('ts')
            if next is None or next <= now:
                next = self._interval_next(tpl)
        else:
            next = self._interval_next(tpl)
        if next <= now:
            next = now + max(self.MIN_BACKOFF, 60)
        return next

    # 调度抖动上限(秒): 打散"同一时刻创建/所有按天"的任务在同一秒集中触发的洪峰(thundering herd),
    # 减少对同一站点/同一出口 IP 的瞬时并发, 降低踩限流与被判定为脚本批量的概率。
    SCHEDULE_JITTER = 300

    @classmethod
    def _interval_next(cls, tpl):
        """Interval-based next run timestamp (mirrors the legacy success path)."""
        interval = tpl['interval'] if tpl else None
        base = max((interval if interval else 24 * 60 * 60), 1 * 60)
        # 正向抖动 [0, min(SCHEDULE_JITTER, base*10%)] 秒, 只推后不提前, 不影响"至少间隔 base"语义。
        jitter = random.uniform(0, min(cls.SCHEDULE_JITTER, base * 0.1))
        next = time.time() + base + jitter
        if interval is None:
            next = cls.fix_next_time(next)
        return next

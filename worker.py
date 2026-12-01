# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-09 14:43:13

import asyncio
from collections import OrderedDict
import datetime
import functools
import json
import random
import re
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple
import weakref

import tornado.ioloop
import tornado.log
from tornado import gen
from tornado.concurrent import Future  # used by BatchWorker.done callback

import config
from db import DB
from db.task import Task
from libs.fetcher import Fetcher
from libs.funcs import Cal, Pusher
from libs.log import Log
from libs.parse_url import parse_url
from libs.apk_workbench import replay_apk_ui_macro
from libs.rolling_session import (
    RollingSessionJar,
    SigninStatus,
    classify_signin_outcome,
    create_signed_session_token,
)
from libs.signin_workbench import PageVerification, VerificationNeeded, WorkbenchError, replay

logger_worker = Log('QD.Worker').getlogger()
browser_task_locks = set()
_TASK_EXEC_LOCKS: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()
_SHARED_GROUP_SESSIONS: Dict[tuple, tuple] = {}
_MAX_SHARED_GROUP_SESSIONS = 512


def get_task_exec_lock(task_id: int) -> asyncio.Lock:
    """Return an ephemeral per-task lock serializing scheduled worker and manual TaskRunHandler runs."""
    tid = int(task_id)
    lock = _TASK_EXEC_LOCKS.get(tid)
    if lock is None:
        lock = asyncio.Lock()
        _TASK_EXEC_LOCKS[tid] = lock
    return lock


def _put_shared_group_session(key: tuple, value: tuple) -> None:
    if key in _SHARED_GROUP_SESSIONS:
        _SHARED_GROUP_SESSIONS.pop(key, None)
    elif len(_SHARED_GROUP_SESSIONS) >= _MAX_SHARED_GROUP_SESSIONS:
        _SHARED_GROUP_SESSIONS.pop(next(iter(_SHARED_GROUP_SESSIONS)), None)
    _SHARED_GROUP_SESSIONS[key] = value


async def load_task_runtime_env(
    db: DB,
    task: Dict[str, Any],
    sql_session=None,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Load task init_env merged with persisted rolling session vars, metadata, cookies, and shared group cache."""
    init_vars = await db.user.decrypt(task['userid'], task['init_env'], sql_session=sql_session)
    if not isinstance(init_vars, dict):
        init_vars = {}
    prior_vars: Dict[str, Any] = {}
    raw_env = task.get('env')
    if raw_env:
        dec_env = await db.user.decrypt(task['userid'], raw_env, sql_session=sql_session)
        if isinstance(dec_env, dict):
            prior_vars = dec_env
            for rk in RollingSessionJar.ROLLING_KEYS:
                if rk in dec_env and dec_env[rk] and not init_vars.get(rk):
                    init_vars[rk] = dec_env[rk]
            for mk in ('_expires_at', '_auth_gen', '_retired_refresh_tokens', '_account_group'):
                if mk in dec_env and mk not in init_vars:
                    init_vars[mk] = dec_env[mk]
    prior_cookies: List[Dict[str, Any]] = []
    raw_sess = task.get('session')
    if raw_sess:
        dec_sess = await db.user.decrypt(task['userid'], raw_sess, sql_session=sql_session)
        if isinstance(dec_sess, list):
            prior_cookies = dec_sess
    acct_group = init_vars.get('_account_group')
    if acct_group and (task['userid'], acct_group) in _SHARED_GROUP_SESSIONS:
        g_vars, g_cookies = _SHARED_GROUP_SESSIONS[(task['userid'], acct_group)]
        for rk in RollingSessionJar.ROLLING_KEYS:
            if g_vars.get(rk):
                init_vars[rk] = g_vars[rk]
                prior_vars[rk] = g_vars[rk]
        if g_cookies:
            prior_cookies = list(g_cookies)
    init_vars.setdefault('_userid', task['userid'])
    init_vars.setdefault('_task_id', task['id'])
    return dict(variables=init_vars, session=list(prior_cookies)), prior_vars, prior_cookies


def commit_task_runtime_session(
    userid: int,
    prior_vars: Any,
    prior_cookies: Any,
    new_env: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Atomically merge rolling vars/cookies on success and publish to the shared account-group cache."""
    raw_out_sess = (
        new_env['session'].to_json()
        if hasattr(new_env.get('session'), 'to_json')
        else new_env.get('session')
    )
    merged_vars, merged_cookies = RollingSessionJar.merge_atomic(
        prior_vars,
        prior_cookies,
        new_env.get('variables'),
        raw_out_sess,
        succeeded=True,
        set_cookie_headers=new_env.get('_last_set_cookies') or (),
    )
    acct_group = merged_vars.get('_account_group')
    if acct_group:
        _put_shared_group_session((userid, acct_group), (merged_vars, merged_cookies))
    return merged_vars, merged_cookies


@functools.lru_cache(maxsize=512)
def _parse_json_cached(raw: str):
    return json.loads(raw)


class TaskRunResult:
    """一次签到 attempt 的终态。调度循环只读它，不在 runner 里重判业务成败。"""

    def __init__(self, success: bool, task_id, reason: str = ""):
        self.success = bool(success)
        self.task_id = task_id
        self.reason = reason

    def __bool__(self) -> bool:
        return self.success


class BaseWorker:
    def __init__(self, db: DB):
        self.running = False
        self.db = db
        self.fetcher = Fetcher()
        self.last_result = None
        self._tpl_decrypt_cache: OrderedDict = OrderedDict()

    async def clear_log(self, taskid, sql_session=None):
        """清理单个 task 过期日志，使用批量删除。"""
        log_day = int(
            (await self.db.site.get(
                1,
                fields=('logDay',),
                sql_session=sql_session
            ))['logDay']
        )
        cutoff = time.time() - log_day * 24 * 60 * 60
        logs = await self.db.tasklog.list(
            taskid=taskid,
            fields=('id', 'ctime'),
            sql_session=sql_session,
        )
        expired_ids = [log['id'] for log in logs if log['ctime'] < cutoff]
        if expired_ids:
            await self.db.tasklog.delete(expired_ids, sql_session=sql_session)

    async def push_batch(self):
        """定期推送任务日志。

        优化：原实现存在 N+1 查询——每个 task 单独查 tasklog、每个 tplid 单独查 tpl。
        现在按用户聚合后一次性批量查询，时间复杂度由 O(任务数 × 数据库往返) 降为
        O(用户数 × 数据库往返)。
        """
        try:
            async with self.db.transaction() as sql_session:
                userlist = await self.db.user.list(
                    fields=('id', 'email', 'status', 'push_batch'),
                    sql_session=sql_session
                )
                if not userlist:
                    return
                pushtool = Pusher(self.db, sql_session=sql_session)
                now = time.time()
                for user in userlist:
                    push_batch = json.loads(user['push_batch'])
                    if not (
                        user['status'] == "Enable"
                        and push_batch.get('sw')
                        and isinstance(push_batch.get('time'), (float, int))
                        and now >= push_batch['time']
                    ):
                        continue
                    await self._push_batch_for_user(
                        user, push_batch, pushtool, sql_session
                    )
        except Exception as e:
            logger_worker.error('Push batch task failed: %s', e, exc_info=config.traceback_print)

    async def _push_batch_for_user(self, user, push_batch, pushtool, sql_session):
        userid = user['id']
        logger_worker.debug('User %d check push_batch task, waiting...', userid)
        title = "QD任务日志定期推送"
        delta = push_batch.get("delta", 86400)
        window_start = push_batch['time'] - delta
        window_end = push_batch['time']
        logtemp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(window_end))

        task_list = await self.db.task.list(
            userid=userid,
            fields=(
                'id', 'tplid', 'note', 'disabled',
                'last_success', 'last_failed', 'pushsw'
            ),
            sql_session=sql_session,
        )

        active_tasks = []
        for task in task_list:
            pushsw = json.loads(task['pushsw'])
            if not pushsw.get("pushen"):
                continue
            if (
                task["disabled"] == 0
                or (task.get("last_success", 0) and task['last_success'] >= window_start)
                or (task.get("last_failed", 0) and task['last_failed'] >= window_start)
            ):
                active_tasks.append(task)

        # 一次性批量查询，避免 N+1
        task_ids = [t["id"] for t in active_tasks]
        tpl_ids = list({t["tplid"] for t in active_tasks})
        all_logs = (
            await self.db.tasklog.list(
                taskid=task_ids,
                fields=('taskid', 'success', 'ctime', 'msg'),
                sql_session=sql_session,
                limit=None,
            )
            if task_ids
            else []
        )
        tpl_map: Dict[int, dict] = {}
        if tpl_ids:
            tpl_rows = await self.db.tpl.list(
                id=tpl_ids,
                fields=('id', 'sitename'),
                sql_session=sql_session,
            )
            tpl_map = {row['id']: row for row in tpl_rows}

        logs_by_task: Dict[int, list] = {}
        for log in all_logs:
            if window_start < log['ctime'] <= window_end:
                logs_by_task.setdefault(log['taskid'], []).append(log)

        tmpdict: Dict[int, list] = {}
        numlog = 0
        for task in active_tasks:
            tmp0 = ""
            for log in logs_by_task.get(task["id"], []):
                c_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(log['ctime']))
                tmp0 += f"\\r\\n时间: {c_time}\\r\\n日志: {log['msg']}"
                numlog += 1
            tmplist = tmpdict.get(task['tplid'], [])
            if tmp0:
                tmplist.append(
                    f"\\r\\n-----任务{len(tmplist) + 1}-{task['note']}-----{tmp0}\\r\\n"
                )
            else:
                tmplist.append(
                    f"\\r\\n-----任务{len(tmplist) + 1}-{task['note']}-----\\r\\n记录期间未执行定时任务，请检查任务! \\r\\n"
                )
            tmpdict[task['tplid']] = tmplist

        tmp = ""
        for tmpkey, tmpval in tmpdict.items():
            tpl_row = tpl_map.get(tmpkey)
            if tpl_row:
                tmp = f"\\r\\n\\r\\n=====QD: {tpl_row['sitename']}====="
                tmp += ''.join(tmpval)
                logtemp += tmp

        push_batch["time"] = push_batch['time'] + delta
        if tmp and numlog:
            user_email = user.get('email', 'Unknown')
            logger_worker.debug(
                "Start push batch log for user %s, email:%s", userid, user_email
            )
            await pushtool.pusher(
                userid,
                {"pushen": bool(push_batch.get("sw", False))},
                4080,
                title,
                logtemp,
            )
            logger_worker.info(
                "Complete push batch log for user %s, email:%s", userid, user_email
            )
        else:
            logger_worker.debug(
                'User %s does not need to perform push_batch task, stop.', userid
            )
        await self.db.user.mod(
            userid, push_batch=json.dumps(push_batch), sql_session=sql_session
        )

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

    @staticmethod
    def failed_count_to_time(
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
                next = max(next, BaseWorker.MIN_BACKOFF)
            elif is_temporary:
                # 用户自定义 retry_interval 一般原样尊重(见 test_backoff_floor_not_applied_to_
                # explicit_retry_interval)。但当错误被判为瞬时时 effective_retry_count 已被置为 -1
                # (无限重试), 极小的 retry_interval(如 5s) 会退化成"几秒一次、永不停"的自伤循环 ——
                # 唯独这个危险组合下强制 MIN_BACKOFF 下限。
                next = max(next, BaseWorker.MIN_BACKOFF)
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

    async def _execute_har_signin(self, task, tpl, env, sql_session):
        cache_key = (tpl.get('id'), tpl['tpl']) if isinstance(tpl.get('tpl'), (bytes, str)) else None
        cached_tpl = self._tpl_decrypt_cache.get(cache_key) if cache_key is not None else None
        if cached_tpl is None:
            cached_tpl = await self.db.user.decrypt(
                0 if not tpl['userid'] else task['userid'], tpl['tpl'], sql_session=sql_session
            )
            if cache_key is not None and isinstance(cached_tpl, list):
                if len(self._tpl_decrypt_cache) >= 256:
                    self._tpl_decrypt_cache.popitem(last=False)
                self._tpl_decrypt_cache[cache_key] = cached_tpl
        if isinstance(cached_tpl, dict) and cached_tpl.get('kind') == 'apk_ui_macro':
            return await replay_apk_ui_macro(cached_tpl, env)
        fetch_tpl = (
            [
                {
                    **step,
                    'request': dict(step['request']),
                    'rule': dict(step['rule']),
                }
                if isinstance(step, dict) and 'request' in step and 'rule' in step
                else (dict(step) if isinstance(step, dict) else step)
                for step in cached_tpl
            ]
            if isinstance(cached_tpl, list)
            else cached_tpl
        )
        url = parse_url(env['variables'].get('_proxy'))
        if not url:
            new_env, _ = await self.fetcher.do_fetch(fetch_tpl, env)
        else:
            proxy = {
                'scheme': url['scheme'],
                'host': url['host'],
                'port': url['port'],
                'username': url['username'],
                'password': url['password'],
            }
            new_env, _ = await self.fetcher.do_fetch(fetch_tpl, env, [proxy])
        return new_env

    async def _prepare_browser_signin(self, userid, task, tpl, env, sql_session):
        if not config.ai_workbench_browser:
            raise WorkbenchError('管理员尚未启用在线浏览器，请检查 AI_WORKBENCH_BROWSER')
        state = None
        if task['browser_session']:
            state = await self.db.user.decrypt(userid, task['browser_session'], sql_session=sql_session)
        script = (
            await self.db.user.decrypt(userid, tpl['tpl'], sql_session=sql_session)
            if tpl.get('browser')
            else env['variables']['_qd_browser']
        )
        return script, state

    async def _execute_browser_signin(self, script, state):
        message, browser_state = await replay(script, state)
        return {'variables': {'__log__': message}, 'session': []}, browser_state

    async def do(self, task, *, manual=False):
        if not task.get('browser_state'):
            async with get_task_exec_lock(task['id']):
                batcher = getattr(self.db, 'batcher', None)
                if batcher is not None:
                    await batcher.flush()
                task_getter = getattr(self.db.task, 'get', None)
                if callable(task_getter):
                    fresh = await task_getter(task['id'])
                    if not fresh:
                        return False
                    if not manual:
                        if bool(fresh.get('disabled')) and not bool(task.get('disabled')):
                            return False
                        if fresh.get('next') != task.get('next') and (
                            fresh.get('next') is None or fresh['next'] > time.time()
                        ):
                            return False
                    task = fresh
                return await self._do(task, manual=manual)
        taskid = task['id']
        if taskid in browser_task_locks:
            return False
        browser_task_locks.add(taskid)
        try:
            # A queued snapshot can predate revalidation, a schedule edit, or deletion.
            current = await self.db.task.get(taskid)
            if not current or current['browser_state'] != Task.BROWSER_READY:
                return False
            if not manual and (current['next'] is None or current['next'] > time.time()):
                return False
            return await self._do(current, manual=manual)
        finally:
            browser_task_locks.discard(taskid)

    async def _do(self, task, *, manual=False):
        is_success = False
        should_push = 0
        userid = None
        title = f"QD 定时任务ID {task['id']}-{task.get('note',None)} 完成"
        content = ""

        # [#23] pushsw 解析失败不得逃出 do(); 用安全默认值兜底, 保证流程继续推进.
        try:
            pushsw = _parse_json_cached(task['pushsw']) if isinstance(task.get('pushsw'), str) else json.loads(task['pushsw'])
        except Exception as e:
            logger_worker.error('taskid:%s parse pushsw failed: %s', task.get('id'), e,
                                exc_info=config.traceback_print)
            pushsw = {}

        tpl = None
        user = None
        new_env = None
        browser_state = None
        browser_expected = {
            key: task[key] for key in ('browser_state', 'browser_session', 'disabled', 'newontime', 'next')
        } if task.get('browser_state') else {}
        write_guard = {'expected': browser_expected} if browser_expected else {}
        batcher = getattr(self.db, 'batcher', None)
        use_batcher = batcher is not None and not manual and not browser_expected
        exec_error = None
        prior_vars = {}
        prior_cookies = []
        start = time.perf_counter()

        async def _build_task_env(sql_sess=None):
            nonlocal prior_vars, prior_cookies
            env, prior_vars, prior_cookies = await load_task_runtime_env(
                self.db, task, sql_session=sql_sess
            )
            return env

        # ------------------------------------------------------------------ #
        # Phase 1: 取数 + 校验 + 解密输入 + 执行签到 (HAR / Browser 分离执行).
        # ------------------------------------------------------------------ #
        try:
            if use_batcher:
                user = await self.db.user.get(task['userid'], fields=('id', 'email', 'email_verified', 'nickname', 'logtime'))
                if not user:
                    async with self.db.transaction() as sql_session:
                        await self.db.tasklog.add(task['id'], False, msg='no such user, disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                    return False
                userid = user['id']

                tpl = await self.db.tpl.get(task['tplid'], fields=('id', 'userid', 'sitename', 'siteurl', 'tpl', 'browser', 'interval', 'last_success'))
                if not tpl:
                    async with self.db.transaction() as sql_session:
                        await self.db.tasklog.add(task['id'], False, msg='tpl missing, task disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                    return False

                if task['disabled']:
                    async with self.db.transaction() as sql_session:
                        await self.db.tasklog.add(task['id'], False, msg='task disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                    return False

                if tpl['userid'] and tpl['userid'] != user['id']:
                    async with self.db.transaction() as sql_session:
                        await self.db.tasklog.add(task['id'], False, msg='no permission error, task disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                    return False

                env = await _build_task_env(None)
                new_env = await self._execute_har_signin(task, tpl, env, None)
            else:
                async with self.db.transaction() as sql_session:
                    user = await self.db.user.get(task['userid'], fields=('id', 'email', 'email_verified', 'nickname', 'logtime'), sql_session=sql_session)
                    if not user:
                        await self.db.tasklog.add(task['id'], False, msg='no such user, disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                        return False
                    userid = user['id']

                    tpl = await self.db.tpl.get(task['tplid'], fields=('id', 'userid', 'sitename', 'siteurl', 'tpl', 'browser', 'interval', 'last_success'), sql_session=sql_session)
                    if not tpl:
                        await self.db.tasklog.add(task['id'], False, msg='tpl missing, task disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                        return False

                    if task['disabled'] and not manual:
                        if browser_expected:
                            await self.db.task.mod(task['id'], next=None, **write_guard, sql_session=sql_session)
                            return False
                        await self.db.tasklog.add(task['id'], False, msg='task disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                        return False

                    if tpl['userid'] and tpl['userid'] != user['id']:
                        await self.db.tasklog.add(task['id'], False, msg='no permission error, task disabled.', sql_session=sql_session)
                        await self.db.task.mod(task['id'], next=None, disabled=1, sql_session=sql_session)
                        return False

                    env = await _build_task_env(sql_session)

                    if task.get('browser_state'):
                        script, state = await self._prepare_browser_signin(userid, task, tpl, env, sql_session)
                    else:
                        new_env = await self._execute_har_signin(task, tpl, env, sql_session)

                if task.get('browser_state'):
                    new_env, browser_state = await self._execute_browser_signin(script, state)
            is_success = True
        except Exception as e:
            # 取数/解密/do_fetch 任一失败 -> 本次签到失败.
            is_success = False
            exec_error = e
            if config.traceback_print:
                traceback.print_exc()

        # ------------------------------------------------------------------ #
        # Phase 2: 善后(bookkeeping). 独立事务, 失败只记日志,
        #          [B] 绝不回退已成立的成功/失败判定.
        # ------------------------------------------------------------------ #
        stats_handled_in_batch = False
        if is_success:
            # --- 成功善后: 算下次时间 / 写成功日志 / 更新 task (独立事务或批量写) ---
            next_committed = False
            try:
                merged_vars, merged_cookies = commit_task_runtime_session(
                    task['userid'], prior_vars, prior_cookies, new_env
                )
                if use_batcher:
                    variables = await self.db.user.encrypt(task['userid'], merged_vars)
                    session = await self.db.user.encrypt(task['userid'], merged_cookies)
                    next = self._cal_success_next(task, tpl)
                    now_ts = time.time()
                    site_cfg = await self.db.site.get(1, fields=('logDay',))
                    clear_before = (now_ts - int(site_cfg['logDay']) * 86400) if site_cfg else None
                    batcher.enqueue_post_execution(
                        task['id'],
                        dict(
                            last_success=now_ts,
                            last_failed_count=0,
                            success_count=task['success_count'] + 1,
                            env=variables,
                            session=session,
                            mtime=now_ts,
                            next=next,
                        ),
                        log_success=True,
                        log_msg=new_env['variables'].get('__log__'),
                        tpl_id=tpl['id'] if tpl and tpl.get('id') else None,
                        clear_before_ts=clear_before,
                    )
                    next_committed = True
                    stats_handled_in_batch = True
                else:
                    async with self.db.transaction() as sql_session:
                        variables = await self.db.user.encrypt(task['userid'], merged_vars, sql_session=sql_session)
                        session = await self.db.user.encrypt(task['userid'], merged_cookies, sql_session=sql_session)
                        next = self._cal_success_next(task, tpl)
                        browser_fields = {}
                        if browser_state is not None:
                            browser_fields['browser_session'] = await self.db.user.encrypt(
                                task['userid'], browser_state, sql_session=sql_session,
                            )
                        if browser_expected and manual and task['disabled']:
                            browser_fields['disabled'] = False
                        changed = await self.db.task.mod(task['id'],
                                               last_success=time.time(),
                                               last_failed_count=0,
                                               success_count=task['success_count'] + 1,
                                               env=variables,
                                               session=session,
                                               mtime=time.time(),
                                               next=next,
                                               **browser_fields,
                                               **write_guard,
                                               sql_session=sql_session)
                        if browser_expected and changed == 0:
                            return False
                        await self.db.tasklog.add(task['id'], success=True, msg=new_env['variables'].get('__log__'), sql_session=sql_session)
                    next_committed = True  # 事务已成功提交, next 已落库
                if pushsw.get('pushen') or manual:
                    t = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    title = f"QD定时任务 {tpl['sitename']}-{task['note']} 成功"
                    content = new_env['variables'].get('__log__')
                    content = f"{t} \\r\\n日志：{content}"
                    should_push = 0x8 if manual else 0x2
                else:
                    should_push = 0
                logger_worker.info('taskid:%d tplid:%d successed! %.5fs',
                                   task['id'], task['tplid'], time.perf_counter() - start)
            except Exception as e:
                # [B] 成功善后写库失败: 仅记日志, 不回退成功判定, 不写失败记录.
                logger_worker.error('taskid:%s tplid:%s post-success bookkeeping failed: %s',
                                    task.get('id'), task.get('tplid'), e, exc_info=config.traceback_print)
                if not next_committed:
                    await self._safe_advance_next(task, tpl, success=True)

            if not stats_handled_in_batch:
                # --- 清理旧日志: 独立事务, 失败只记日志, 不影响成功判定 ([B]) ---
                try:
                    async with self.db.transaction() as sql_session:
                        await self.clear_log(task['id'], sql_session=sql_session)
                    logger_worker.info(
                        'taskid:%d tplid:%d clear log.', task['id'], task['tplid'])
                except Exception as e:
                    logger_worker.error('taskid:%s tplid:%s clear log failed: %s',
                                        task.get('id'), task.get('tplid'), e, exc_info=config.traceback_print)
        else:
            # --- 失败善后: 计算退避 / 写失败日志 / 更新 task (独立事务) ---
            e = exec_error
            next_committed = False
            try:
                verification = isinstance(e, VerificationNeeded) and task.get('browser_state')
                challenge_blocked = (
                    not verification
                    and classify_signin_outcome(False, None, str(e)) == SigninStatus.CHALLENGE_BLOCKED
                )
                next_time_delta = None
                browser_fields = {}
                if verification:
                    browser_fields['browser_state'] = Task.BROWSER_VERIFY
                elif challenge_blocked:
                    next_time_delta = None
                else:
                    next_time_delta = self.failed_count_to_time(
                        task['last_failed_count'], task['retry_count'], task['retry_interval'],
                        tpl['interval'] if tpl else None, is_temporary=self._is_temporary_error(e))

                t = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                sitename = tpl['sitename'] if tpl else ''
                title = f"QD定时任务 {sitename}-{task.get('note')} 失败"
                content = f"{t} \\r\\n日志：{e}"
                disabled = False
                if next_time_delta:
                    next = time.time() + next_time_delta
                    content = content + \
                        f" \\r\\n下次运行时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next))}"
                    logtime = json.loads(user['logtime']) if user and user.get('logtime') else {}
                    if 'ErrTolerateCnt' not in logtime:
                        logtime['ErrTolerateCnt'] = 0
                    if logtime['ErrTolerateCnt'] <= task['last_failed_count']:
                        should_push = 0x1
                else:
                    disabled = True
                    next = None
                    recover_tok = create_signed_session_token(task['userid'], task['id'], purpose='recover', ttl=3600)
                    recover_hint = f" \\r\\n一键扫码/续期恢复: /session/recover?token={recover_tok}"
                    if verification:
                        content += f" \\r\\n任务已暂停，请前往 /ai-workbench/?task={task['id']} 验证后恢复{recover_hint}"
                    elif challenge_blocked:
                        content += f" \\r\\n检测到风控/人机验证（CHALLENGE_BLOCKED），已停止自动重试，请前往控制台手动验证{recover_hint}"
                    elif classify_signin_outcome(False, None, str(e)) == SigninStatus.AUTH_EXPIRED:
                        content += f" \\r\\n登录凭证已过期（AUTH_EXPIRED），任务已暂停{recover_hint}"
                    else:
                        content += f" \\r\\n任务已禁用(重试已耗尽), 请检查凭据/模板后手动启用{recover_hint}"
                    should_push = 0x4 if manual else 0x1

                if use_batcher and not browser_fields:
                    now_ts = time.time()
                    batcher.enqueue_post_execution(
                        task['id'],
                        dict(
                            last_failed=now_ts,
                            failed_count=task['failed_count'] + 1,
                            last_failed_count=task['last_failed_count'] + 1,
                            disabled=disabled,
                            mtime=now_ts,
                            next=next,
                        ),
                        log_success=False,
                        log_msg=str(e),
                        tpl_id=tpl['id'] if tpl and tpl.get('id') else None,
                    )
                    next_committed = True
                    stats_handled_in_batch = True
                else:
                    async with self.db.transaction() as sql_session:
                        if isinstance(e, PageVerification):
                            browser_fields['browser_session'] = await self.db.user.encrypt(
                                task['userid'], e.state, sql_session=sql_session,
                            )
                        changed = await self.db.task.mod(task['id'],
                                               last_failed=time.time(),
                                               failed_count=task['failed_count'] + 1,
                                               last_failed_count=task['last_failed_count'] + 1,
                                               disabled=disabled,
                                               mtime=time.time(),
                                               next=next,
                                               **browser_fields,
                                               **write_guard,
                                               sql_session=sql_session)
                        if browser_expected and changed == 0:
                            return False
                        await self.db.tasklog.add(task['id'], success=False, msg=str(e), sql_session=sql_session)
                    next_committed = True

                logger_worker.error('taskid:%s tplid:%s failed! %.4fs \r\n%s', task.get('id'), task.get('tplid'), time.perf_counter(
                ) - start, str(e).replace('\\r\\n', '\r\n'))
            except Exception as e2:
                logger_worker.error('taskid:%s failure bookkeeping failed: %s',
                                    task.get('id'), e2, exc_info=config.traceback_print)
                if not next_committed:
                    await self._safe_advance_next(task, tpl, success=False)

        # ------------------------------------------------------------------ #
        # [#36] 观测层: 统计 / 推送. 各自独立 try, 在判定提交之后执行,
        #       任何异常都不得影响签到成功/失败判定.
        # ------------------------------------------------------------------ #
        if tpl and tpl.get('id') and not stats_handled_in_batch:
            try:
                async with self.db.transaction() as sql_session:
                    if is_success:
                        await self.db.tpl.incr_success(tpl['id'], sql_session=sql_session)
                    else:
                        await self.db.tpl.incr_failed(tpl['id'], sql_session=sql_session)
            except Exception as e:
                logger_worker.error('taskid:%s update tpl stats failed: %s',
                                    task.get('id'), e, exc_info=config.traceback_print)

        if should_push:
            try:
                # Pass sql_session=None so Pusher opens its own fresh session;
                # the previous session was closed when the transaction block
                # above exited.
                pushtool = Pusher(self.db, sql_session=None)
                await pushtool.pusher(userid, pushsw, should_push, title, content)
            except Exception as e:
                logger_worker.error('taskid:%s push failed! %s', task.get('id'), str(e), exc_info=config.traceback_print)
        reason = (str(new_env['variables'].get('__log__') or '') if manual else '') if is_success else str(exec_error or '')
        self.last_result = TaskRunResult(is_success, task.get("id"), reason)
        # 返回值保持 bool，既有调用方与测试用 `is True` / `is False` 判断。
        return True if is_success else False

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
                next_ts = time.time() + max(interval if interval else 24 * 60 * 60, BaseWorker.MIN_BACKOFF)
            async with self.db.transaction() as sql_session:
                await self.db.task.mod(
                    task['id'],
                    next=next_ts,
                    mtime=time.time(),
                    **({'expected': {key: task[key] for key in ('browser_state', 'browser_session', 'disabled', 'newontime', 'next')}} if task.get('browser_state') else {}),
                    sql_session=sql_session,
                )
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
            next = now + max(BaseWorker.MIN_BACKOFF, 60)
        return next

    # 调度抖动上限(秒): 打散"同一时刻创建/所有按天"的任务在同一秒集中触发的洪峰(thundering herd),
    # 减少对同一站点/同一出口 IP 的瞬时并发, 降低踩限流与被判定为脚本批量的概率。
    SCHEDULE_JITTER = 300

    async def run_keepalive_once(self, task) -> bool:
        """Tier 1 lightweight keepalive: refresh runtime_session silently without writing tasklog."""
        try:
            async with self.db.transaction() as sql_session:
                init_vars = await self.db.user.decrypt(task['userid'], task.get('init_env') or b'', sql_session=sql_session)
                prior_vars = await self.db.user.decrypt(task['userid'], task.get('env') or b'', sql_session=sql_session) if task.get('env') else {}
                prior_cookies = await self.db.user.decrypt(task['userid'], task.get('session') or b'', sql_session=sql_session) if task.get('session') else []
            if not isinstance(init_vars, dict):
                init_vars = {}
            if not isinstance(prior_vars, dict):
                prior_vars = {}
            if not isinstance(prior_cookies, list):
                prior_cookies = []
            merged_in = dict(init_vars)
            for k, v in prior_vars.items():
                if v is not None and v != "":
                    merged_in[k] = v
            merged_in.setdefault('_userid', task['userid'])
            merged_in.setdefault('_task_id', task['id'])
            keepalive_flow = merged_in.get('keepalive_flow') or merged_in.get('_keepalive_flow')
            keepalive_url = merged_in.get('keepalive_url') or merged_in.get('_keepalive_url')
            if not keepalive_flow and not keepalive_url:
                return False
            flow = keepalive_flow or [
                {
                    "request": {"method": "GET", "url": str(keepalive_url), "headers": [], "cookies": []},
                    "rule": {"success_asserts": [{"re": "200", "from": "status"}], "failed_asserts": [], "extract_variables": []},
                }
            ]
            env = {"variables": merged_in, "session": list(prior_cookies)}
            out_env, _ = await self.fetcher.do_fetch(flow, env)
            raw_sess = out_env["session"].to_json() if hasattr(out_env.get("session"), "to_json") else out_env.get("session")
            m_vars, m_cookies = RollingSessionJar.merge_atomic(
                prior_vars,
                prior_cookies,
                out_env.get("variables"),
                raw_sess,
                succeeded=True,
                set_cookie_headers=out_env.get("_last_set_cookies") or (),
            )
            acct_group = m_vars.get('_account_group')
            if acct_group:
                _put_shared_group_session((task['userid'], acct_group), (m_vars, m_cookies))
            async with self.db.transaction() as sql_session:
                enc_env = await self.db.user.encrypt(task['userid'], m_vars, sql_session=sql_session)
                enc_sess = await self.db.user.encrypt(task['userid'], m_cookies, sql_session=sql_session)
                await self.db.task.mod(task['id'], env=enc_env, session=enc_sess, sql_session=sql_session)
            ka_iv = merged_in.get('keepalive_interval') or merged_in.get('_keepalive_interval')
            if ka_iv and float(ka_iv) > 0 and hasattr(self, '_keepalive_due'):
                self._keepalive_due[task['id']] = (time.time() + max(30.0, float(ka_iv)), max(30.0, float(ka_iv)))
            return True
        except Exception as exc:
            logger_worker.debug("taskid:%s keepalive skipped/failed: %s", task.get("id"), exc)
            return False

    @staticmethod
    def _interval_next(tpl):
        """Interval-based next run timestamp (mirrors the legacy success path)."""
        interval = tpl['interval'] if tpl else None
        base = max((interval if interval else 24 * 60 * 60), 1 * 60)
        # 正向抖动 [0, min(SCHEDULE_JITTER, base*10%)] 秒, 只推后不提前, 不影响"至少间隔 base"语义。
        jitter = random.uniform(0, min(BaseWorker.SCHEDULE_JITTER, base * 0.1))
        next = time.time() + base + jitter
        if interval is None:
            next = BaseWorker.fix_next_time(next)
        return next


class QueueWorker(BaseWorker):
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


class BatchWorker(BaseWorker):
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


if __name__ == '__main__':
    tornado.log.enable_pretty_logging()
    io_loop = tornado.ioloop.IOLoop.instance()
    if config.worker_method.upper() == 'QUEUE':
        queue_worker = QueueWorker(DB())
        io_loop.add_callback(queue_worker)
    elif config.worker_method.upper() == 'BATCH':
        batch_worker = BatchWorker(DB())
        tornado.ioloop.PeriodicCallback(batch_worker, config.check_task_loop).start()
    else:
        raise RuntimeError('Worker_method must be Queue or Batch')

    io_loop.start()

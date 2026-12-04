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

from libs.worker_loops import BatchLoop, QueueLoop, TaskRunResult
from libs.worker_notifications import WorkerNotifications
from libs.worker_schedule import WorkerSchedule, _parse_json_cached
from libs.worker_sessions import commit_runtime_session, load_runtime_env, run_keepalive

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
    return await load_runtime_env(db, task, sql_session, _SHARED_GROUP_SESSIONS)


def commit_task_runtime_session(
    userid: int,
    prior_vars: Any,
    prior_cookies: Any,
    new_env: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Atomically merge rolling vars/cookies on success and publish to the shared account-group cache."""
    return commit_runtime_session(userid, prior_vars, prior_cookies, new_env, _put_shared_group_session)


class BaseWorker(WorkerSchedule, WorkerNotifications):
    def __init__(self, db: DB):
        self.running = False
        self.db = db
        self.fetcher = Fetcher()
        self.last_result = None
        self._tpl_decrypt_cache: OrderedDict = OrderedDict()

    def _make_pusher(self, sql_session):
        return Pusher(self.db, sql_session=sql_session)

    async def run_keepalive_once(self, task) -> bool:
        return await run_keepalive(self, task, _put_shared_group_session)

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
                pushtool = self._make_pusher(None)
                await pushtool.pusher(userid, pushsw, should_push, title, content)
            except Exception as e:
                logger_worker.error('taskid:%s push failed! %s', task.get('id'), str(e), exc_info=config.traceback_print)
        reason = (str(new_env['variables'].get('__log__') or '') if manual else '') if is_success else str(exec_error or '')
        self.last_result = TaskRunResult(is_success, task.get("id"), reason)
        # 返回值保持 bool，既有调用方与测试用 `is True` / `is False` 判断。
        return True if is_success else False


class QueueWorker(QueueLoop, BaseWorker):
    """Run scheduled tasks with a producer and a bounded consumer queue."""


class BatchWorker(BatchLoop, BaseWorker):
    """Legacy batch scheduler and task executor."""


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

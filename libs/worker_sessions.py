"""Restore and persist runtime variables and cookies for a worker task."""

import logging
import time
from typing import Any, Dict, List, Tuple

from db import DB
from libs.rolling_session import RollingSessionJar

logger_worker = logging.getLogger("QD.Worker")


async def load_runtime_env(
    db: DB,
    task: Dict[str, Any],
    sql_session,
    shared_groups,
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
    if acct_group and (task['userid'], acct_group) in shared_groups:
        g_vars, g_cookies = shared_groups[(task['userid'], acct_group)]
        for rk in RollingSessionJar.ROLLING_KEYS:
            if g_vars.get(rk):
                init_vars[rk] = g_vars[rk]
                prior_vars[rk] = g_vars[rk]
        if g_cookies:
            prior_cookies = list(g_cookies)
    init_vars.setdefault('_userid', task['userid'])
    init_vars.setdefault('_task_id', task['id'])
    return dict(variables=init_vars, session=list(prior_cookies)), prior_vars, prior_cookies


def commit_runtime_session(
    userid: int,
    prior_vars: Any,
    prior_cookies: Any,
    new_env: Dict[str, Any],
    publish_group,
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
        publish_group((userid, acct_group), (merged_vars, merged_cookies))
    return merged_vars, merged_cookies


async def run_keepalive(worker, task, publish_group) -> bool:
    """Tier 1 lightweight keepalive: refresh runtime_session silently without writing tasklog."""
    try:
        async with worker.db.transaction() as sql_session:
            init_vars = await worker.db.user.decrypt(task['userid'], task.get('init_env') or b'', sql_session=sql_session)
            prior_vars = await worker.db.user.decrypt(task['userid'], task.get('env') or b'', sql_session=sql_session) if task.get('env') else {}
            prior_cookies = await worker.db.user.decrypt(task['userid'], task.get('session') or b'', sql_session=sql_session) if task.get('session') else []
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
        out_env, _ = await worker.fetcher.do_fetch(flow, env)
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
            publish_group((task['userid'], acct_group), (m_vars, m_cookies))
        async with worker.db.transaction() as sql_session:
            enc_env = await worker.db.user.encrypt(task['userid'], m_vars, sql_session=sql_session)
            enc_sess = await worker.db.user.encrypt(task['userid'], m_cookies, sql_session=sql_session)
            await worker.db.task.mod(task['id'], env=enc_env, session=enc_sess, sql_session=sql_session)
        ka_iv = merged_in.get('keepalive_interval') or merged_in.get('_keepalive_interval')
        if ka_iv and float(ka_iv) > 0 and hasattr(worker, '_keepalive_due'):
            worker._keepalive_due[task['id']] = (time.time() + max(30.0, float(ka_iv)), max(30.0, float(ka_iv)))
        return True
    except Exception as exc:
        logger_worker.debug("taskid:%s keepalive skipped/failed: %s", task.get("id"), exc)
        return False

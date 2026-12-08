"""Restore and persist runtime variables and cookies for a worker task."""

import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import urlsplit

from db import DB
from libs.rolling_session import RollingSessionJar, parse_set_cookie_header, reconcile_cookie_variable

logger_worker = logging.getLogger("QD.Worker")


async def load_runtime_env(
    db: DB,
    task: Dict[str, Any],
    sql_session,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Restore this task's durable credentials; group names are not account identities."""
    init_vars = await db.user.decrypt(task['userid'], task['init_env'], sql_session=sql_session)
    if not isinstance(init_vars, dict):
        init_vars = {}
    allow_relogin = init_vars.pop('_binux_allow_relogin', False) is True
    seed = init_vars.get('refresh_token')
    group = init_vars.get('_account_group')
    prior_vars: Dict[str, Any] = {}
    raw_env = task.get('env')
    if raw_env:
        dec_env = await db.user.decrypt(task['userid'], raw_env, sql_session=sql_session)
        if isinstance(dec_env, dict):
            prior_vars = dec_env
            for key in RollingSessionJar.ROLLING_KEYS | {'cookie', '_expires_at', '_auth_gen', '_retired_refresh_tokens'}:
                if key in dec_env:
                    init_vars[key] = dec_env[key]
    prior_cookies: List[Dict[str, Any]] = []
    raw_sess = task.get('session')
    if raw_sess:
        dec_sess = await db.user.decrypt(task['userid'], raw_sess, sql_session=sql_session)
        if isinstance(dec_sess, list):
            prior_cookies = dec_sess
    init_vars['_credential_epoch'] = prior_vars.get('_credential_epoch') or init_vars.get('_credential_epoch', '')
    init_vars['_userid'] = task['userid']
    init_vars['_task_id'] = task['id']
    scope = f"{task['userid']}:task:{task['id']}:{init_vars['_credential_epoch']}"
    runtime = dict(variables=init_vars, session=list(prior_cookies), allow_relogin=allow_relogin, auth_scope=scope)
    can_share = isinstance(group, str) and group.strip() and isinstance(seed, str) and seed.strip() and not init_vars['_credential_epoch']
    if can_share or init_vars.get('cookie'):
        tpl = await db.tpl.get(task['tplid'], fields=('id', 'siteurl'), sql_session=sql_session)
        url = urlsplit((tpl or {}).get('siteurl') or '')
        if url.scheme in ('http', 'https') and url.hostname and not url.username and not url.password:
            origin = (url.scheme, url.hostname, url.port)
            runtime['auth_cookie_origin'] = origin
            if can_share:
                identity = (task['userid'], group, *origin, seed)
                runtime['auth_scope'] = 'account:' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                runtime['auth_share_origin'] = origin
    return runtime, prior_vars, prior_cookies


def commit_runtime_session(
    prior_vars: Any,
    prior_cookies: Any,
    new_env: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Merge one task's variables and cookies without broadcasting its environment."""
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
    # Keep a template's explicit Cookie header in step with Set-Cookie. Never copy a
    # similarly named cookie from an unrelated HAR step or promote a path-scoped cookie.
    site = urlsplit(new_env.get('_credential_site') or '')
    header = merged_vars.get('cookie')
    if site.hostname and isinstance(header, str) and header and new_env.get('_last_set_cookies'):
        rotated = []
        for item in new_env['_last_set_cookies']:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            raw, url = item
            source = urlsplit(url)
            if (source.scheme, source.hostname, source.port) != (site.scheme, site.hostname, site.port):
                continue
            cookie = parse_set_cookie_header(raw, request_url=url)
            if cookie:
                rotated.append(cookie)
        merged_cookies = reconcile_cookie_variable(merged_vars, merged_cookies, rotated)
    return merged_vars, merged_cookies


async def run_keepalive(worker, task) -> bool:
    """Tier 1 lightweight keepalive: refresh runtime_session silently without writing tasklog."""
    try:
        async with worker.db.transaction() as sql_session:
            env, prior_vars, prior_cookies = await load_runtime_env(worker.db, task, sql_session)
        merged_in = env['variables']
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
        out_env, _ = await worker.fetcher.do_fetch(flow, env)
        if out_env.get('_last_set_cookies') and merged_in.get('cookie'):
            tpl = await worker.db.tpl.get(task['tplid'], fields=('siteurl',))
            out_env['_credential_site'] = (tpl or {}).get('siteurl')
        m_vars, m_cookies = commit_runtime_session(prior_vars, prior_cookies, out_env)
        async with worker.db.transaction() as sql_session:
            enc_env = await worker.db.user.encrypt(task['userid'], m_vars, sql_session=sql_session)
            enc_sess = await worker.db.user.encrypt(task['userid'], m_cookies, sql_session=sql_session)
            changed = await worker.db.task.mod(task['id'], env=enc_env, session=enc_sess,
                                               expected={k: task.get(k) for k in ('init_env', 'env', 'session')}, sql_session=sql_session)
            if changed == 0:
                logger_worker.warning('taskid:%s changed during keepalive; discarded stale credentials', task['id'])
                return False
        ka_iv = merged_in.get('keepalive_interval') or merged_in.get('_keepalive_interval')
        if ka_iv and float(ka_iv) > 0 and hasattr(worker, '_keepalive_due'):
            worker._keepalive_due[task['id']] = (time.time() + max(30.0, float(ka_iv)), max(30.0, float(ka_iv)))
        return True
    except Exception as exc:
        logger_worker.debug("taskid:%s keepalive skipped/failed: %s", task.get("id"), exc)
        return False

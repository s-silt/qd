"""Persist captured stages, then exercise task-owner policy on the actual worker path."""
import asyncio
import json
import logging
import secrets
from typing import cast

import aiohttp
from aiohttp import web
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session, create_async_engine
from sqlalchemy.orm import sessionmaker
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.web import create_signed_value
import umsgpack

import config
from db import DB, basedb
from db.db_converter import DBconverter
from libs import fetcher as fetcher_mod
from libs.apk_workbench import synthesize_qd_template
from libs.fetcher_har import tpl2har
from run import _init_database
from web.app import Application
from worker import BaseWorker, load_task_runtime_env


@pytest.mark.asyncio
async def test_saved_stages_and_task_owner_consent(tmp_path, monkeypatch):
    db_path = tmp_path / 'lifecycle.db'
    monkeypatch.setattr(config.sqlite3, 'path', str(db_path))
    engine = create_async_engine(f'sqlite+aiosqlite:///{db_path}')
    monkeypatch.setattr(basedb, 'engine', engine)
    monkeypatch.setattr(basedb, 'async_session', async_scoped_session(
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),  # pyright: ignore[reportArgumentType] -- SQLAlchemy 1.4 async factory
        scopefunc=asyncio.current_task))
    ephemeral_key = secrets.token_urlsafe(40)
    monkeypatch.setattr(config, 'cookie_secret', ephemeral_key)
    monkeypatch.setattr(fetcher_mod, 'resolve_blocked_reason', lambda host, **kw: '' if host == '127.0.0.1' else 'test only')
    db = await _init_database(logging.getLogger(__name__))
    await DBconverter().convert_new_type(db)
    await db.user.add('owner@example.test', ephemeral_key, '127.0.0.1')
    owner = await db.user.get(email='owner@example.test', fields=('id',))
    assert isinstance(owner, dict)
    uid = owner['id']
    calls = []
    state = {'mode': 'expired'}
    fixture_value = secrets.token_hex(10)

    async def handle(req):
        calls.append(req.path)
        if req.path == '/daily':
            if state['mode'] == 'challenge':
                return web.Response(text='<html><title>Verify you are human</title> Cloudflare Turnstile</html>')
            if state['mode'] == 'valid' or req.headers.get('Authorization') == 'Bearer updated':
                return web.json_response({'message': '签到成功'})
            return web.Response(status=401, text='今日已签到 ' + fixture_value)
        if req.path == '/refresh' and state['mode'] != 'refresh_ok':
            return web.Response(status=401, text='expired ' + fixture_value)
        return web.json_response({'access_token': 'updated', 'refresh_token': 'next'})

    origins = web.Application()
    origins.router.add_post('/{path}', handle)
    runner = web.AppRunner(origins)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()
    origin = f'http://127.0.0.1:{runner.addresses[0][1]}'
    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address='127.0.0.1')
    server.add_sockets(sockets)
    base = f'http://127.0.0.1:{sockets[0].getsockname()[1]}'
    worker = BaseWorker(db)
    try:
        rows = [dict(seq=i, path=path, host='fixture.invalid', method='POST', display_url=origin + path,
                     ai_tag=tag, body=body, headers=[{'name': 'Authorization', 'value': '[REDACTED]'}] if tag == 'checkin' else [])
                for i, (path, tag, body) in enumerate([
                    ('/login', 'auth', json.dumps({'user': fixture_value, 'password': fixture_value})),
                    ('/refresh', 'auth', '{"refresh_token":"{{refresh_token}}"}'), ('/daily', 'checkin', '{}')])]
        compiled = synthesize_qd_template(rows)
        assert fixture_value not in json.dumps(compiled)
        steps = compiled['task_tpl']
        assert [s['auth_stage'] for s in compiled['tpl']] == ['signin']
        assert [s['auth_stage'] for s in tpl2har(steps)['log']['entries']] == ['relogin', 'refresh', 'signin']
        tid = await db.tpl.add(uid, b'', await db.user.encrypt(uid, steps), '["_binux_allow_relogin"]',
                               init_env='{"_binux_allow_relogin":"1"}')
        assert isinstance(tid, int)
        signed = create_signed_value(config.cookie_secret, 'user', umsgpack.packb({'id': uid})).decode()
        form = {'_binux_tplid': str(tid), '_binux_note': '', '_binux_proxy': '', '_binux_retry_count': '',
                '_binux_retry_interval': '', 'allow_relogin': '1'}
        async with aiohttp.ClientSession(cookies={'user': signed}) as client:
            create_html = await (await client.get(base + '/task/new', params={'tplid': tid})).text()
            assert create_html.count('name="_binux_allow_relogin"') == 1
            resp = await client.post(base + '/task/new', data=form, allow_redirects=False)
            assert resp.status == 302
            tasks = await db.task.list(uid, fields=('id',))
            assert isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict)
            taskid = tasks[0]['id']

            async def execute(expected, *, fail=False):
                calls.clear()
                task = await db.task.get(taskid)
                tpl = await db.tpl.get(tid)
                assert isinstance(task, dict) and isinstance(tpl, dict)
                async with db.transaction() as session:
                    env, _, _ = await load_task_runtime_env(db, task, sql_session=session)
                    if fail:
                        with pytest.raises(Exception, match='AUTH_EXPIRED|CHALLENGE_BLOCKED') as error:
                            await worker._execute_har_signin(task, tpl, env, session)
                        assert fixture_value not in str(error.value)
                    else:
                        await worker._execute_har_signin(task, tpl, env, session)
                assert calls == expected

            await execute(['/daily', '/refresh'], fail=True)
            state['mode'] = 'valid'
            await execute(['/daily'])
            state['mode'] = 'refresh_ok'
            await execute(['/daily', '/refresh', '/daily'])
            # New credentials invalidate the previous refresh snapshot.
            form.update(_binux_allow_relogin='1', access_token='replaced')
            assert (await client.post(f'{base}/task/{taskid}/edit', data=form, allow_redirects=False)).status == 302
            state['mode'] = 'expired'
            await execute(['/daily', '/refresh', '/login', '/daily'])
            state['mode'] = 'challenge'
            await execute(['/daily'], fail=True)
            form.pop('_binux_allow_relogin')
            assert (await client.post(f'{base}/task/{taskid}/edit', data=form, allow_redirects=False)).status == 302
            edited = await db.task.get(taskid)
            assert isinstance(edited, dict)
            policy = await db.user.decrypt(uid, edited['init_env'])
            assert policy['_binux_allow_relogin'] is False
            legacy = [{k: v for k, v in s.items() if k != 'auth_stage'} for s in steps]
            env = {'variables': {'allow_relogin': True, '_binux_allow_relogin': True}, 'session': []}
            calls.clear()
            with pytest.raises(ValueError, match='未授权'):
                await worker.fetcher.do_fetch(legacy, env, proxies=[])
            assert calls == []
            state['mode'] = 'valid'
            await worker.fetcher.do_fetch([legacy[-1]], env, proxies=[])
            assert calls == ['/daily']
    finally:
        await worker.fetcher.close()
        await app.fetcher.close()
        server.stop()
        await runner.cleanup()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('owner,public,role,status,allowed', [
    (10, 0, 'admin', 'Enable', True), (10, 1, 'admin', 'Enable', False),
    (11, 0, 'admin', 'Enable', False), (0, 0, 'admin', 'Enable', False),
    (10, 0, 'admin', 'Disable', False), (10, 0, 'user', 'Enable', False),
])
async def test_device_macro_checks_live_owner_before_dispatch(monkeypatch, owner, public, role, status, allowed):
    from unittest.mock import AsyncMock
    from tests.test_worker_do import FakeDB
    import worker as worker_mod

    db = FakeDB()
    db.user_row.update(role=role, status=status)
    runner = BaseWorker(cast(DB, db))
    dispatch = AsyncMock(return_value={'variables': {}, 'session': []})
    monkeypatch.setattr(worker_mod, 'replay_apk_ui_macro', dispatch)
    macro = {'kind': 'apk_ui_macro', 'device_apk': {}}
    run = runner._execute_har_signin({'userid': 10}, {'userid': owner, 'tpl': macro, 'public': public}, {}, None)
    try:
        if allowed:
            await run
            dispatch.assert_awaited_once_with(macro, {})
        else:
            with pytest.raises(PermissionError):
                await run
            dispatch.assert_not_awaited()
    finally:
        await runner.fetcher.close()

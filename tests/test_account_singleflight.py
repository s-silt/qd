import asyncio
import json
import secrets
import time
from collections import Counter
from typing import cast

from aiohttp import web
import pytest

from db import DB
from libs import fetcher
from tests.test_session_healing import _make_jwt
from tests.test_worker_do import FakeDB, make_task
from worker import BaseWorker


@pytest.mark.asyncio
async def test_worker_refresh_singleflight_requires_shared_site_and_credential(monkeypatch):
    refreshes, signed = Counter(), {}
    seeds = [secrets.token_hex(16) for _ in range(2)]
    async def refresh(request):
        seed = request.headers['X-Refresh']
        refreshes[(request.host, seed)] += 1
        await asyncio.sleep(.04)
        account = seeds.index(seed) if request.host == primary else 2
        response = web.Response(text=f'access=at{account} refresh=rt{account}')
        response.set_cookie('sid', f'new{account}')
        return response
    async def signin(request):
        signed[request.headers['X-Local']] = (request.headers['Authorization'], request.cookies.get('sid'))
        assert request.headers['X-Raw'] == 'sid=' + request.cookies['sid']
        return web.Response(text='签到成功')
    app = web.Application()
    app.router.add_post('/refresh', refresh)
    app.router.add_get('/signin', signin)
    server = web.AppRunner(app)
    await server.setup()
    await web.TCPSite(server, '127.0.0.1', 0).start()
    await web.TCPSite(server, '127.0.0.1', 0).start()
    primary, secondary = (f'127.0.0.1:{port}' for _, port in server.addresses)
    origin = 'http://' + primary
    monkeypatch.setattr(fetcher, 'resolve_blocked_reason', lambda *a, **kw: '')
    db = FakeDB()
    def step(stage, method, url, headers, extracts, success):
        return {'auth_stage': stage, 'request': {'method': method, 'url': origin + url, 'headers': [{'name': k, 'value': v} for k, v in headers], 'cookies': []},
                'rule': {'success_asserts': [{'re': success, 'from': 'content'}], 'failed_asserts': [],
                         'extract_variables': [{'name': k, 're': v, 'from': 'content'} for k, v in extracts]}}
    db.tpl_row.update(siteurl=origin, tpl=[
        step('refresh', 'POST', '/refresh', [('X-Refresh', '{{ refresh_token }}')], [('access_token', r'access=(\S+)'), ('refresh_token', r'refresh=(\S+)')], 'access='),
        step('signin', 'GET', '/signin', [('Authorization', 'Bearer {{ access_token }}'), ('X-Local', '{{ local_marker }}'), ('X-Raw', '{{ cookie }}')], [], '签到成功')])
    bw = BaseWorker(db=cast(DB, db))
    other_db = FakeDB()
    other_db.tpl_row.update(siteurl='http://' + secondary, tpl=json.loads(json.dumps(db.tpl_row['tpl']).replace(primary, secondary)))
    other_worker = BaseWorker(db=cast(DB, other_db))
    try:
        tasks = [make_task(id=i + 1, next=0, pushsw=json.dumps({'pushen': False}), init_env={
            '_account_group': 'explicit', 'refresh_token': seeds[i // 2], 'access_token': _make_jwt(int(time.time()) - 60),
            'local_marker': f'task-{i}', 'cookie': 'sid=expired'}) for i in range(3)]
        first_env = tasks[0]['init_env']
        assert isinstance(first_env, dict)
        other = make_task(**{**tasks[0], 'id': 4, 'init_env': {**first_env, 'local_marker': 'other-site'}})
        assert all(await asyncio.gather(*(bw.do(task) for task in tasks), other_worker.do(other)))
        assert refreshes == Counter({(primary, seeds[0]): 1, (primary, seeds[1]): 1, (secondary, seeds[0]): 1})
        assert signed == {'task-0': ('Bearer at0', 'new0'), 'task-1': ('Bearer at0', 'new0'),
                          'task-2': ('Bearer at1', 'new1'), 'other-site': ('Bearer at2', 'new2')}
    finally:
        await bw.fetcher.close()
        await other_worker.fetcher.close()
        await server.cleanup()


def test_raw_cookie_rotation_requires_matching_origin():
    from libs.worker_sessions import commit_runtime_session

    variables, _ = commit_runtime_session({'cookie': 'sid=original'}, [], {
        '_credential_site': 'https://site.invalid',
        '_last_set_cookies': [('sid=other; Path=/', 'https://site.invalid:8443/step')],
    })
    assert variables['cookie'] == 'sid=original'


@pytest.mark.asyncio
async def test_cookie_headers_do_not_travel_to_unrelated_steps():
    client = fetcher.Fetcher()
    env = {'variables': {}, 'session': [
        {'name': 'legacy', 'value': 'old', 'domain': '', 'path': '/'},
        {'name': 'shared', 'value': 'ok', 'domain': '.site.invalid', 'path': '/scoped', 'secure': True},
    ]}

    def build(url, headers=(), cookies=()):
        request = {'method': 'GET', 'url': url, 'headers': headers, 'cookies': cookies}
        req, _, _ = client.build_request({'request': request, 'rule': {}, 'env': env})
        return req.headers.get('Cookie', '')

    site = 'https://site.invalid/step'
    first = build(site, [{'name': 'cOOkie', 'value': 'sid=test'}], [{'name': 'pref', 'value': 'yes'}])
    assert set(first.split('; ')) == {'sid=test', 'pref=yes'}
    assert build('api://util/unicode') == ''
    assert build('https://other.invalid/step') == ''
    assert build('https://sub.site.invalid/step') == ''
    assert build('https://site.invalid:8443/step') == ''
    assert build('http://site.invalid/step') == ''
    assert set(build(site).split('; ')) == {'sid=test', 'pref=yes'}
    assert build('https://sub.site.invalid/scoped/page') == 'shared=ok'
    assert build('http://sub.site.invalid/scoped/page') == ''
    await client.close()

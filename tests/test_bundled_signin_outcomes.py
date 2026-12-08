"""Exercise bundled HAR rules and site receipts without making an HTTP request."""
import json
from io import BytesIO
from pathlib import Path

import pytest
from tornado.httpclient import HTTPRequest, HTTPResponse
from tornado.httputil import HTTPHeaders

from libs.fetcher import Fetcher, _EMPTY_COOKIES
from libs.rolling_session import SigninStatus, classify_signin_outcome


@pytest.mark.parametrize('site,reply,status,expected', [
    ('glados', {'code': 0, 'message': 'Checkin! Got 2 Points (Free account)'}, 200, 'SUCCESS'),
    ('glados', {'code': 1, 'repeated': True}, 200, 'ALREADY_SIGNED'),
    ('glados', {'message': 'Checkin failed'}, 200, 'FAILED'),
    ('glados', {'code': 0, 'message': 'Cloudflare verification failed'}, 200, 'CHALLENGE_BLOCKED'),
    ('glados', {'code': -2}, 200, 'AUTH_EXPIRED'),
    ('glados', {'code': 1, 'repeated': True, 'message': '账号已在其他设备上登录'}, 200, 'AUTH_EXPIRED'),
    ('rainyun', {'code': 200, 'data': 'ok'}, 200, 'SUCCESS'),
    ('rainyun', {'code': 30011, 'message': '今日已签到'}, 200, 'ALREADY_SIGNED'),
    ('rainyun', {'code': 30011}, 200, 'FAILED'),
    ('rainyun', {'code': 40112, 'message': 'invalid API key'}, 200, 'AUTH_EXPIRED'),
    ('rainyun', {'code': 30077, 'message': '未完成'}, 200, 'FAILED'),
    ('rainyun', {'code': 30077, 'message': '今日已签到'}, 200, 'FAILED'),
    ('rainyun', {'code': 30011, 'message': '会话已撤销'}, 200, 'AUTH_EXPIRED'),
    ('rainyun', {'code': 200, 'message': 'Verify you are human'}, 401, 'CHALLENGE_BLOCKED'),
    ('rainyun', {'code': 30077, 'data': {'code': 200}}, 200, 'FAILED'),
    ('rainyun', {'code': 200, 'message': '今日已签到'}, 401, 'AUTH_EXPIRED'),
])
async def test_bundled_task_step(monkeypatch, site, reply, status, expected):
    path = Path(__file__).resolve().parents[1] / 'templates' / f'{site}-signin.json'
    step = json.loads(path.read_text(encoding='utf-8'))[0]
    url = step['request']['url']
    response = HTTPResponse(HTTPRequest(url), status, HTTPHeaders({'Content-Type': 'application/json'}),
                            buffer=BytesIO(json.dumps(reply, ensure_ascii=False).encode()))
    fetcher = Fetcher()

    async def transport(*args):
        return step['rule'], {'session': _EMPTY_COOKIES, 'variables': {}}, response

    monkeypatch.setattr(fetcher, 'build_response', transport)
    result = await fetcher.fetch(step)
    assert result['success'] is (expected in ('SUCCESS', 'ALREADY_SIGNED'))
    assert result['status'] == expected


@pytest.mark.parametrize('code,body,location,effective', [
    (401, '{"message":"已签到"}', '', ''),
    (200, '{"message":"已签到","data":{"error":"会话已撤销"}}', '', ''),
    (200, '{"message":"您的账户已在另一台设备登录"}', '', ''),
    (302, '', '/auth/login?next=/checkin', ''),
    (200, '', '', 'https://example.test/login'),
    (200, '<title>用户登录</title><p>已签到</p>', '', ''),
    (200, '<form action="/login"><input type=password></form>', '', ''),
])
def test_auth_overrides_even_positive_receipt(code, body, location, effective):
    assert classify_signin_outcome(True, code, '已签到', body, {'outcome': 'already_signed'},
                                   request_url='https://example.test/checkin', effective_url=effective,
                                   location=location) == SigninStatus.AUTH_EXPIRED


@pytest.mark.parametrize('url,body', [
    ('/login', '<title>登录</title><form action="/login"><input type=password></form>'),
    ('/checkin', '<title>社区</title><a href="/login">未登录</a>'),
    ('/checkin', '{"data":{"article":"在其他设备登录后，会话已撤销是什么意思？"},"message":"签到成功"}'),
    ('/account', '<form action="/settings/password"><input type=password></form>'),
])
def test_normal_pages_and_intentional_login_steps(url, body):
    assert classify_signin_outcome(True, 200, '', body, request_url='https://example.test'+url) == SigninStatus.SUCCESS


@pytest.mark.parametrize('path', sorted((Path(__file__).resolve().parents[1] / 'templates').glob('*-signin.json')),
                         ids=lambda p: p.stem)
async def test_revoked_session_stops_every_bundled_template(monkeypatch, path):
    steps = json.loads(path.read_text(encoding='utf-8'))
    step = next(s for s in steps if s['request']['url'].startswith('https://'))
    response = HTTPResponse(HTTPRequest(step['request']['url']), 200,
                            HTTPHeaders({'Content-Type': 'application/json'}),
                            buffer=BytesIO('{"message":"账号已在其他设备登录","data":{"msg":"今日已签到"}}'.encode()))
    fetcher = Fetcher()

    async def transport(*args):
        return step['rule'], {'session': _EMPTY_COOKIES, 'variables': {}}, response

    monkeypatch.setattr(fetcher, 'build_response', transport)
    result = await fetcher.fetch(step)
    assert (result['success'], result['status']) == (False, SigninStatus.AUTH_EXPIRED)


@pytest.mark.parametrize('body,expected', [
    ({'data': {'claim': {'msg': '今日已签到'}}}, 'ALREADY_SIGNED'),
    ({'data': {'article': {'msg': '今日已签到'}}}, 'FAILED'),
    ({'data': {'claim': {'msg': '今日已签到'}}, 'errors': [{'message': 'network error'}]}, 'FAILED'),
    ({'data': {'claim': {'msg': '今日已签到'}}, 'errors': [{'extensions': {'code': 'UNAUTHENTICATED'}}]}, 'AUTH_EXPIRED'),
    ({'errors': [{'message': 'Verify you are human', 'extensions': {'code': 'UNAUTHENTICATED'}}]}, 'CHALLENGE_BLOCKED'),
])
def test_graphql_idempotency_only_uses_mutation_result_without_errors(body, expected):
    assert classify_signin_outcome(False, 200, body_text=json.dumps(body),
                                   request_url='https://example.test/api/graphql') == expected

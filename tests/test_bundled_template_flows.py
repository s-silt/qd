"""Shipped template edge cases, with only the HTTP transport replaced."""
import json
from urllib.parse import parse_qs

import pytest
from tornado.httpclient import HTTPRequest

import config
from libs.fetcher import Fetcher
from tests.signin_fixtures import offline_fetcher, response, steps


PENDING = '<p>今天待签到</p><input name="_csrf" value="a+%/b">'
SIGNED = '<p>今天已签到</p>'
B_LOGIN = {'token': 'offline-token', 'user': 'A&B'}
G_LOGIN = {'success': True, 'data': {'id': 7}}
G_AWARD = {'success': True, 'message': 'Check-in successful', 'data': {'quota_awarded': 500000}}
G_ALREADY = {'success': False, 'message': '今日已签到'}
G_MONTH = {'success': True, 'data': {'stats': {'checked_in_today': True, 'checkin_count': 2}}}
G_SELF = {'success': True, 'data': {'quota': 0, 'group': 'A+B'}}
LOG_OK = {'状态': '200', '转换后': '离线回执'}


@pytest.mark.parametrize('replies,methods,ok', [
    ([SIGNED], ['GET'], True),
    ([PENDING, {'ok': True}, SIGNED], ['GET', 'POST', 'GET'], True),
    ([PENDING, {'ok': 1}, SIGNED], ['GET', 'POST', 'GET'], True),
    (['<a href="/daily_checkin">签到</a>'], ['GET'], False),
    (['<p>今天待签到</p>'], ['GET'], False),
    ([SIGNED + PENDING], ['GET'], False),
    ([PENDING, {'ok': False}], ['GET', 'POST'], False),
    ([PENDING, {'ok': 10}], ['GET', 'POST'], False),
    ([PENDING, {'ok': True}, PENDING], ['GET', 'POST', 'GET'], False),
])
async def test_linuxsb_checks_today_before_and_after_submit(monkeypatch, replies, methods, ok):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    env = {'variables': {'cookie': 'session=offline; __daily_checkin_stats=old',
                         'csrf': 'stale', 'checkin_state': '今天已签到'}, 'session': []}
    run = offline_fetcher(monkeypatch, replies, seen).do_fetch(steps('linuxsb'), env, proxies=[])
    if ok:
        result, _ = await run
        assert result['variables']['__log__'] == '今天已签到'
    else:
        with pytest.raises(Exception, match='Fail assert'):
            await run
    assert [req.method for req in seen] == methods
    for req in seen:
        assert req.url == 'https://linux.sb/daily_checkin'
        assert req.headers['Cookie'] == 'session=offline'
        if req.method == 'POST':
            assert parse_qs(req.body.decode()) == {'_csrf': ['a+%/b']}


@pytest.mark.parametrize('site,keys,replies,expected_text', [
    ('bianjieai', ('user', 'pass'), [B_LOGIN, {'cont_day': 401, 'msg': 'A & B+C'}, {'points': 0}],
     ('用户 A&B', 'A & B+C', '连续签到天数：401', '累计积分 0')),
    ('bianjieai', ('user', 'pass'), [B_LOGIN, {'msg': '今日已签到'}, {'points': 10}],
     ('今日已签到', '天数：未返回', '累计积分 10')),
    ('gemai-hajimi', ('username', 'password'), [G_LOGIN, G_AWARD, G_MONTH, G_SELF],
     ('本次奖励：500000 额度（约 $1.00）', '当前余额 0 额度', '分组 A+B')),
    ('gemai-hajimi', ('username', 'password'), [G_LOGIN, G_ALREADY, G_MONTH, G_SELF],
     ('今日已签到', '本次奖励：未返回', '本月签到 2 天')),
])
async def test_password_flow_preserves_credentials_and_receipt(monkeypatch, site, keys, replies, expected_text):
    monkeypatch.setattr(config, 'require_success_assert', True)
    credentials = {'username': '离线"用户', 'password': 'a\\b\n"&+测试'}
    seen = []
    fetcher = offline_fetcher(monkeypatch, [*replies, LOG_OK], seen)
    tpl = steps(site)
    env = {'variables': dict(credentials), 'session': []}
    with pytest.raises(ValueError, match='未授权'):
        await fetcher.do_fetch(tpl, env, proxies=[])
    assert not seen
    result, _ = await fetcher.do_fetch(tpl, dict(env, allow_relogin=True), proxies=[])
    assert json.loads(seen[0].body) == {keys[0]: credentials['username'], keys[1]: credentials['password']}
    if site == 'bianjieai':
        assert seen[1].headers['token'] == B_LOGIN['token']
    else:
        assert seen[1].headers['New-API-User'] == '7'
        assert (seen[2].method, seen[2].url) == ('GET', 'https://api.gemai.cc/api/user/checkin')
    content = parse_qs(seen[-1].body.decode(), strict_parsing=True)['content'][0]
    assert all(fragment in content for fragment in expected_text), content
    assert result['variables']['__log__'] == LOG_OK['转换后']


@pytest.mark.parametrize('site,replies', [
    ('bianjieai', [{'message': 'ok', 'token': ''}]),
    ('bianjieai', [B_LOGIN, {'msg': '系统维护'}]),
    ('bianjieai', [B_LOGIN, {'success': False, 'cont_day': 4}]),
    ('bianjieai', [B_LOGIN, {'cont_day': 2}, {'msg': 'no points available'}]),
    ('gemai-hajimi', [{'success': True, 'data': {'requires_2fa': True}}]),
    ('gemai-hajimi', [G_LOGIN, {'success': False, 'message': 'quota_awarded unavailable'}]),
    ('gemai-hajimi', [G_LOGIN, G_ALREADY, {'success': True, 'data': {'checked_in_today': False}}]),
])
async def test_unconfirmed_reply_stops_later_requests(monkeypatch, site, replies):
    seen = []
    env = {'variables': dict.fromkeys(('username', 'password'), 'offline'), 'session': [], 'allow_relogin': True}
    with pytest.raises(Exception, match='Fail assert'):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(steps(site), env, proxies=[])
    assert len(seen) == len(replies)


@pytest.mark.parametrize('site', ['bianjieai', 'gemai-hajimi', 'glados', 'rainyun', 'invitesfun', 'shadowsky'])
@pytest.mark.parametrize('strict,reply,accepted', [(True, LOG_OK, True), (False, {'状态': '输入无效或处理失败'}, False)])
def test_log_conversion_requires_utility_receipt(monkeypatch, site, strict, reply, accepted):
    monkeypatch.setattr(config, 'require_success_assert', strict)
    step = steps(site)[-1]
    env = {'variables': {}, 'session': []}
    ok, _ = Fetcher().run_rule(response(HTTPRequest(step['request']['url']), reply), step['rule'], env)
    assert ok is accepted
    assert env['variables'].get('__log__') == reply.get('转换后')

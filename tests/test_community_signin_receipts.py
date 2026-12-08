"""Only the current user's explicit response may be reported as a successful check-in."""
from urllib.parse import parse_qs, urlsplit

import pytest

import config
from tests.signin_fixtures import offline_fetcher, steps


HOME = '<script>app.load({"session":{"userId":17,"csrfToken":"new-test-value"}})</script>'
ATTRS = {'canCheckin': False, 'totalCheckinCount': 3, 'totalContinuousCheckIn': 2, 'money': 2.5}
LOG = {'状态': '200', '转换后': '已核验的离线记录'}


def updated(uid='17', **fields):
    return {'data': {'id': uid, 'type': 'users', 'attributes': {**ATTRS, **fields}},
            'included': [{'privateField': 'unrelated-fixture-field'}]}


@pytest.mark.parametrize('replies,ok', [
    ([HOME, updated(), LOG], True),
    ([HOME.replace('17', '0')], False),
    ([HOME.replace('new-test-value', '')], False),
    ([HOME, updated(uid='19')], False),
    ([HOME, updated(canCheckin=True)], False),
    ([HOME, updated(totalCheckinCount=0)], False),
    ([HOME, {**updated(), 'errors': [{'code': 'permission_denied'}]}], False),
    ([HOME, {'message': 'success', 'history': updated()}], False),
])
async def test_invitesfun_posts_to_the_actual_endpoint_and_checks_the_actor(monkeypatch, replies, ok):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    env = {'variables': {'cookie': 'session=fixture', 'uid': '19', 'csrf': 'stale'}, 'session': []}
    run = offline_fetcher(monkeypatch, replies, seen).do_fetch(steps('invitesfun'), env, proxies=[])
    if ok:
        res, _ = await run
        assert res['variables']['__log__'] == LOG['转换后']
        assert urlsplit(seen[-1].url).path == '/util/unicode'
        text = parse_qs(seen[-1].body.decode())['content'][0]
        assert '累计 3 天' in text and '金钱 2.5' in text and 'unrelated-fixture-field' not in text
    else:
        with pytest.raises(Exception, match='Fail assert|AUTH_EXPIRED'):
            await run
    assert len(seen) == len(replies)
    if len(seen) > 1:
        submit = seen[1]
        assert (submit.method, submit.url) == ('POST', 'https://invites.fun/api/checkin')
        assert 'X-HTTP-Method-Override' not in submit.headers and submit.headers['X-CSRF-Token'] == 'new-test-value'


@pytest.mark.parametrize('reply,ok', [({'msg': '签到成功，more-private-fixture'}, True),
                                     ({'msg': '今天已签到'}, True), ({'msg': '获得了 14 MB 流量.'}, True),
                                     ({'msg': '维护中'}, False), ({'msg': '签到失败'}, False),
                                     ({'history': {'msg': '签到成功'}}, False),
                                     ({'msg': '签到成功', 'success': False}, False)])
async def test_shadowsky_checks_message_not_just_the_key(monkeypatch, reply, ok):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    env = {'variables': {'cookie': 'session=fixture'}, 'session': []}
    run = offline_fetcher(monkeypatch, [reply, LOG] if ok else [reply], seen).do_fetch(steps('shadowsky'), env, proxies=[])
    if ok:
        res, _ = await run
        assert res['variables']['__log__'] == LOG['转换后']
        assert len(seen) == 2 and 'more-private-fixture' not in parse_qs(seen[1].body.decode())['content'][0]
    else:
        with pytest.raises(Exception, match='Fail assert'):
            await run
        assert len(seen) == 1

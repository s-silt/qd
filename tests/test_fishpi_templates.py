"""FishPi V3: keep reading today's state separate from claiming yesterday's reward."""
import json

import pytest

import config
from tests.signin_fixtures import TEMPLATES, offline_fetcher


DAY = '20261016'
READY = {'claimable': True, 'date': DAY, 'amount': 50, 'claimed': False}
ALREADY = dict(READY, claimed=True, claimable=False)
RECEIPT = {'history': {'amount': 999}, 'claimed': True, 'date': DAY, 'amount': 50}


def ok(data):
    return {'data': data, 'msg': '', 'code': 0}


def asset(name):
    return json.loads((TEMPLATES / f'fishpi-{name}.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('reply,accepted', [
    (ok({'streak': 8, 'checkedIn': True}), True),
    (ok({'checkedIn': False, 'streak': 8, 'threshold': 10, 'liveness': 90}), False),
    (ok({'checkedIn': 'true'}), False),
    (ok({'history': {'checkedIn': True}}), False),
    ({'code': 1, 'data': {'checkedIn': True}}, False),
    ((401, {'code': 'unauthorized', 'data': None}), False),
    ((403, {'code': 'captcha_required', 'data': None}), False),
])
async def test_status_only_reads_current_account(monkeypatch, reply, accepted):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    env = {'variables': {'access_token': 'offline'}, 'session': []}
    task = offline_fetcher(monkeypatch, [reply], seen).do_fetch(asset('checkin-status'), env, proxies=[])
    if accepted:
        out, _ = await task
        assert out['variables']['__log__'] == '"checkedIn":true'
    else:
        with pytest.raises(Exception, match='Fail assert|AUTH_EXPIRED|CHALLENGE_BLOCKED'):
            await task
    assert [(req.method, req.url) for req in seen] == [('GET', 'https://fishpi.cn/api/v3/me/checkin')]
    assert seen[0].headers['Authorization'] == 'Bearer offline'
    assert 'Cookie' not in seen[0].headers


@pytest.mark.parametrize('replies,log', [
    ([ok(READY), ok(RECEIPT)], '50'),
    ([ok(dict(READY, date=20261016)), ok(RECEIPT)], '50'),
    ([ok(ALREADY)], '"claimed":true'),
    ([ok(dict(READY, claimable=False))], None),
    ([ok(dict(READY, claimed=True))], None),
    ([ok(dict(READY, date='2026-10-16'))], None),
    ([ok(dict(READY, claimed='false'))], None),
    ([ok(dict(READY, amount=0))], None),
    ([{'code': 7, 'data': READY}], None),
    ([ok(READY), (409, ok(RECEIPT))], None),
    ([ok(READY), (403, {'code': 'captcha_required', 'data': None})], None),
    ([ok(READY), ok(dict(RECEIPT, date='20261017'))], None),
    ([ok(READY), ok(dict(RECEIPT, claimed=False))], None),
    ([ok(READY), ok({'history': RECEIPT})], None),
])
async def test_reward_requires_eligibility_and_same_date_receipt(monkeypatch, replies, log):
    monkeypatch.setattr(config, 'require_success_assert', True)
    env = {'variables': {'access_token': 'offline', 'reward_date': '20000101', 'reward_claimable': 'true'}, 'session': []}
    seen = []
    task = offline_fetcher(monkeypatch, replies, seen).do_fetch(asset('yesterday-reward'), env, proxies=[])
    if log is None:
        with pytest.raises(Exception, match='Fail assert|AUTH_EXPIRED|CHALLENGE_BLOCKED'):
            await task
    else:
        out, _ = await task
        assert out['variables']['__log__'] == log
    assert [req.method for req in seen] == ['GET', 'POST'][:len(replies)]
    for req in seen:
        assert req.url == 'https://fishpi.cn/api/v3/me/activity/yesterday-reward'
        assert req.headers['Authorization'] == 'Bearer offline' and not req.follow_redirects
        assert 'Cookie' not in req.headers
    if len(seen) == 2:
        assert seen[1].headers['Idempotency-Key'] == 'qd-yesterday-reward-' + DAY
        assert json.loads(seen[1].body) == {'expectedDate': DAY}

"""International Genshin check-in, with synthetic replies and no account access."""
import pytest

import config
from tests.signin_fixtures import offline_fetcher, steps


def envelope(data, code=0, message='OK'):
    return {'retcode': code, 'message': message, 'data': data}


PENDING = envelope({'total_sign_day': 1, 'today': '2025-01-20', 'is_sign': False, 'missed_cnt': 0})
SIGNED = envelope({'total_sign_day': 2, 'today': '2025-01-20', 'is_sign': True, 'missed_cnt': 0})
CLAIM = envelope({'first_bind': False, 'gt_result': {'risk_code': 0, 'is_risk': False, 'gt': '', 'challenge': ''}})
CHALLENGE = envelope({'gt_result': {'is_risk': True, 'risk_code': 375, 'gt': 'offline', 'challenge': 'offline'}})


@pytest.mark.parametrize('replies,ok', [
    ([SIGNED], True),
    ([{'data': {'history': {'is_sign': False}, 'is_sign': True}, 'message': 'OK', 'retcode': 0}], True),
    ([PENDING, CLAIM, SIGNED], True),
    ([envelope(None, -100, 'login expired')], False),
    ([envelope(None, -10002, 'No game account')], False),
    (['<html>OK</html>'], False),
    ([envelope({'other': {'is_sign': True}})], False),
    ([envelope({'is_sign': 'false'})], False),
    ([envelope({'is_sign': True}, -1)], False),
    ([PENDING, envelope({}, -5003, 'Already claimed')], False),
    ([PENDING, CHALLENGE], False),
    ([PENDING, envelope({'first_bind': False, 'gt_result': {'risk_code': 375, 'challenge': 'required'}})], False),
    ([PENDING, envelope({'gt_result': {'is_risk': True}})], False),
    ([PENDING, envelope({'challenge': 'required'})], False),
    ([PENDING, envelope({'error': {'retcode': 0, 'message': 'OK'}})], False),
    ([PENDING, {'message': 'OK'}], False),
    ([PENDING, CLAIM, PENDING], False),
    ([PENDING, CLAIM, envelope({'other': {'is_sign': True}})], False),
])
async def test_genshin_checkin(monkeypatch, replies, ok):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    cookie = 'ltoken_v2=offline-only'
    env = {'variables': {'cookie': cookie, 'hoyo_signed': 'true'}, 'session': []}
    run = offline_fetcher(monkeypatch, replies, seen).do_fetch(steps('hoyolab-genshin'), env, proxies=[])
    if ok:
        result, _ = await run
        assert result['variables']['__log__'] == '"is_sign": true'
    else:
        with pytest.raises(Exception, match='Fail assert|CHALLENGE_BLOCKED|AUTH_EXPIRED'):
            await run
    assert len(seen) == len(replies)
    for req, (method, path) in zip(seen, [('GET', 'info'), ('POST', 'sign'), ('GET', 'info')]):
        assert (req.method, req.url) == (method, f'https://sg-hk4e-api.hoyolab.com/event/sol/{path}?act_id=e202102251931481&lang=en-us')
        assert req.headers['Cookie'] == cookie
        assert req.headers['x-rpc-signgame'] == 'hk4e'
        assert not req.follow_redirects

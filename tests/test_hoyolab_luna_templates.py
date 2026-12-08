"""Exercise the two distinct international HoYoLAB Luna activities, without real accounts."""
import json

import pytest

import config
from tests.signin_fixtures import offline_fetcher, steps


def reply(data, code=0, message='OK'):
    return {'retcode': code, 'message': message, 'data': data}


PENDING = reply({'is_sign': False, 'total_sign_day': 8})
SIGNED = reply({'total_sign_day': 9, 'is_sign': True})
ACCEPTED = reply({'code': 'ok', 'is_risk': False})
REPEAT = reply(None, -5003, 'Already checked in today')


@pytest.mark.parametrize('site,game,act', [
    ('hoyolab-starrail', 'hkrpg', 'e202303301540311'),
    ('hoyolab-zzz', 'zzz', 'e202406031448091'),
])
@pytest.mark.parametrize('replies,ok', [
    pytest.param([SIGNED], True, id='already-signed-no-write'),
    pytest.param([PENDING, ACCEPTED, SIGNED], True, id='submit-and-confirm'),
    pytest.param([PENDING, reply(None), SIGNED], True, id='empty-data-needs-confirmation'),
    pytest.param([PENDING, ACCEPTED, PENDING], False, id='submit-without-change'),
    pytest.param([PENDING, REPEAT, SIGNED], True, id='concurrent-sign-confirmed'),
    pytest.param([PENDING, REPEAT, PENDING], False, id='repeat-code-alone-is-not-proof'),
    pytest.param([reply(None, -100, 'Not logged in')], False, id='expired-session'),
    pytest.param([reply({'is_sign': 'true'})], False, id='untyped-state'),
    pytest.param([reply({'history': {'is_sign': True}})], False, id='history-only'),
    pytest.param([PENDING, reply({'is_risk': True})], False, id='official-verification-flag'),
    pytest.param([reply({'is_sign': False}, message='CAPTCHA required')], False, id='challenge-before-write'),
    pytest.param([PENDING, reply(None, message='Verify you are human')], False, id='challenge-after-write'),
    pytest.param([PENDING, ACCEPTED, reply({'is_sign': True}, message='Not logged in')], False, id='expired-readback'),
    pytest.param([PENDING, reply({'gt_result': {'challenge': 'test-challenge'}})], False, id='nested-challenge'),
    pytest.param([PENDING, reply({'code': 'error'})], False, id='rejected-submission'),
    pytest.param([PENDING, reply({}, -500012, 'activity has ended')], False, id='wrong-or-ended-activity'),
    pytest.param([PENDING, {'message': 'OK'}], False, id='no-business-receipt'),
    pytest.param([PENDING, (503, ACCEPTED)], False, id='http-error-overrides-positive-body'),
    pytest.param(['<html><title>Sign in</title></html>'], False, id='login-html'),
])
async def test_luna_daily_signin(monkeypatch, site, game, act, replies, ok):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    env = {'variables': {'cookie': 'account=offline', 'luna_signed': 'true'}, 'session': []}
    run = offline_fetcher(monkeypatch, replies, seen).do_fetch(steps(site), env, proxies=[])
    if ok:
        out, _ = await run
        assert out['variables']['__log__'] == '"is_sign":true'
    else:
        with pytest.raises(Exception, match='Fail assert|AUTH_EXPIRED|CHALLENGE_BLOCKED'):
            await run
    root = f'https://sg-act-public-api.hoyolab.com/event/luna/{game}/os'
    info = ('GET', f'{root}/info?act_id={act}&lang=en-us')
    assert [(req.method, req.url) for req in seen] == [info, ('POST', f'{root}/sign'), info][:len(replies)]
    for req in seen:
        assert req.headers['Cookie'] == 'account=offline' and not req.follow_redirects
        assert req.headers['x-rpc-signgame'] == game
        assert req.headers['Referer'] == 'https://act.hoyolab.com/'
        if req.method == 'POST':
            assert req.headers['Content-Type'] == 'application/json'
            assert json.loads(req.body) == {'act_id': act, 'lang': 'en-us'}

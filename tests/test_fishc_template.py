"""Offline FishC daily mission: verify the member's button and rank, not the public board."""
import pytest

import config
from tests.signin_fixtures import offline_fetcher, steps


LANDING = 'https://fishc.com.cn/plugin.php?id=k_misign:sign'
ACTION = LANDING + '&operation=qiandao&format=text&formhash=c0ffee42'
BUTTON = '<a id="JD_sign" href="plugin.php?id=k_misign:sign&amp;operation=qiandao&amp;formhash=c0ffee42">签到</a>'
GUEST_BUTTON = '<a id="JD_sign" href="member.php?mod=logging&amp;action=login">签到</a>'


def page(label, rank='', button='', uid='27'):
    return (f'<script>var STYLEID = "1", discuz_uid = "{uid}";</script>'
            '<input name="formhash" value="badbeef0"><aside>今日签到之星：他人</aside>'
            f'<div class="qdleft">{button}<div class="paiming cl">'
            f'<input type="hidden" id="qiandaobtnnum" value="{rank}">\n'
            f'<div class="font">\n{label}</div></div></div>')


PENDING = page('您今天还没有签到', button=BUTTON)
SIGNED = page('您的签到排名：', rank='17')


@pytest.mark.parametrize('replies,ok', [
    pytest.param([SIGNED], True, id='already-signed'),
    pytest.param([PENDING, '恭喜你签到成功', SIGNED], True, id='action-and-confirmation'),
    pytest.param([PENDING.replace('id="JD_sign" href="plugin.php', 'href="/plugin.php')
                 .replace('c0ffee42">', 'c0ffee42" id="JD_sign">'), 'OK', SIGNED], True, id='relative-button-and-attribute-order'),
    pytest.param([page('您今天还没有签到', button=GUEST_BUTTON, uid='0')], False, id='guest-can-see-pending-card'),
    pytest.param([page('您今天还没有签到', button=GUEST_BUTTON)], False, id='login-link-is-not-signin'),
    pytest.param([PENDING.replace('href="plugin.php', 'href="https://other.invalid/plugin.php')], False, id='foreign-button'),
    pytest.param([PENDING.replace('operation=qiandao', 'operation=other')], False, id='wrong-action'),
    pytest.param([PENDING.replace('k_misign:sign&', 'k_misign:sign-extra&')], False, id='wrong-plugin-id-prefix'),
    pytest.param([PENDING.replace(' id="JD_sign"', ' data-id="JD_sign"')], False, id='not-the-button-id'),
    pytest.param([PENDING.replace(' href="plugin.php', ' data-href="plugin.php')], False, id='not-a-link'),
    pytest.param([PENDING.replace('formhash=c0ffee42', 'formhash=')], False, id='stale-or-search-formhash'),
    pytest.param([SIGNED + PENDING], False, id='conflicting-personal-cards'),
    pytest.param([page('您的签到排名：', rank='')], False, id='ranking-caption-alone'),
    pytest.param([SIGNED.replace('value="17"', 'data-value="17" value=""')], False, id='missing-current-rank'),
    pytest.param([PENDING, '签到成功', PENDING], False, id='submit-text-alone'),
    pytest.param([PENDING, '签到成功', page('您的签到排名：', rank='17', uid='28')], False, id='different-user-on-readback'),
    pytest.param([PENDING, '请先登录'], False, id='signin-refused'),
    pytest.param([PENDING, (302, 'redirect')], False, id='do-not-follow-redirects'),
])
async def test_fishc_daily_form(monkeypatch, replies, ok):
    monkeypatch.setattr(config, 'require_success_assert', True)
    seen = []
    env = {'variables': {'cookie': 'session=offline', 'fishc_formhash': 'feedbead', 'fishc_uid': '99',
                         'fishc_state': '您今天还没有签到'}, 'session': []}
    run = offline_fetcher(monkeypatch, replies, seen).do_fetch(steps('fishc'), env, proxies=[])
    if ok:
        out, _ = await run
        assert out['variables']['__log__'] == '17'
    else:
        with pytest.raises(Exception, match='Fail assert|AUTH_EXPIRED|CHALLENGE_BLOCKED'):
            await run
    assert [req.url for req in seen] == [LANDING, ACTION, LANDING][:len(replies)]
    for req in seen:
        assert req.method == 'GET' and not req.follow_redirects
        assert req.headers['Cookie'] == 'session=offline'
        if req.url == ACTION:
            assert req.headers['Referer'] == LANDING

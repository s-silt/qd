"""Offline transport contract tests for the 5 migrated protocol templates."""

import json
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest

import config
from tests.signin_fixtures import TEMPLATES, offline_fetcher

LOG_OK = {"状态": "200", "转换后": "离线脱敏日志已生成"}


def load_tpl(filename: str):
    return json.loads((TEMPLATES / filename).read_text(encoding="utf-8"))


def unicode_content(req) -> str:
    assert req.method == "POST"
    assert urlsplit(req.url).path == "/util/unicode"
    return parse_qs(req.body.decode("utf-8"), strict_parsing=True)["content"][0]


# ---------------------------------------------------------------------------
# 1. huayin-52cnp-signin.json (Discuz! k_misign)
# ---------------------------------------------------------------------------

HY_SIGN = "https://www.52cnp.com/sign.php"
HY_PROFILE = "https://www.52cnp.com/home.php?mod=space&do=profile"
HY_COOKIE = "hy_sid=synthetic_52cnp_cookie; hy_auth=synthetic_auth_val"


def hy_page(body: str, *, logged_in: bool = True, uid: str = "301") -> str:
    logout = '<a href="member.php?mod=logging&amp;action=logout&amp;formhash=0000ffff">退出</a>' if logged_in else ""
    return f'<html><head><title>每日签到 - 华印社区</title></head><body><script>var discuz_uid = "{uid}";</script>{logout}{body}</body></html>'


HY_PENDING_HREF = hy_page(
    '<a id="JD_sign" href="plugin.php?id=k_misign:sign&amp;operation=qiandao&amp;format=button&amp;formhash=a1B2c3D4">点击签到</a>'
    "<div>您今天还没有签到</div>"
)
HY_PENDING_AJAX = hy_page(
    "<a href=\"javascript:;\" onclick=\"ajaxget('plugin.php?id=k_misign:sign&operation=qiandao&format=button&formhash=9z8Y7x6W', 'sign')\">签到</a>"
    "<div>您今天还没有签到</div>"
)
HY_SIGNED = hy_page('<div class="rank">您的签到排名：<span>28</span></div>')
HY_SIGNED_AFTER = hy_page('<div class="rank">您的签到排名：9</div>')
HY_PROFILE_HTML = (
    '<html><head><title>测试印友的个人资料 - 华印社区</title></head><body>'
    '<script>var discuz_uid = "301";</script><a href="member.php?action=logout">退出</a>'
    '<ul class="pf_l">'
    '<li><em>用户组</em><a href="#">正式会员</a></li>'
    '<li><em>积分</em>340</li>'
    '<li><em>印币</em>120</li>'
    '<li><em>精华</em>1</li>'
    '<li><em>活跃值</em>65</li>'
    '<li><em>鲜花值</em>8</li>'
    "</ul></body></html>"
)


async def test_huayin_already_signed_skips_write_and_summarizes_profile(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {
        "variables": {
            "cookie": HY_COOKIE,
            "hy_state": "operation=qiandao",
            "hy_formhash": "deadbeef",
        },
        "session": [],
    }
    out, _ = await offline_fetcher(monkeypatch, [HY_SIGNED, HY_PROFILE_HTML, LOG_OK], seen).do_fetch(
        load_tpl("huayin-52cnp-signin.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:2]] == [("GET", HY_SIGN), ("GET", HY_PROFILE)]
    assert len(seen) == 3
    assert seen[0].headers["Referer"] == "https://www.52cnp.com/"
    assert "synthetic_52cnp_cookie" in seen[0].headers["Cookie"]
    summary = unicode_content(seen[2])
    for expected in ("测试印友", "正式会员", "28", "340", "120", "65", "8", "1"):
        assert expected in summary
    assert "synthetic_52cnp_cookie" not in summary and "deadbeef" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "pending_html,formhash,readback_html,expect_rank",
    [
        pytest.param(HY_PENDING_HREF, "a1B2c3D4", HY_SIGNED_AFTER, "9", id="href-link"),
        pytest.param(HY_PENDING_AJAX, "9z8Y7x6W", hy_page("<p>您今天已经签到</p>"), "今日已签到", id="ajaxget-link"),
    ],
)
async def test_huayin_pending_submits_and_confirms_readback(
    monkeypatch, pending_html, formhash, readback_html, expect_rank
):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": HY_COOKIE}, "session": []}
    replies = [pending_html, "<root><![CDATA[今日已签]]></root>", readback_html, HY_PROFILE_HTML, LOG_OK]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("huayin-52cnp-signin.json"), env, proxies=[]
    )
    action_url = f"https://www.52cnp.com/plugin.php?id=k_misign:sign&operation=qiandao&format=button&formhash={formhash}"
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("GET", HY_SIGN),
        ("GET", action_url),
        ("GET", HY_SIGN),
        ("GET", HY_PROFILE),
    ]
    assert len(seen) == 5
    assert seen[1].headers["Referer"] == HY_SIGN
    summary = unicode_content(seen[4])
    assert expect_rank in summary
    assert "synthetic_52cnp_cookie" not in summary and formhash not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "replies,expected_calls,err_pattern",
    [
        pytest.param(
            [hy_page('<a href="plugin.php?id=k_misign:sign&operation=qiandao&formhash=a1B2c3D4">签</a>', logged_in=False)],
            1,
            "Fail assert",
            id="guest-without-logout",
        ),
        pytest.param(
            [hy_page('<a href="plugin.php?id=k_misign:sign&operation=qiandao&formhash=a1B2c3D4">签</a>', uid="0")],
            1,
            "Fail assert",
            id="discuz-uid-zero",
        ),
        pytest.param(
            ['<html><head><title>用户登录</title></head><body><form id="lsform" action="/login"><input type="password"></form></body></html>'],
            1,
            "AUTH_EXPIRED",
            id="login-page",
        ),
        pytest.param(
            [{"message": "账号已在其他设备登录", "data": {"msg": "今日已签到"}}],
            1,
            "AUTH_EXPIRED",
            id="revoked-session",
        ),
        pytest.param(
            [hy_page('<a id="JD_sign" href="member.php?mod=logging&action=login">签到</a>')],
            1,
            "Fail assert",
            id="guest-login-button",
        ),
        pytest.param(
            [HY_PENDING_HREF, "<root><![CDATA[签到成功]]></root>", HY_PENDING_HREF],
            3,
            "Fail assert",
            id="submit-200-but-readback-still-pending",
        ),
    ],
)
async def test_huayin_negative_cases(monkeypatch, replies, expected_calls, err_pattern):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": HY_COOKIE}, "session": []}
    with pytest.raises(Exception, match=err_pattern):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("huayin-52cnp-signin.json"), env, proxies=[])
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 2. iqiyi-signin.json
# ---------------------------------------------------------------------------

IQY_TOKEN = "synthetic_iqiyi_p00001"
IQY_UID = "u100"
IQY_DFP = "dfp64hex0001"
IQY_COOKIE = f"QC005=dev0; __dfp={IQY_DFP}@1765286400000@1765286400000; P00001={IQY_TOKEN}; P00003={IQY_UID}"
IQY_GROWTH_INIT = {
    "code": "A00000",
    "msg": "成功",
    "data": {"level": 5, "growthvalue": 1200, "todayGrowthValue": 0, "deadline": "2027-06-30"},
}
IQY_SIGN_OK = {
    "code": "A00000",
    "msg": "成功",
    "data": {"code": "A0000", "msg": "成功", "data": {"signDays": 5, "addGrowthValue": 10}},
}
IQY_GROWTH_FINAL = {
    "code": "A00000",
    "msg": "成功",
    "data": {"level": 5, "growthvalue": 1215, "todayGrowthValue": 15, "deadline": "2027-06-30"},
}


@pytest.mark.parametrize(
    "lotto_reply,shake_reply,expected_log_parts",
    [
        pytest.param(
            {"code": "A00000", "msg": "成功", "data": {"giftName": "白金成长卡"}},
            {"code": "A00000", "msg": "成功", "data": {"title": "5点成长值"}},
            ("LV5", "月累 5 天", "1215", "+15", "2027-06-30", "白金成长卡", "5点成长值"),
            id="awards-returned",
        ),
        pytest.param(
            {"code": "Q00701", "msg": "今日抽奖次数已用完", "data": {}},
            {"code": "Q00700", "msg": "今日抽奖次数已用完"},
            ("LV5", "1215", "今日抽奖次数已用完"),
            id="already-exhausted-idempotent",
        ),
    ],
)
async def test_iqiyi_full_daily_flow_and_uuid4_device(monkeypatch, lotto_reply, shake_reply, expected_log_parts):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: 1765286400.0)
    seen = []
    replies = [
        IQY_GROWTH_INIT,
        IQY_SIGN_OK,
        {"code": "A00000", "msg": "成功"},
        {"code": "A00000", "msg": "成功"},
        lotto_reply,
        shake_reply,
        IQY_GROWTH_FINAL,
        LOG_OK,
    ]
    env = {"variables": {"cookie": IQY_COOKIE}, "session": []}
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("iqiyi-signin.json"), env, proxies=[])
    assert len(seen) == 8
    assert seen[0].url == f"https://serv.vip.iqiyi.com/vipgrowth/query.action?P00001={IQY_TOKEN}"
    sign_parts = urlsplit(seen[1].url)
    assert (seen[1].method, sign_parts.netloc, sign_parts.path) == (
        "POST",
        "community.iqiyi.com",
        "/openApi/task/execute",
    )
    sign_qs = parse_qs(sign_parts.query)
    assert sign_qs["timestamp"] == ["1765286400000"]
    assert sign_qs["appKey"] == ["lequ_rn"]
    assert sign_qs["agenttype"] == ["20"]
    assert sign_qs["agentversion"] == ["15.5.5"]
    assert sign_qs["srcplatform"] == ["20"]
    assert sign_qs["appver"] == ["15.5.5"]
    assert sign_qs["sign"] == ["5993a98fc24705395d1a29758d04cc56"]
    assert json.loads(seen[1].body.decode("utf-8")) == {
        "natural_month_sign": {
            "verticalCode": "iQIYI",
            "agentVersion": "15.4.6",
            "authCookie": IQY_TOKEN,
            "taskCode": "iQIYI_mofhr",
            "dfp": IQY_DFP,
            "qyid": "dev0",
            "agentType": 20,
            "signFrom": 1,
        }
    }
    assert seen[2].url == f"https://pcell.iqiyi.com/lotto/giveTimes?actCode=bcf9d354bc9f677c&timesCode=browseWeb&P00001={IQY_TOKEN}"
    assert seen[3].url == f"https://pcell.iqiyi.com/lotto/giveTimes?actCode=bcf9d354bc9f677c&timesCode=bookingMovie&P00001={IQY_TOKEN}"
    assert seen[4].url == f"https://pcell.iqiyi.com/lotto/lottery?actCode=bcf9d354bc9f677c&P00001={IQY_TOKEN}"
    shake_parts = urlsplit(seen[5].url)
    assert (shake_parts.scheme, shake_parts.netloc, shake_parts.path) == (
        "https",
        "act.vip.iqiyi.com",
        "/shake-api/lottery",
    )
    shake_qs = parse_qs(shake_parts.query)
    assert shake_qs["actCode"] == ["0k9GkUcjqqj4tne8"]
    assert shake_qs["version"] == ["15.4.6"]
    assert shake_qs["agentType"] == ["12"]
    assert shake_qs["platform"] == ["bb35a104d95490f6"]
    assert shake_qs["dfp"] == [IQY_DFP]
    assert shake_qs["qyid"] == ["dev0"]
    assert shake_qs["freeLotteryNum"] == ["3"]
    assert shake_qs["P00001"] == [IQY_TOKEN]
    assert uuid.UUID(shake_qs["deviceID"][0]).version == 4
    assert seen[6].url == seen[0].url
    summary = unicode_content(seen[7])
    for part in expected_log_parts:
        assert part in summary
    assert IQY_TOKEN not in summary and IQY_TOKEN not in out["variables"]["__log__"]


@pytest.mark.parametrize(
    "sign_reply,expected_log_parts",
    [
        pytest.param(
            {
                "code": "A00000",
                "msg": "成功",
                "data": {
                    "code": "A0000",
                    "msg": "成功",
                    "data": {"signDays": 3, "rewards": [{"rewardType": 3, "rewardCount": 5}]},
                },
            },
            ("LV5", "月累 3 天", "积分 +5"),
            id="points-only-reward-zero-growth",
        ),
        pytest.param(
            {
                "code": "A00000",
                "msg": "成功",
                "data": {"code": "A0014", "msg": "用户签到次数已经到达上限", "data": None},
            },
            ("LV5", "今日 +0"),
            id="already-capped-a0014-zero-growth",
        ),
    ],
)
async def test_iqiyi_points_only_or_already_capped_allows_zero_growth_readback(
    monkeypatch, sign_reply, expected_log_parts
):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [
        IQY_GROWTH_INIT,
        sign_reply,
        {"code": "A00000", "msg": "成功"},
        {"code": "A00000", "msg": "成功"},
        {"code": "Q00701", "msg": "今日抽奖次数已用完", "data": {}},
        {"code": "Q00700", "msg": "抽奖次数用完"},
        IQY_GROWTH_INIT,
        LOG_OK,
    ]
    env = {"variables": {"cookie": IQY_COOKIE}, "session": []}
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("iqiyi-signin.json"), env, proxies=[])
    assert len(seen) == 8
    summary = unicode_content(seen[7])
    for part in expected_log_parts:
        assert part in summary
    assert IQY_TOKEN not in summary and IQY_TOKEN not in out["variables"]["__log__"]


@pytest.mark.parametrize(
    "cookie,replies,expected_calls,err_pattern",
    [
        pytest.param("QC005=dev0; P00003=u100", [IQY_GROWTH_INIT], 1, "Fail assert", id="missing-p00001"),
        pytest.param(IQY_COOKIE, [{"code": "Q00304", "msg": "用户未登录"}], 1, "Fail assert|AUTH_EXPIRED", id="q00304-first-step"),
        pytest.param(IQY_COOKIE, [{"code": "A00001", "msg": "非预期错误"}], 1, "Fail assert", id="non-a00000-first-step"),
        pytest.param(
            IQY_COOKIE,
            [IQY_GROWTH_INIT, {"code": "A00000", "data": {"code": "Q00501", "msg": "接口异常"}}],
            2,
            "Fail assert",
            id="outer-a00000-inner-error",
        ),
        pytest.param(
            IQY_COOKIE,
            [
                IQY_GROWTH_INIT,
                IQY_SIGN_OK,
                {"code": "A00000", "msg": "ok"},
                {"code": "A00000", "msg": "ok"},
                {"code": "A00000", "msg": "ok", "data": {}},
                {"code": "Q00304", "msg": "请先登录"},
            ],
            6,
            "Fail assert|AUTH_EXPIRED",
            id="shake-unauthenticated",
        ),
        pytest.param(
            IQY_COOKIE,
            [
                IQY_GROWTH_INIT,
                IQY_SIGN_OK,
                {"code": "A00000", "msg": "ok"},
                {"code": "A00000", "msg": "ok"},
                {"code": "A00000", "msg": "ok", "data": {}},
                {"code": "Q00301", "msg": "参数错误"},
            ],
            6,
            "Fail assert",
            id="shake-param-error-q00301",
        ),
        pytest.param(
            IQY_COOKIE,
            [
                IQY_GROWTH_INIT,
                IQY_SIGN_OK,
                {"code": "A00000", "msg": "ok"},
                {"code": "A00000", "msg": "ok"},
                {"code": "A00000", "msg": "ok", "data": {}},
                {"code": "A00000", "msg": "成功", "data": {"title": "成长值"}},
                IQY_GROWTH_INIT,
            ],
            7,
            "Fail assert",
            id="readback-zero-growth-fail-closed",
        ),
    ],
)
async def test_iqiyi_negative_cases(monkeypatch, cookie, replies, expected_calls, err_pattern):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": cookie}, "session": []}
    with pytest.raises(Exception, match=err_pattern):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("iqiyi-signin.json"), env, proxies=[])
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 3. cmcc-qwhd-wechat-signin.json
# ---------------------------------------------------------------------------

WX_ROOT = "https://wx.10086.cn/qwhdhub/api/mark"
WX_COOKIE = "wx_cmcc_sid=synthetic_cmcc_wx_cookie"
WX_USER_OK = {"code": "SUCCESS", "data": {"channel": "wechat"}}


def wx_prize(marked, times=3, total=7):
    return {"code": "SUCCESS", "data": {"todayMarked": marked, "markedTimes": times, "totalMarkTimes": total}}


@pytest.mark.parametrize("marked_val", [True, 1])
async def test_cmcc_wechat_already_signed_skips_mark(monkeypatch, marked_val):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": WX_COOKIE, "wx_today_marked": "false"}, "session": []}
    out, _ = await offline_fetcher(monkeypatch, [WX_USER_OK, wx_prize(marked_val, 4, 7), LOG_OK], seen).do_fetch(
        load_tpl("cmcc-qwhd-wechat-signin.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:2]] == [
        ("POST", f"{WX_ROOT}/user/info"),
        ("POST", f"{WX_ROOT}/info/prizeInfo"),
    ]
    assert len(seen) == 3
    summary = unicode_content(seen[2])
    assert "4/7" in summary and "synthetic_cmcc_wx_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "pending_val,mark_reply,after_val",
    [
        pytest.param(False, {"code": "SUCCESS", "data": {"prizeName": "100M流量"}}, True, id="bool-success"),
        pytest.param(0, {"code": "PRIZE_NO_CONFIG", "data": {}}, 1, id="int-no-prize-config"),
    ],
)
async def test_cmcc_wechat_pending_marks_and_confirms(monkeypatch, pending_val, mark_reply, after_val):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": WX_COOKIE}, "session": []}
    replies = [WX_USER_OK, wx_prize(pending_val, 2, 7), mark_reply, wx_prize(after_val, 3, 7), LOG_OK]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("cmcc-qwhd-wechat-signin.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("POST", f"{WX_ROOT}/user/info"),
        ("POST", f"{WX_ROOT}/info/prizeInfo"),
        ("POST", f"{WX_ROOT}/do/mark"),
        ("POST", f"{WX_ROOT}/info/prizeInfo"),
    ]
    assert len(seen) == 5
    for req in seen[:4]:
        assert req.body == b"{}"
        assert req.headers["Content-Type"] == "application/json;charset=UTF-8"
        assert req.headers["x-requested-with"] == "XMLHttpRequest"
        assert req.headers["login-check"] == "1"
        assert req.headers["Origin"] == "https://wx.10086.cn"
        assert req.headers["Referer"] == "https://wx.10086.cn/qwhdhub/qwhdmark/1021122301"
        assert "MicroMessenger" in req.headers["User-Agent"]
        assert req.headers["Cookie"] == WX_COOKIE
    summary = unicode_content(seen[4])
    assert "3/7" in summary and "synthetic_cmcc_wx_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "replies,expected_calls,err_pattern",
    [
        pytest.param([{"code": "SUCCESS", "data": {"channel": "app"}}], 1, "Fail assert", id="wrong-channel-app"),
        pytest.param([{"code": "GOTO_LOGIN", "data": {"channel": "wechat"}}], 1, "Fail assert", id="goto-login"),
        pytest.param([{"message": "账号已在其他设备登录"}], 1, "AUTH_EXPIRED", id="revoked-session"),
        pytest.param(
            [WX_USER_OK, wx_prize(False), {"code": "CAPTCHA", "msg": "请完成验证"}],
            3,
            "Fail assert|CHALLENGE_BLOCKED",
            id="captcha-on-mark",
        ),
        pytest.param(
            [WX_USER_OK, wx_prize(False), {"code": "SUCCESS"}, wx_prize(False)],
            4,
            "Fail assert",
            id="submit-200-but-readback-still-unmarked",
        ),
    ],
)
async def test_cmcc_wechat_negative_cases(monkeypatch, replies, expected_calls, err_pattern):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": WX_COOKIE}, "session": []}
    with pytest.raises(Exception, match=err_pattern):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("cmcc-qwhd-wechat-signin.json"), env, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 4. cmcc-starday-signin.json
# ---------------------------------------------------------------------------

QQT_ROOT = "https://qqt.cmicrwx.cn/2016tyjf/xhmqqthy"
QQT_COOKIE = "qqt_sid=synthetic_qqt_cookie"
QQT_INFO_SIGNED = {"status": 1, "data": {"signDates": [{"date": "2026-12-09", "signStatus": 1}]}}
QQT_INFO_PENDING = {
    "status": "1",
    "data": {"signDates": [{"date": "2026-12-08", "signStatus": 1}, {"date": "2026-12-09", "signStatus": 0}]},
}


async def test_cmcc_starday_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": QQT_COOKIE, "qqt_sign_state": "0"}, "session": []}
    replies = [{"status": 1, "data": {"userLevel": "3"}}, QQT_INFO_SIGNED, LOG_OK]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("cmcc-starday-signin.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:2]] == [
        ("POST", f"{QQT_ROOT}/member/func/queryVipLevel.do"),
        ("GET", f"{QQT_ROOT}/sign/info"),
    ]
    assert len(seen) == 3
    assert seen[0].body == b"sspId=75628&tag=qqtindex"
    summary = unicode_content(seen[2])
    assert "等级 3" in summary and "synthetic_qqt_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize("level", [0, "8"])
async def test_cmcc_starday_pending_submits_and_confirms(monkeypatch, level):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": QQT_COOKIE}, "session": []}
    replies = [
        {"status": "1", "data": {"userLevel": level}},
        QQT_INFO_PENDING,
        {"status": 1, "msg": "ok"},
        QQT_INFO_SIGNED,
        LOG_OK,
    ]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("cmcc-starday-signin.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("POST", f"{QQT_ROOT}/member/func/queryVipLevel.do"),
        ("GET", f"{QQT_ROOT}/sign/info"),
        ("POST", f"{QQT_ROOT}/sign/sign"),
        ("GET", f"{QQT_ROOT}/sign/info"),
    ]
    assert len(seen) == 5
    assert json.loads(seen[2].body.decode("utf-8")) == {"sspid": "75628"}
    summary = unicode_content(seen[4])
    assert f"等级 {level}" in summary and "synthetic_qqt_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "replies,expected_calls,err_pattern",
    [
        pytest.param([{"status": 1, "data": {"userLevel": "6"}}], 1, "Fail assert", id="non-gotone-level-6"),
        pytest.param([{"status": 1, "data": {"userLevel": 7}}], 1, "Fail assert", id="non-gotone-level-7"),
        pytest.param([{"status": -10, "msg": "未登录"}], 1, "Fail assert|AUTH_EXPIRED", id="unauthenticated-minus-10"),
        pytest.param([{"message": "账号已在其他设备登录"}], 1, "AUTH_EXPIRED", id="revoked-session"),
        pytest.param(
            [{"status": 1, "data": {"userLevel": "2"}}, {"status": 1, "data": {"signDates": []}}],
            2,
            "Fail assert",
            id="empty-sign-dates",
        ),
        pytest.param(
            [
                {"status": 1, "data": {"userLevel": "2"}},
                QQT_INFO_PENDING,
                {"status": 1},
                QQT_INFO_PENDING,
            ],
            4,
            "Fail assert",
            id="submit-200-but-readback-still-has-pending",
        ),
    ],
)
async def test_cmcc_starday_negative_cases(monkeypatch, replies, expected_calls, err_pattern):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": QQT_COOKIE}, "session": []}
    with pytest.raises(Exception, match=err_pattern):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("cmcc-starday-signin.json"), env, proxies=[])
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 5. cmcc-wednesday-streak.json
# ---------------------------------------------------------------------------

WED_ROOT = "https://wx.10086.cn/hlwyxhdhub/api/wedrecharge"
WED_BROWSE = "https://wx.10086.cn/qwhdhub/qwhdmark/1021122301"
WED_COOKIE = "wed_sid=synthetic_cmcc_wed_cookie"


async def test_cmcc_wednesday_already_signed_stops_without_finish(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    already_reply = {
        "code": "SUCCESS",
        "data": {
            "isTodaySign": 1,
            "continueDays": 3,
            "taskList": [
                {"day": 1, "taskId": "llym", "status": 1},
                {"day": 3, "taskId": "yqyh", "status": 1},
                {"day": 5, "taskId": "czhf", "status": 0},
            ],
        },
    }
    env = {"variables": {"cookie": WED_COOKIE, "wed_today_sign": "0", "wed_task_id": "ljdk2"}, "session": []}
    out, _ = await offline_fetcher(monkeypatch, [already_reply, LOG_OK], seen).do_fetch(
        load_tpl("cmcc-wednesday-streak.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:1]] == [("POST", f"{WED_ROOT}/querySignActInfo")]
    assert len(seen) == 2
    summary = unicode_content(seen[1])
    assert "累计 3 天" in summary and "synthetic_cmcc_wed_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize("task_id", ["ljdk2", "ljdk4", "ljdk6", "ljdk7"])
async def test_cmcc_wednesday_pure_checkin_submits_and_confirms(monkeypatch, task_id):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    pending = {"code": "SUCCESS", "data": {"isTodaySign": 0, "continueDays": 1, "taskId": task_id}}
    confirmed = {"code": "SUCCESS", "data": {"isTodaySign": 1, "continueDays": 2}}
    env = {"variables": {"cookie": WED_COOKIE}, "session": []}
    out, _ = await offline_fetcher(monkeypatch, [pending, {"code": "SUCCESS"}, confirmed, LOG_OK], seen).do_fetch(
        load_tpl("cmcc-wednesday-streak.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:3]] == [
        ("POST", f"{WED_ROOT}/querySignActInfo"),
        ("POST", f"{WED_ROOT}/signFinishTask"),
        ("POST", f"{WED_ROOT}/querySignActInfo"),
    ]
    assert len(seen) == 4
    assert json.loads(seen[1].body.decode("utf-8")) == {"taskId": task_id}
    summary = unicode_content(seen[3])
    assert "累计 2 天" in summary and "synthetic_cmcc_wed_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


async def test_cmcc_wednesday_llym_browses_page_before_finish(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    pending_list = {
        "code": "SUCCESS",
        "data": {
            "isTodaySign": "0",
            "signDays": 0,
            "taskList": [
                {"day": 1, "taskId": "llym", "status": 0},
                {"day": 3, "taskId": "yqyh", "status": 0},
                {"day": 5, "taskId": "czhf", "status": 0},
            ],
        },
    }
    confirmed = {"code": "SUCCESS", "data": {"isTodaySign": "1", "signDays": 1}}
    env = {"variables": {"cookie": WED_COOKIE}, "session": []}
    replies = [
        pending_list,
        "<!DOCTYPE html><html><head><title>签到有礼</title></head><body>ok</body></html>",
        {"code": "SUCCESS"},
        confirmed,
        LOG_OK,
    ]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("cmcc-wednesday-streak.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("POST", f"{WED_ROOT}/querySignActInfo"),
        ("GET", WED_BROWSE),
        ("POST", f"{WED_ROOT}/signFinishTask"),
        ("POST", f"{WED_ROOT}/querySignActInfo"),
    ]
    assert len(seen) == 5
    assert json.loads(seen[2].body.decode("utf-8")) == {"taskId": "llym"}
    summary = unicode_content(seen[4])
    assert "累计 1 天" in summary and "synthetic_cmcc_wed_cookie" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "replies,expected_calls,err_pattern",
    [
        pytest.param(
            [{"code": "SUCCESS", "data": {"isTodaySign": 0, "taskId": "yqyh"}}],
            1,
            "官方App手工完成",
            id="day3-invite-yqyh-direct",
        ),
        pytest.param(
            [
                {
                    "code": "SUCCESS",
                    "data": {
                        "isTodaySign": 0,
                        "taskList": [
                            {"day": 1, "taskId": "llym", "status": 1},
                            {"day": 2, "taskId": "ljdk2", "status": 1},
                            {"day": 3, "taskId": "yqyh", "status": 0},
                            {"day": 4, "taskId": "ljdk4", "status": 0},
                        ],
                    },
                }
            ],
            1,
            "官方App手工完成",
            id="day3-invite-yqyh-tasklist",
        ),
        pytest.param(
            [{"code": "SUCCESS", "data": {"isTodaySign": 0, "taskId": "czhf"}}],
            1,
            "官方App手工完成",
            id="day5-recharge-czhf-direct",
        ),
        pytest.param(
            [
                {
                    "code": "SUCCESS",
                    "data": {
                        "isTodaySign": 0,
                        "taskList": [
                            {"day": 4, "taskId": "ljdk4", "status": 1},
                            {"day": 5, "taskId": "czhf", "status": 0},
                            {"day": 6, "taskId": "ljdk6", "status": 0},
                        ],
                    },
                }
            ],
            1,
            "官方App手工完成",
            id="day5-recharge-czhf-tasklist",
        ),
        pytest.param([{"code": "GOTO_LOGIN", "msg": "请先登录"}], 1, "Fail assert|AUTH_EXPIRED", id="goto-login"),
        pytest.param([{"message": "账号已在其他设备登录"}], 1, "AUTH_EXPIRED", id="revoked-session"),
        pytest.param(
            [
                {"code": "SUCCESS", "data": {"isTodaySign": 0, "taskId": "ljdk2"}},
                {"code": "SUCCESS"},
                {"code": "SUCCESS", "data": {"isTodaySign": 0, "taskId": "ljdk2"}},
            ],
            3,
            "Fail assert",
            id="submit-200-but-readback-still-unsigned",
        ),
    ],
)
async def test_cmcc_wednesday_negative_cases(monkeypatch, replies, expected_calls, err_pattern):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": WED_COOKIE}, "session": []}
    with pytest.raises(Exception, match=err_pattern):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("cmcc-wednesday-streak.json"), env, proxies=[]
        )
    assert len(seen) == expected_calls
    assert all("signFinishTask" not in r.url for r in seen) or expected_calls == 3

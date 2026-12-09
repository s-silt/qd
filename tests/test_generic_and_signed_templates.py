"""Offline contract tests for PCBeta, universal bases, HMAC/MD5 signers, and CMCC Lingxi SSE."""

import hashlib
import hmac
import json
import uuid
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from tornado.httpclient import HTTPResponse
from tornado.httputil import HTTPHeaders

import config
from libs.fetcher import Fetcher
from tests.signin_fixtures import TEMPLATES

LOG_OK = {"状态": "200", "转换后": "离线脱敏日志已生成"}
REVOKED = {"message": "账号已在其他设备登录", "data": {"msg": "今日已签到"}}
# 2025-12-09 13:20:00 UTC == 2025-12-09 21:20:00 Asia/Shanghai (UTC+8)
FIXED_TS = 1765286400.25


def load_tpl(filename: str):
    return json.loads((TEMPLATES / filename).read_text(encoding="utf-8"))


def unicode_content(req) -> str:
    assert req.method == "POST"
    assert urlsplit(req.url).path == "/util/unicode"
    return parse_qs(req.body.decode("utf-8"), strict_parsing=True)["content"][0]


def make_response(req, reply):
    if isinstance(reply, tuple) and len(reply) == 3:
        status, headers, body = reply
        hdrs = HTTPHeaders(headers)
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False)
        raw = body.encode("utf-8") if isinstance(body, str) else body
        return HTTPResponse(req, status, headers=hdrs, buffer=BytesIO(raw), request_time=0.001)
    status, body = reply if isinstance(reply, tuple) else (200, reply)
    if isinstance(body, dict):
        mime, body = "application/json; charset=utf-8", json.dumps(body, ensure_ascii=False)
    else:
        mime = "text/html; charset=utf-8"
    return HTTPResponse(
        req,
        status,
        headers=HTTPHeaders({"Content-Type": mime}),
        buffer=BytesIO(body.encode("utf-8")),
        request_time=0.001,
    )


def make_fetcher(monkeypatch, replies, seen):
    async def respond(req):
        seen.append(req)
        return make_response(req, replies[len(seen) - 1])

    fetcher = Fetcher()
    monkeypatch.setattr(fetcher, "client", SimpleNamespace(fetch=respond))
    return fetcher


# ---------------------------------------------------------------------------
# 1. pcbeta-signin.json (aligned with libs/signin_pcbeta.py)
# ---------------------------------------------------------------------------

PCB_COOKIE = "pcb_auth=synth_pcbeta_ck"


def pcb_page(body: str) -> str:
    return (
        '<html><head><title>站点任务</title></head><body>'
        '<div id="ct"><div class="mn">' + body + "</div>"
        '<div class="appl"><a href="home.php?mod=task&amp;item=done">已完成的任务</a></div>'
        "</div></body></html>"
    )


def pcb_row(tid: str, title: str, pb: int, status_html: str) -> str:
    return (
        f'<tr><td><a href="home.php?mod=task&amp;do=view&amp;id={tid}">{title}</a></td>'
        f"<td>积分 PB币 {pb}</td><td><p>{status_html}</p></td></tr>"
    )


PCB_NEW_PENDING = pcb_page(
    "<table>"
    + pcb_row("81", "每日打卡活动", 999, '<a href="home.php?mod=task&amp;do=apply&amp;id=81">立即申请</a>')
    + pcb_row("47", "每日打卡", 7, '<a href="home.php?mod=task&amp;do=apply&amp;id=47">立即申请</a>')
    + "</table>"
)
PCB_NEW_DONE = pcb_page("<table>" + pcb_row("81", "每日打卡活动", 999, "可申请") + "</table>")
PCB_DETAIL_47 = pcb_page(
    '<div>每日打卡</div><a href="home.php?mod=task&amp;do=apply&amp;id=47">立即申请</a>'
)
PCB_APPLY_OK = pcb_page('<div id="messagetext">任务申请已提交。</div>')
PCB_APPLY_NEED_DRAW = pcb_page(
    '<div id="messagetext">已申请，请点击 <a href="home.php?mod=task&amp;do=draw&amp;id=47">领取奖励</a></div>'
)
PCB_DRAW_OK = pcb_page('<div id="messagetext">恭喜您，任务已成功完成。</div>')
PCB_DONE_TODAY_SPAN = pcb_page(
    "<table>"
    + pcb_row("81", "每日打卡活动", 999, "完成于 2025-12-09 06:45")
    + pcb_row("47", "每日打卡", 7, '完成于 <span title="2025-12-09 21:20">刚刚</span>')
    + "</table>"
)
PCB_DONE_TODAY_TEXT = pcb_page(
    "<table>"
    + pcb_row("81", "每日打卡活动", 999, "完成于 2025-12-09 06:45")
    + pcb_row("47", "每日打卡", 7, "完成于 2025-12-09 08:17")
    + "</table>"
)
PCB_DONE_YESTERDAY = pcb_page(
    "<table>" + pcb_row("47", "每日打卡", 7, "完成于 2025-12-08 09:23") + "</table>"
)
PCB_DONE_WRONG_ID = pcb_page(
    "<table>" + pcb_row("81", "每日打卡", 999, "完成于 2025-12-09 06:45") + "</table>"
)


async def test_pcbeta_pending_views_detail_applies_and_confirms_today_receipt(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    replies = [PCB_NEW_PENDING, PCB_DETAIL_47, PCB_APPLY_OK, PCB_DONE_TODAY_SPAN, LOG_OK]
    out, _ = await make_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("pcbeta-signin.json"), {"variables": {"cookie": PCB_COOKIE}, "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("GET", "https://i.pcbeta.com/home.php?mod=task"),
        ("GET", "https://i.pcbeta.com/home.php?mod=task&do=view&id=47"),
        ("GET", "https://i.pcbeta.com/home.php?mod=task&do=apply&id=47"),
        ("GET", "https://i.pcbeta.com/home.php?mod=task&item=done"),
    ]
    assert seen[2].headers["Referer"] == "https://i.pcbeta.com/home.php?mod=task&do=view&id=47"
    summary = unicode_content(seen[4])
    assert "2025-12-09 21:20" in summary and "7 PB币" in summary
    assert "999" not in summary and "synth_pcbeta_ck" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


async def test_pcbeta_pending_follows_optional_draw_before_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    replies = [PCB_NEW_PENDING, PCB_DETAIL_47, PCB_APPLY_NEED_DRAW, PCB_DRAW_OK, PCB_DONE_TODAY_TEXT, LOG_OK]
    await make_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("pcbeta-signin.json"), {"variables": {"cookie": PCB_COOKIE}, "session": []}, proxies=[]
    )
    assert seen[3].url == "https://i.pcbeta.com/home.php?mod=task&do=draw&id=47"
    assert seen[4].url == "https://i.pcbeta.com/home.php?mod=task&item=done"


async def test_pcbeta_already_done_skips_apply_and_reads_today_receipt(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    env = {"variables": {"cookie": PCB_COOKIE, "pcb_task_id": "47"}, "session": []}
    await make_fetcher(monkeypatch, [PCB_NEW_DONE, PCB_DONE_TODAY_TEXT, LOG_OK], seen).do_fetch(
        load_tpl("pcbeta-signin.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:2]] == [
        ("GET", "https://i.pcbeta.com/home.php?mod=task"),
        ("GET", "https://i.pcbeta.com/home.php?mod=task&item=done"),
    ]
    assert all("do=apply" not in r.url and "do=draw" not in r.url for r in seen)
    assert "2025-12-09 08:17" in unicode_content(seen[2])


@pytest.mark.parametrize(
    "cookie,replies,expected_calls,err",
    [
        pytest.param(PCB_COOKIE, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("", [PCB_NEW_DONE], 1, "Fail assert", id="empty-cookie"),
        pytest.param(PCB_COOKIE, [PCB_NEW_DONE, PCB_DONE_YESTERDAY], 2, "Fail assert", id="stale-yesterday-already"),
        pytest.param(
            PCB_COOKIE,
            [PCB_NEW_PENDING, PCB_DETAIL_47, PCB_APPLY_OK, PCB_DONE_YESTERDAY],
            4,
            "Fail assert",
            id="apply-200-but-readback-yesterday",
        ),
        pytest.param(
            PCB_COOKIE,
            [PCB_NEW_PENDING, PCB_DETAIL_47, PCB_APPLY_OK, PCB_DONE_WRONG_ID],
            4,
            "Fail assert",
            id="apply-200-but-wrong-task-id",
        ),
    ],
)
async def test_pcbeta_rejects_invalid_stale_and_mismatched_receipt(monkeypatch, cookie, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("pcbeta-signin.json"), {"variables": {"cookie": cookie}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 2. newapi-token-signin.json (universal passwordless token base)
# ---------------------------------------------------------------------------

NA_VARS = {"base_url": "https://voapi.example.net", "access_token": "synth_voapi_tok", "user_id": "108"}
NA_PENDING = {"success": True, "data": {"stats": {"checked_in_today": False, "checkin_count": 2}}}
NA_SIGNED = {"success": True, "data": {"stats": {"checked_in_today": True, "checkin_count": 3}}}
NA_SIGN_OK = {"success": True, "data": {"quota_awarded": 250000}}
NA_SELF = {"success": True, "data": {"quota": 1750000, "username": "dev_ops"}}


async def test_newapi_generic_pending_and_idempotent_and_guards(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await make_fetcher(monkeypatch, [NA_PENDING, NA_SIGN_OK, NA_SIGNED, NA_SELF, LOG_OK], seen).do_fetch(
        load_tpl("newapi-token-signin.json"), {"variables": dict(NA_VARS), "session": []}, proxies=[]
    )
    assert [r.method for r in seen[:4]] == ["GET", "POST", "GET", "GET"]
    assert "synth_voapi_tok" not in unicode_content(seen[4])

    seen_idem = []
    await make_fetcher(monkeypatch, [NA_SIGNED, NA_SELF, LOG_OK], seen_idem).do_fetch(
        load_tpl("newapi-token-signin.json"), {"variables": {**NA_VARS, "na_signed": "false"}, "session": []}, proxies=[]
    )
    assert all(r.method == "GET" for r in seen_idem[:2])

    for bad_vars, bad_replies, err in (
        (NA_VARS, [REVOKED], "AUTH_EXPIRED"),
        ({**NA_VARS, "base_url": "http://voapi.example.net"}, [NA_PENDING], "Fail assert"),
        (NA_VARS, [NA_PENDING, NA_SIGN_OK, NA_PENDING], "Fail assert"),
    ):
        s_bad = []
        with pytest.raises(Exception, match=err):
            await make_fetcher(monkeypatch, bad_replies, s_bad).do_fetch(
                load_tpl("newapi-token-signin.json"), {"variables": dict(bad_vars), "session": []}, proxies=[]
            )


# ---------------------------------------------------------------------------
# 3. nexusphp-pt-signin.json
# ---------------------------------------------------------------------------

PT_VARS = {"base_url": "https://pt.example.org/", "cookie": "c_secure_uid=synth_pt_uid; c_secure_pass=synth_pt_pw"}
PT_FRESH_HTML = (
    '<html><head><title>签到</title></head><body><a href="logout.php">退出</a>'
    '<p>这是您的第 <b>128</b> 次签到，已连续签到 <b>15</b> 天，本次签到获得 <b>50</b> 个魔力值。</p></body></html>'
)
PT_ALREADY_HTML = (
    '<html><head><title>签到</title></head><body><a href="logout.php">退出</a>'
    '<p>您今天已经签到过了，请勿重复刷新。签到已得 50</p></body></html>'
)


async def test_nexusphp_fresh_checkin_confirms_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await make_fetcher(monkeypatch, [PT_FRESH_HTML, PT_ALREADY_HTML, LOG_OK], seen).do_fetch(
        load_tpl("nexusphp-pt-signin.json"), {"variables": dict(PT_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:2]] == [
        ("GET", "https://pt.example.org/attendance.php"),
        ("GET", "https://pt.example.org/attendance.php"),
    ]
    summary = unicode_content(seen[2])
    assert "+50 魔力值" in summary and "15 天" in summary and "128 次" in summary
    assert "synth_pt_pw" not in summary


async def test_nexusphp_already_signed_uses_single_get(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**PT_VARS, "pt_fresh": "这是您的第"}, "session": []}
    await make_fetcher(monkeypatch, [PT_ALREADY_HTML, LOG_OK], seen).do_fetch(
        load_tpl("nexusphp-pt-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(PT_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param(PT_VARS, [(302, {"Location": "/login.php"}, "")], 1, "AUTH_EXPIRED", id="redirect-login-php"),
        pytest.param(
            PT_VARS,
            ['<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>'],
            1,
            "CHALLENGE_BLOCKED",
            id="cloudflare-shield",
        ),
        pytest.param({**PT_VARS, "base_url": "http://pt.example.org"}, [PT_FRESH_HTML], 1, "Fail assert", id="non-https"),
        pytest.param(
            PT_VARS,
            [PT_FRESH_HTML, '<html><body><a href="logout.php">退出</a><p>未知页面</p></body></html>'],
            2,
            "Fail assert",
            id="readback-not-confirmed",
        ),
    ],
)
async def test_nexusphp_rejects_login_shield_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("nexusphp-pt-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 4. wp-zibll-signin.json
# ---------------------------------------------------------------------------

ZIB_VARS = {"base_url": "https://zib.example.com", "cookie": "wordpress_logged_in_xyz=synth_wp_ck"}
ZIB_PENDING_HTML = (
    '<html><body><a href="/wp-login.php?action=logout">退出</a>'
    '<a class="initiate-checkin" data-action="user_checkin" data-nonce="nonce_zib_77">签到领积分</a></body></html>'
)
ZIB_SIGNED_HTML = (
    '<html><body><a href="/wp-login.php?action=logout">退出</a>'
    '<a class="checkin-details">今日已签到</a></body></html>'
)
ZIB_AJAX_OK = {"error": False, "msg": "签到成功！积分+10 经验值+20", "data": {"integral": 10, "experience": 20}}


async def test_zibll_pending_submits_ajax_with_nonce_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await make_fetcher(monkeypatch, [ZIB_PENDING_HTML, ZIB_AJAX_OK, ZIB_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("wp-zibll-signin.json"), {"variables": dict(ZIB_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:3]] == [
        ("GET", "https://zib.example.com/"),
        ("POST", "https://zib.example.com/wp-admin/admin-ajax.php"),
        ("GET", "https://zib.example.com/"),
    ]
    form = parse_qs(seen[1].body.decode("utf-8"), strict_parsing=True)
    assert form == {
        "action": ["user_checkin"],
        "_wpnonce": ["nonce_zib_77"],
        "post_action_nonce": ["nonce_zib_77"],
    }
    summary = unicode_content(seen[3])
    assert "签到成功" in summary and "积分 +10" in summary and "经验 +20" in summary
    assert "synth_wp_ck" not in summary and "nonce_zib_77" not in summary


async def test_zibll_already_signed_skips_ajax_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**ZIB_VARS, "zib_already": ""}, "session": []}
    await make_fetcher(monkeypatch, [ZIB_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("wp-zibll-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all("admin-ajax.php" not in r.url for r in seen)


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(ZIB_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**ZIB_VARS, "base_url": "http://zib.example.com"}, [ZIB_PENDING_HTML], 1, "Fail assert", id="non-https"),
        pytest.param(ZIB_VARS, [ZIB_PENDING_HTML, "0"], 2, "Fail assert", id="wp-ajax-bare-zero"),
        pytest.param(
            ZIB_VARS,
            [ZIB_PENDING_HTML, {"error": True, "msg": "积分配置异常"}],
            2,
            "Fail assert",
            id="error-true-rejected",
        ),
        pytest.param(
            ZIB_VARS,
            [ZIB_PENDING_HTML, ZIB_AJAX_OK, ZIB_PENDING_HTML],
            3,
            "Fail assert",
            id="readback-still-initiate-checkin",
        ),
    ],
)
async def test_zibll_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("wp-zibll-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 5. flarum-generic-signin.json
# ---------------------------------------------------------------------------

FL_VARS = {"base_url": "https://forum.flarum.example", "cookie": "flarum_remember=synth_fl_rem"}
FL_HOME = '<html><body><script>var boot={"session":{"userId":88,"csrfToken":"synth_fl_csrf_99"}};</script></body></html>'
FL_USER_PENDING = {
    "data": {
        "type": "users",
        "id": "88",
        "attributes": {
            "username": "flarum_dev",
            "displayName": "Flarum测试",
            "canCheckin": True,
            "totalContinuousCheckIn": 4,
            "totalCheckinCount": 20,
            "money": 150,
        },
    }
}
FL_USER_SIGNED = {
    "data": {
        "type": "users",
        "id": "88",
        "attributes": {
            "username": "flarum_dev",
            "displayName": "Flarum测试",
            "canCheckin": False,
            "totalContinuousCheckIn": 5,
            "totalCheckinCount": 21,
            "money": 160,
        },
    }
}


async def test_flarum_generic_pending_patches_user_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [FL_HOME, FL_USER_PENDING, FL_USER_SIGNED, FL_USER_SIGNED, LOG_OK]
    await make_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("flarum-generic-signin.json"), {"variables": dict(FL_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("GET", "https://forum.flarum.example/"),
        ("GET", "https://forum.flarum.example/api/users/88"),
        ("POST", "https://forum.flarum.example/api/users/88"),
        ("GET", "https://forum.flarum.example/api/users/88"),
    ]
    assert seen[2].headers["X-HTTP-Method-Override"] == "PATCH"
    assert seen[2].headers["X-CSRF-Token"] == "synth_fl_csrf_99"
    assert json.loads(seen[2].body.decode("utf-8")) == {
        "data": {"type": "users", "id": "88", "attributes": {"canCheckin": False}}
    }
    summary = unicode_content(seen[4])
    assert "Flarum测试" in summary and "连签 5 天" in summary and "累计 21 天" in summary and "160" in summary
    assert "synth_fl_rem" not in summary and "synth_fl_csrf_99" not in summary


async def test_flarum_generic_already_signed_skips_patch(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**FL_VARS, "fl_can": "true"}, "session": []}
    await make_fetcher(monkeypatch, [FL_HOME, FL_USER_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("flarum-generic-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all(r.method == "GET" for r in seen[:2])


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(FL_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**FL_VARS, "base_url": "http://forum.flarum.example"}, [FL_HOME], 1, "Fail assert", id="non-https"),
        pytest.param(
            FL_VARS,
            ['<html><body><script>var boot={"session":{"userId":0,"csrfToken":"anon"}};</script></body></html>'],
            1,
            "Fail assert",
            id="guest-uid-zero",
        ),
        pytest.param(
            FL_VARS,
            [FL_HOME, {"data": {"type": "users", "id": "99", "attributes": {"canCheckin": False}}}],
            2,
            "Fail assert",
            id="mismatched-user-id",
        ),
        pytest.param(
            FL_VARS,
            [FL_HOME, FL_USER_PENDING, FL_USER_SIGNED, FL_USER_PENDING],
            4,
            "Fail assert",
            id="readback-canCheckin-still-true",
        ),
    ],
)
async def test_flarum_generic_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("flarum-generic-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 6. skland-signin.json (native HMAC-SHA256 + MD5 chain)
# ---------------------------------------------------------------------------

SK_TOKEN = "synth_skland_hg_token_24"
SK_DID = hashlib.md5(SK_TOKEN.encode("utf-8")).hexdigest()[:16]
SK_CRED = "synth_skland_cred_val"
SK_SIGN_KEY = "synth_skland_hmac_secret_key"
SK_GRANT_OK = {"status": 0, "msg": "OK", "data": {"code": "synth_grant_code", "uid": "1001"}}
SK_CRED_OK = {"code": 0, "message": "OK", "data": {"cred": SK_CRED, "token": SK_SIGN_KEY, "userId": "1001"}}
SK_BINDING_OK = {
    "code": 0,
    "message": "OK",
    "data": {
        "list": [
            {"appCode": "endfield", "bindingList": [{"uid": "999999", "nickName": "Decoy"}]},
            {"appCode": "arknights", "bindingList": [{"uid": "66778899", "nickName": "测试博士"}]},
        ]
    },
}
SK_CAL_PENDING = {
    "code": 0,
    "data": {
        "hasToday": False,
        "calendar": [
            {"resourceId": "2002", "count": 3, "available": False, "done": True},
            {"resourceId": "4001", "count": 500, "available": True, "done": False},
        ],
    },
}
SK_CAL_SIGNED = {
    "code": 0,
    "data": {
        "hasToday": True,
        "calendar": [
            {"resourceId": "2002", "count": 3, "available": False, "done": True},
            {"resourceId": "4001", "count": 500, "available": False, "done": True},
        ],
    },
}
SK_SIGN_OK = {"code": 0, "data": {"awards": [{"resource": {"name": "龙门币"}, "count": 500}]}}


def expected_skland_sign(path: str, query_or_body: str, ts: str) -> str:
    hca = json.dumps({"platform": "1", "timestamp": ts, "dId": SK_DID, "vName": "1.21.0"}, separators=(",", ":"))
    msg = f"{path}{query_or_body}{ts}{hca}"
    mac = hmac.new(SK_SIGN_KEY.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return hashlib.md5(mac.encode("utf-8")).hexdigest()


async def test_skland_pending_verifies_hmac_sha256_md5_chain_and_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    replies = [SK_GRANT_OK, SK_CRED_OK, SK_BINDING_OK, SK_CAL_PENDING, SK_SIGN_OK, SK_CAL_SIGNED, LOG_OK]
    out, _ = await make_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("skland-signin.json"), {"variables": {"token": SK_TOKEN}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:6]] == [
        ("POST", "/user/oauth2/v2/grant"),
        ("POST", "/api/v1/user/auth/generate_cred_by_code"),
        ("GET", "/api/v1/game/player/binding"),
        ("GET", "/api/v1/game/attendance"),
        ("POST", "/api/v1/game/attendance"),
        ("GET", "/api/v1/game/attendance"),
    ]
    ts = str(int(FIXED_TS) - 2)
    assert seen[2].headers["timestamp"] == ts
    assert seen[2].headers["sign"] == expected_skland_sign("/api/v1/game/player/binding", "", ts)
    assert seen[3].headers["sign"] == expected_skland_sign("/api/v1/game/attendance", "uid=66778899&gameId=1", ts)
    post_body = seen[4].body.decode("utf-8")
    assert post_body == '{"uid":"66778899","gameId":1}'
    assert seen[4].headers["sign"] == expected_skland_sign("/api/v1/game/attendance", post_body, ts)
    assert seen[5].headers["sign"] == expected_skland_sign("/api/v1/game/attendance", "uid=66778899&gameId=1", ts)

    summary = unicode_content(seen[6])
    assert "测试博士" in summary and "龙门币x500" in summary and "已领 2 天" in summary
    for secret in (SK_TOKEN, SK_CRED, SK_SIGN_KEY):
        assert secret not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


async def test_skland_already_signed_skips_post_attendance(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    env = {"variables": {"token": SK_TOKEN, "sk_claimable": "true"}, "session": []}
    replies = [SK_GRANT_OK, SK_CRED_OK, SK_BINDING_OK, SK_CAL_SIGNED, LOG_OK]
    await make_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("skland-signin.json"), env, proxies=[])
    assert len(seen) == 5
    assert all(not (r.method == "POST" and "/api/v1/game/attendance" in r.url) for r in seen)


@pytest.mark.parametrize(
    "token,replies,expected_calls,err",
    [
        pytest.param(SK_TOKEN, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("", [SK_GRANT_OK], 1, "Fail assert", id="empty-token"),
        pytest.param(
            SK_TOKEN,
            [SK_GRANT_OK, SK_CRED_OK, SK_BINDING_OK, SK_CAL_PENDING, SK_SIGN_OK, SK_CAL_PENDING],
            6,
            "Fail assert",
            id="readback-still-available",
        ),
    ],
)
async def test_skland_rejects_invalid_and_fake_success(monkeypatch, token, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("skland-signin.json"), {"variables": {"token": token}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 7. kurobbs-signin.json (game + community dual check-in mode)
# ---------------------------------------------------------------------------

KURO_DUAL_VARS = {
    "token": "synth_kuro_dual_tok",
    "role_id": "104621896",
    "user_id": "10065669",
    "game_id": "3",
    "server_id": "76402e5b20be2c39f095a152090afddc",
    "req_month": "12",
}
KURO_GOLD_0 = {"code": 200, "data": {"goldNum": 300}}
KURO_GOLD_1 = {"code": 200, "data": {"goldNum": 330}}
KURO_TASK_0 = {"code": 200, "data": {"dailyTask": [{"remark": "用户签到", "completeTimes": 0}]}}
KURO_TASK_1 = {"code": 200, "data": {"dailyTask": [{"remark": "用户签到", "completeTimes": 1}]}}
KURO_BBS_OK = {"code": 200, "data": {"continueDays": 9}}
KURO_GAME_0 = {"code": 200, "data": {"isSigIn": False, "sigInNum": 6}, "success": True}
KURO_GAME_1 = {"code": 200, "data": {"isSigIn": True, "sigInNum": 7}, "success": True}
KURO_GAME_SIGN_OK = {"code": 200, "data": {"todayList": [{"goodsId": 3, "goodsNum": 40}]}, "success": True}


async def test_kurobbs_dual_mode_signs_community_and_game_with_readbacks(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [
        KURO_GOLD_0,
        KURO_TASK_0,
        KURO_BBS_OK,
        KURO_TASK_1,
        KURO_GOLD_1,
        KURO_GAME_0,
        KURO_GAME_SIGN_OK,
        KURO_GAME_1,
        LOG_OK,
    ]
    await make_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("kurobbs-signin.json"), {"variables": dict(KURO_DUAL_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:8]] == [
        ("POST", "/encourage/gold/getTotalGold"),
        ("POST", "/encourage/level/getTaskProcess"),
        ("POST", "/user/signIn"),
        ("POST", "/encourage/level/getTaskProcess"),
        ("POST", "/encourage/gold/getTotalGold"),
        ("POST", "/encourage/signIn/initSignInV2"),
        ("POST", "/encourage/signIn/v2"),
        ("POST", "/encourage/signIn/initSignInV2"),
    ]
    game_form = parse_qs(seen[6].body.decode("utf-8"), strict_parsing=True)
    assert game_form["roleId"] == ["104621896"]
    assert game_form["userId"] == ["10065669"]
    assert game_form["reqMonth"] == ["12"]
    summary = unicode_content(seen[8])
    assert "连签 9 天" in summary and "330" in summary and "游戏签到已确认（月累 7 天）" in summary
    assert "synth_kuro_dual_tok" not in summary


async def test_kurobbs_dual_mode_already_signed_makes_zero_writes(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**KURO_DUAL_VARS, "kuro_signed": "0", "kuro_game_signed": "false"}, "session": []}
    await make_fetcher(monkeypatch, [KURO_GOLD_1, KURO_TASK_1, KURO_GAME_1, LOG_OK], seen).do_fetch(
        load_tpl("kurobbs-signin.json"), env, proxies=[]
    )
    assert len(seen) == 4
    assert all("/user/signIn" not in r.url and "/encourage/signIn/v2" not in r.url for r in seen)


async def test_kurobbs_dual_mode_fails_closed_when_game_readback_false(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [KURO_GOLD_1, KURO_TASK_1, KURO_GAME_0, KURO_GAME_SIGN_OK, KURO_GAME_0]
    with pytest.raises(Exception, match="Fail assert"):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("kurobbs-signin.json"), {"variables": dict(KURO_DUAL_VARS), "session": []}, proxies=[]
        )
    assert len(seen) == 5


# ---------------------------------------------------------------------------
# 8. sf-express-signin.json (MCS-MIMP-CORE MD5 signature + 丰蜜 balance)
# ---------------------------------------------------------------------------

SF_COOKIE = "sessionId=synth_sf_sess_01; _login_user_id_=8888; _login_mobile_=13800000000"
SF_ES_PENDING = {"success": True, "obj": {"totalPoint": 640, "taskTitleLevels": []}}
SF_ES_ALREADY = {"success": True, "obj": {"totalPoint": 645, "hasFinishSign": 1, "taskTitleLevels": []}}
SF_SIGN_FRESH = {
    "success": True,
    "obj": {"countDay": 4, "hasFinishSign": 0, "integralTaskSignPackageVOList": [{"packetName": "5积分"}]},
}
SF_SIGN_DONE = {"success": True, "obj": {"countDay": 4, "hasFinishSign": 1, "integralTaskSignPackageVOList": []}}
SF_HONEY_OK = {"success": True, "obj": {"usableHoney": 128}}


def expected_sf_sig(ts_ms: str) -> str:
    raw = f"token=wwesldfs29aniversaryvdld29&timestamp={ts_ms}&sysCode=MCS-MIMP-CORE"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def test_sf_express_pending_verifies_mcs_mimp_md5_and_honey(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    replies = [SF_ES_PENDING, SF_SIGN_FRESH, SF_SIGN_DONE, SF_HONEY_OK, LOG_OK]
    await make_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("sf-express-signin.json"), {"variables": {"cookie": SF_COOKIE}, "session": []}, proxies=[]
    )
    assert [urlsplit(r.url).path.rsplit("~", 1)[-1] for r in seen[:4]] == [
        "queryPointTaskAndSignFromES",
        "automaticSignFetchPackage",
        "automaticSignFetchPackage",
        "indexData",
    ]
    ts_ms = f"{int(FIXED_TS)}000"
    exp_sig = expected_sf_sig(ts_ms)
    for req in seen[:4]:
        assert req.headers["sysCode"] == "MCS-MIMP-CORE"
        assert req.headers["timestamp"] == ts_ms
        assert req.headers["signature"] == exp_sig
    assert json.loads(seen[3].body.decode("utf-8")) == {"inviteUserId": ""}
    summary = unicode_content(seen[4])
    assert "周累 4 天" in summary and "5积分" in summary and "640" in summary and "128" in summary
    assert "synth_sf_sess_01" not in summary and "13800000000" not in summary


async def test_sf_express_already_signed_skips_sign_endpoint(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    env = {"variables": {"cookie": SF_COOKIE, "sf_signed_pre": ""}, "session": []}
    await make_fetcher(monkeypatch, [SF_ES_ALREADY, SF_HONEY_OK, LOG_OK], seen).do_fetch(
        load_tpl("sf-express-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all("automaticSignFetchPackage" not in r.url for r in seen)


@pytest.mark.parametrize(
    "cookie,replies,expected_calls,err",
    [
        pytest.param(SF_COOKIE, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("", [SF_ES_PENDING], 1, "Fail assert", id="empty-cookie"),
        pytest.param(
            SF_COOKIE,
            [SF_ES_PENDING, SF_SIGN_FRESH, SF_SIGN_FRESH],
            3,
            "Fail assert",
            id="readback-hasFinishSign-still-zero",
        ),
    ],
)
async def test_sf_express_rejects_invalid_and_fake_success(monkeypatch, cookie, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: FIXED_TS)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("sf-express-signin.json"), {"variables": {"cookie": cookie}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 9. cmcc-lingxi-chat.json (native text/event-stream SSE parsing)
# ---------------------------------------------------------------------------

LX_AUTH = "synth_lingxi_auth_code_99"
LX_AGREE_OK = {"code": "0000", "message": "success", "data": {"status": 1}}
LX_SSE_OK = (
    200,
    {"Content-Type": "text/event-stream; charset=utf-8"},
    'data: {"delta":"您好，"}\n\ndata: {"delta":"请问有什么可以帮您？"}\n\ndata: [DONE]\n\n',
)


async def test_cmcc_lingxi_validates_auth_and_parses_sse_stream(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"authCode": LX_AUTH, "prompt": "你好灵犀"}, "session": []}
    out, _ = await make_fetcher(monkeypatch, [LX_AGREE_OK, LX_SSE_OK, LOG_OK], seen).do_fetch(
        load_tpl("cmcc-lingxi-chat.json"), env, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:2]] == [
        ("POST", "https://h.app.coc.10086.cn/lingxi/api/v1/getUserAgreementStatus"),
        ("POST", "https://h.app.coc.10086.cn/lingxi/api/v1/chat"),
    ]
    assert seen[0].headers["authCode"] == LX_AUTH
    assert seen[1].headers["Accept"] == "text/event-stream"
    payload = json.loads(seen[1].body.decode("utf-8"))
    assert payload["message"] == "你好灵犀" and payload["stream"] is True
    assert str(uuid.UUID(payload["sessionId"]))
    summary = unicode_content(seen[2])
    assert "收到 2 帧 SSE 回复" in summary and "首帧：您好，" in summary
    assert LX_AUTH not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param({"authCode": LX_AUTH}, [REVOKED], 1, "AUTH_EXPIRED", id="revoked-session"),
        pytest.param({"authCode": ""}, [LX_AGREE_OK], 1, "Fail assert", id="empty-auth-code"),
        pytest.param(
            {"authCode": LX_AUTH},
            [{"code": "401", "message": "authCode 已失效，请重新登录"}],
            1,
            "AUTH_EXPIRED",
            id="expired-auth-code-skips-chat",
        ),
        pytest.param(
            {"authCode": LX_AUTH},
            [LX_AGREE_OK, (200, {"Content-Type": "text/html; charset=utf-8"}, 'data: {"delta":"fake"}')],
            2,
            "Fail assert",
            id="non-sse-content-type-rejected",
        ),
        pytest.param(
            {"authCode": LX_AUTH},
            [LX_AGREE_OK, (200, {"Content-Type": "text/event-stream"}, "data: [DONE]\n\n")],
            2,
            "Fail assert",
            id="empty-sse-stream-without-content",
        ),
        pytest.param(
            {"authCode": LX_AUTH},
            [LX_AGREE_OK, (200, {"Content-Type": "text/event-stream"}, 'data: {"error":"会话已过期","delta":"x"}\n\n')],
            2,
            "Fail assert",
            id="sse-error-frame-rejected",
        ),
    ],
)
async def test_cmcc_lingxi_rejects_expired_auth_and_invalid_sse(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await make_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("cmcc-lingxi-chat.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls

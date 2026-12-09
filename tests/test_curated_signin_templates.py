"""Offline transport contract tests for the 15 upgraded & curated pure-protocol check-in templates."""

import hashlib
import json
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest

import config
from tests.signin_fixtures import TEMPLATES, offline_fetcher

LOG_OK = {"状态": "200", "转换后": "离线脱敏日志已生成"}
REVOKED = {"message": "账号已在其他设备登录", "data": {"msg": "今日已签到"}}


def load_tpl(filename: str):
    return json.loads((TEMPLATES / filename).read_text(encoding="utf-8"))


def unicode_content(req) -> str:
    assert req.method == "POST"
    assert urlsplit(req.url).path == "/util/unicode"
    return parse_qs(req.body.decode("utf-8"), strict_parsing=True)["content"][0]


# ---------------------------------------------------------------------------
# 1. iqiyi-signin.json (upgraded with MD5 primary check-in)
# ---------------------------------------------------------------------------

IQY_COOKIE = "P00001=synth_iqy_p1_tok; P00003=99887766; QC005=synth_iqy_qyid; __dfp=dfp_curated_01@1765286400000@1765286400000"
IQY_GROWTH_0 = {"code": "A00000", "data": {"level": 5, "growthvalue": 12000, "todayGrowthValue": 0, "deadline": "2027-06-01"}}
IQY_GROWTH_15 = {"code": "A00000", "data": {"level": 5, "growthvalue": 12015, "todayGrowthValue": 15, "deadline": "2027-06-01"}}
IQY_SIGN_OK = {"code": "A00000", "data": {"code": "A0000", "data": {"signDays": 6}}}
IQY_GIVE_OK = {"code": "A00000", "msg": "ok"}
IQY_LOTTO_OK = {"code": "A00000", "data": {"giftName": "VIP体验天卡"}, "msg": "ok"}
IQY_SHAKE_OK = {"code": "A00000", "data": {"title": "成长值+5"}, "msg": "ok"}


async def test_iqiyi_curated_pending_verifies_md5_and_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    monkeypatch.setattr("time.time", lambda: 1765286400.0)
    seen = []
    env = {"variables": {"cookie": IQY_COOKIE}, "session": []}
    replies = [IQY_GROWTH_0, IQY_SIGN_OK, IQY_GIVE_OK, IQY_GIVE_OK, IQY_LOTTO_OK, IQY_SHAKE_OK, IQY_GROWTH_15, LOG_OK]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(load_tpl("iqiyi-signin.json"), env, proxies=[])
    assert len(seen) == 8
    qs = parse_qs(urlsplit(seen[1].url).query, strict_parsing=True)
    assert qs["timestamp"] == ["1765286400000"]
    assert qs["appKey"] == ["lequ_rn"]
    assert qs["sign"] == ["f644b193e094fe1a661079aacab7a92d"]
    assert json.loads(seen[1].body.decode("utf-8"))["natural_month_sign"]["dfp"] == "dfp_curated_01"
    assert str(uuid.UUID(parse_qs(urlsplit(seen[5].url).query)["deviceID"][0]))
    summary = unicode_content(seen[7])
    assert "今日 +15" in summary and "VIP体验天卡" in summary
    assert "synth_iqy_p1_tok" not in summary and "99887766" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


async def test_iqiyi_curated_already_signed_skips_writes(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": IQY_COOKIE, "init_today_growth": "0", "iqy_sign_days": "99"}, "session": []}
    await offline_fetcher(monkeypatch, [IQY_GROWTH_15, LOG_OK], seen).do_fetch(load_tpl("iqiyi-signin.json"), env, proxies=[])
    assert len(seen) == 2
    assert "今日 +15" in unicode_content(seen[1])


@pytest.mark.parametrize(
    "cookie,replies,expected_calls,err",
    [
        pytest.param(IQY_COOKIE, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("P00001=only_p1", [IQY_GROWTH_0], 1, "Fail assert", id="missing-p3"),
        pytest.param(
            IQY_COOKIE,
            [IQY_GROWTH_0, IQY_SIGN_OK, IQY_GIVE_OK, IQY_GIVE_OK, IQY_LOTTO_OK, IQY_SHAKE_OK, IQY_GROWTH_0],
            7,
            "Fail assert",
            id="readback-still-zero",
        ),
    ],
)
async def test_iqiyi_curated_rejects_invalid_and_fake_success(monkeypatch, cookie, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("iqiyi-signin.json"), {"variables": {"cookie": cookie}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 2. aliyundrive-signin.json
# ---------------------------------------------------------------------------

ALI_REFRESH_OLD = "synth_ali_refresh_old_001"
ALI_REFRESH_NEW = "synth_ali_refresh_new_002"
ALI_ACCESS = "synth_ali_access_jwt_003"
ALI_TOKEN_OK = {"access_token": ALI_ACCESS, "refresh_token": ALI_REFRESH_NEW, "nick_name": "测试云盘"}
ALI_LIST_UNCLAIMED = {
    "success": True,
    "result": {
        "signInCount": 5,
        "signInLogs": [{"day": 5, "status": "normal", "isReward": False}],
    },
}
ALI_LIST_CLAIMED = {
    "success": True,
    "result": {
        "signInCount": 5,
        "signInLogs": [{"day": 5, "status": "normal", "isReward": True}],
    },
}
ALI_REWARD_OK = {"success": True, "result": {"name": "延期卡", "description": " 3天"}}


async def test_aliyundrive_pending_rotates_token_claims_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"refresh_token": ALI_REFRESH_OLD}, "session": []}
    replies = [ALI_TOKEN_OK, ALI_LIST_UNCLAIMED, ALI_REWARD_OK, ALI_LIST_CLAIMED, LOG_OK]
    out, _ = await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("aliyundrive-signin.json"), env, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:4]] == [
        ("POST", "/v2/account/token"),
        ("POST", "/v1/activity/sign_in_list"),
        ("POST", "/v1/activity/sign_in_reward"),
        ("POST", "/v1/activity/sign_in_list"),
    ]
    assert json.loads(seen[2].body.decode("utf-8")) == {"signInDay": 5}
    assert out["variables"]["refresh_token"] == ALI_REFRESH_NEW
    summary = unicode_content(seen[4])
    assert "测试云盘" in summary and "累计 5 天" in summary and "延期卡" in summary
    assert ALI_REFRESH_OLD not in summary and ALI_REFRESH_NEW not in summary and ALI_ACCESS not in summary


async def test_aliyundrive_already_claimed_skips_reward_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"refresh_token": ALI_REFRESH_OLD, "ali_unclaimed": "false"}, "session": []}
    await offline_fetcher(monkeypatch, [ALI_TOKEN_OK, ALI_LIST_CLAIMED, LOG_OK], seen).do_fetch(
        load_tpl("aliyundrive-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all("/sign_in_reward" not in r.url for r in seen)


@pytest.mark.parametrize(
    "refresh_tok,replies,expected_calls,err",
    [
        pytest.param(ALI_REFRESH_OLD, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("", [ALI_TOKEN_OK], 1, "Fail assert", id="empty-refresh-token"),
        pytest.param(
            ALI_REFRESH_OLD,
            [ALI_TOKEN_OK, ALI_LIST_UNCLAIMED, ALI_REWARD_OK, ALI_LIST_UNCLAIMED],
            4,
            "Fail assert",
            id="readback-still-unclaimed",
        ),
    ],
)
async def test_aliyundrive_rejects_invalid_and_fake_success(monkeypatch, refresh_tok, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("aliyundrive-signin.json"), {"variables": {"refresh_token": refresh_tok}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 3. quark-pan-signin.json
# ---------------------------------------------------------------------------

QK_COOKIE = "__pus=synth_quark_cookie_val"
QK_PENDING = {
    "status": 200,
    "code": 0,
    "data": {"cap_sign": {"sign_daily": False, "sign_daily_reward": 0, "sign_progress": 6, "sign_target": 30}},
}
QK_SIGNED = {
    "status": 200,
    "code": 0,
    "data": {"cap_sign": {"sign_daily": True, "sign_daily_reward": 10485760, "sign_progress": 7, "sign_target": 30}},
}
QK_SIGN_OK = {"status": 200, "code": 0, "data": {"sign_daily_reward": 10485760}}


async def test_quark_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    out, _ = await offline_fetcher(monkeypatch, [QK_PENDING, QK_SIGN_OK, QK_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("quark-pan-signin.json"), {"variables": {"cookie": QK_COOKIE}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:3]] == [
        ("GET", "/1/clouddrive/capacity/growth/info"),
        ("POST", "/1/clouddrive/capacity/growth/sign"),
        ("GET", "/1/clouddrive/capacity/growth/info"),
    ]
    assert json.loads(seen[1].body.decode("utf-8")) == {"sign_cyclic": True}
    summary = unicode_content(seen[3])
    assert "+10MB" in summary and "7/30" in summary and "synth_quark_cookie_val" not in summary
    assert out["variables"]["__log__"] == LOG_OK["转换后"]


async def test_quark_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": QK_COOKIE, "qk_signed": "false"}, "session": []}
    await offline_fetcher(monkeypatch, [QK_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("quark-pan-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all("/growth/sign" not in r.url for r in seen)


@pytest.mark.parametrize(
    "replies,expected_calls,err",
    [
        pytest.param([REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param([QK_PENDING, QK_SIGN_OK, QK_PENDING], 3, "Fail assert", id="readback-still-false"),
    ],
)
async def test_quark_rejects_invalid_and_fake_success(monkeypatch, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("quark-pan-signin.json"), {"variables": {"cookie": QK_COOKIE}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 4. wps-signin.json
# ---------------------------------------------------------------------------

WPS_COOKIE = "wps_sid=synth_wps_sid_val"
WPS_PENDING = {"result": "ok", "data": {"is_sign": False, "integral": 120, "total_add_day": 14}}
WPS_SIGNED = {"result": "ok", "data": {"is_sign": True, "integral": 125, "total_add_day": 15}}
WPS_SIGN_OK = {"result": "ok", "data": {"gift_type": "会员积分"}}


async def test_wps_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await offline_fetcher(monkeypatch, [WPS_PENDING, WPS_SIGN_OK, WPS_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("wps-signin.json"), {"variables": {"cookie": WPS_COOKIE}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:3]] == [
        ("GET", "/sign/mobile/v3/get_data"),
        ("POST", "/sign/v2"),
        ("GET", "/sign/mobile/v3/get_data"),
    ]
    assert seen[1].body.decode("utf-8") == "platform=8"
    summary = unicode_content(seen[3])
    assert "15 天" in summary and "125" in summary and "会员积分" in summary
    assert "synth_wps_sid_val" not in summary


async def test_wps_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": WPS_COOKIE, "wps_signed": "false"}, "session": []}
    await offline_fetcher(monkeypatch, [WPS_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("wps-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2


@pytest.mark.parametrize(
    "replies,expected_calls,err",
    [
        pytest.param([REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param([WPS_PENDING, {"result": "ok", "msg": "need_captcha"}], 2, "CHALLENGE_BLOCKED", id="captcha-block"),
        pytest.param([WPS_PENDING, WPS_SIGN_OK, WPS_PENDING], 3, "Fail assert", id="readback-still-false"),
    ],
)
async def test_wps_rejects_invalid_and_fake_success(monkeypatch, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("wps-signin.json"), {"variables": {"cookie": WPS_COOKIE}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 5. juejin-signin.json
# ---------------------------------------------------------------------------

JJ_COOKIE = "sessionid=synth_juejin_sess"
JJ_NOT_SIGNED = {"err_no": 0, "data": False}
JJ_SIGNED = {"err_no": 0, "data": True}
JJ_CHECKIN_OK = {"err_no": 0, "data": {"incr_point": 200}}
JJ_FREE_1 = {"err_no": 0, "data": {"free_count": 1}}
JJ_FREE_0 = {"err_no": 0, "data": {"free_count": 0}}
JJ_DRAW_OK = {"err_no": 0, "data": {"lottery_name": "66矿石"}}
JJ_ORE = {"err_no": 0, "data": 8866}


async def test_juejin_pending_signs_and_uses_free_draw_with_readbacks(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [JJ_NOT_SIGNED, JJ_CHECKIN_OK, JJ_SIGNED, JJ_FREE_1, JJ_DRAW_OK, JJ_FREE_0, JJ_ORE, LOG_OK]
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("juejin-signin.json"), {"variables": {"cookie": JJ_COOKIE}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:7]] == [
        ("GET", "/growth_api/v1/get_today_status"),
        ("POST", "/growth_api/v1/check_in"),
        ("GET", "/growth_api/v1/get_today_status"),
        ("GET", "/growth_api/v1/lottery_config/get"),
        ("POST", "/growth_api/v1/lottery/draw"),
        ("GET", "/growth_api/v1/lottery_config/get"),
        ("GET", "/growth_api/v1/get_cur_point"),
    ]
    summary = unicode_content(seen[7])
    assert "+200 矿石" in summary and "66矿石" in summary and "8866" in summary
    assert "synth_juejin_sess" not in summary


async def test_juejin_already_signed_and_no_free_draw_makes_zero_writes(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": JJ_COOKIE, "jj_signed": "false", "jj_free": "1"}, "session": []}
    await offline_fetcher(monkeypatch, [JJ_SIGNED, JJ_FREE_0, JJ_ORE, LOG_OK], seen).do_fetch(
        load_tpl("juejin-signin.json"), env, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:3]] == [
        ("GET", "/growth_api/v1/get_today_status"),
        ("GET", "/growth_api/v1/lottery_config/get"),
        ("GET", "/growth_api/v1/get_cur_point"),
    ]
    assert len(seen) == 4


@pytest.mark.parametrize(
    "replies,expected_calls,err",
    [
        pytest.param([REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param([JJ_NOT_SIGNED, JJ_CHECKIN_OK, JJ_NOT_SIGNED], 3, "Fail assert", id="checkin-readback-false"),
        pytest.param(
            [JJ_SIGNED, JJ_FREE_1, JJ_DRAW_OK, JJ_FREE_1],
            4,
            "Fail assert",
            id="draw-readback-not-consumed",
        ),
    ],
)
async def test_juejin_rejects_invalid_and_fake_success(monkeypatch, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("juejin-signin.json"), {"variables": {"cookie": JJ_COOKIE}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 6. bilibili-live-manga-signin.json
# ---------------------------------------------------------------------------

BILI_COOKIE = "SESSDATA=synth_bili_sess; bili_jct=synth_bili_jct"
BILI_NAV_OK = {"code": 0, "data": {"isLogin": True, "uname": "测试UP主"}}
BILI_LIVE_0 = {"code": 0, "data": {"status": 0, "hadSignDays": 3, "text": ""}}
BILI_LIVE_1 = {"code": 0, "data": {"status": 1, "hadSignDays": 4, "text": "辣条x2"}}
BILI_DOSIGN_OK = {"code": 0, "data": {"text": "辣条x2", "hadSignDays": 4}}
BILI_MANGA_0 = {"code": 0, "data": {"status": 0, "day_count": 10}}
BILI_MANGA_1 = {"code": 0, "data": {"status": 1, "day_count": 11}}
BILI_CLOCKIN_OK = {"code": 0, "msg": ""}


async def test_bilibili_pending_signs_both_live_and_manga_with_readbacks(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [BILI_NAV_OK, BILI_LIVE_0, BILI_DOSIGN_OK, BILI_LIVE_1, BILI_MANGA_0, BILI_CLOCKIN_OK, BILI_MANGA_1, LOG_OK]
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("bilibili-live-manga-signin.json"), {"variables": {"cookie": BILI_COOKIE}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:7]] == [
        ("GET", "/x/web-interface/nav"),
        ("GET", "/xlive/web-ucenter/v1/sign/WebGetSignInfo"),
        ("GET", "/xlive/web-ucenter/v1/sign/DoSign"),
        ("GET", "/xlive/web-ucenter/v1/sign/WebGetSignInfo"),
        ("POST", "/twirp/activity.v1.Activity/GetClockInInfo"),
        ("POST", "/twirp/activity.v1.Activity/ClockIn"),
        ("POST", "/twirp/activity.v1.Activity/GetClockInInfo"),
    ]
    summary = unicode_content(seen[7])
    assert "测试UP主" in summary and "4 天" in summary and "11 天" in summary and "辣条x2" in summary
    assert "synth_bili_sess" not in summary


async def test_bilibili_already_signed_skips_both_writes(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": BILI_COOKIE, "bili_live_st": "0", "bili_manga_st": "0"}, "session": []}
    await offline_fetcher(monkeypatch, [BILI_NAV_OK, BILI_LIVE_1, BILI_MANGA_1, LOG_OK], seen).do_fetch(
        load_tpl("bilibili-live-manga-signin.json"), env, proxies=[]
    )
    assert len(seen) == 4
    assert all("DoSign" not in r.url and "/ClockIn" not in r.url for r in seen)


@pytest.mark.parametrize(
    "replies,expected_calls,err",
    [
        pytest.param([REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param([{"code": -101, "data": {"isLogin": False}}], 1, "Fail assert", id="not-logged-in"),
        pytest.param([BILI_NAV_OK, BILI_LIVE_0, BILI_DOSIGN_OK, BILI_LIVE_0], 4, "Fail assert", id="live-readback-zero"),
        pytest.param(
            [BILI_NAV_OK, BILI_LIVE_1, BILI_MANGA_0, BILI_CLOCKIN_OK, BILI_MANGA_0],
            5,
            "Fail assert",
            id="manga-readback-zero",
        ),
    ],
)
async def test_bilibili_rejects_invalid_and_fake_success(monkeypatch, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("bilibili-live-manga-signin.json"), {"variables": {"cookie": BILI_COOKIE}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 7. smzdm-signin.json
# ---------------------------------------------------------------------------

SMZDM_COOKIE = "sess=synth_smzdm_sess_tok; device_id=synth_dev"
SMZDM_SALT = "apr1$AwP!wRRT$gJ/q.X24poeBInlUJC"
SMZDM_PENDING = {"error_code": "0", "data": {"has_checkin": False, "daily_checkin_num": "12"}}
SMZDM_SIGNED = {"error_code": "0", "data": {"has_checkin": True, "daily_checkin_num": "13"}}
SMZDM_CHECKIN_OK = {"error_code": "0", "data": {"daily_num": "13", "cgold": "45", "pre_re_silver": "280"}}


async def test_smzdm_pending_verifies_md5_sign_and_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": SMZDM_COOKIE, "sk": "synth_sk_1"}, "session": []}
    await offline_fetcher(monkeypatch, [SMZDM_PENDING, SMZDM_CHECKIN_OK, SMZDM_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("smzdm-signin.json"), env, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:3]] == [
        ("POST", "/checkin/show_view_v2"),
        ("POST", "/checkin"),
        ("POST", "/checkin/show_view_v2"),
    ]
    p0 = parse_qs(seen[0].body.decode("utf-8"), keep_blank_values=True)
    raw0 = f"basic_v=0&f=android&time={p0['time'][0]}&v=11.1.98&weixin=1&key={SMZDM_SALT}"
    assert p0["sign"][0] == hashlib.md5(raw0.encode("utf-8")).hexdigest().upper()

    p1 = parse_qs(seen[1].body.decode("utf-8"), keep_blank_values=True)
    raw1 = (
        f"basic_v=0&f=android&sk=synth_sk_1&time={p1['time'][0]}"
        f"&token=synth_smzdm_sess_tok&v=11.1.98&weixin=1&key={SMZDM_SALT}"
    )
    assert p1["sign"][0] == hashlib.md5(raw1.encode("utf-8")).hexdigest().upper()

    summary = unicode_content(seen[3])
    assert "连签 13 天" in summary and "金币 45" in summary and "碎银 280" in summary
    assert "synth_smzdm_sess_tok" not in summary and "synth_sk_1" not in summary


async def test_smzdm_already_signed_skips_checkin(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": SMZDM_COOKIE, "smzdm_signed": "false"}, "session": []}
    await offline_fetcher(monkeypatch, [SMZDM_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("smzdm-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all(urlsplit(r.url).path != "/checkin" for r in seen)


@pytest.mark.parametrize(
    "cookie,replies,expected_calls,err",
    [
        pytest.param(SMZDM_COOKIE, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("other=1", [SMZDM_PENDING], 1, "Fail assert", id="missing-sess"),
        pytest.param(SMZDM_COOKIE, [SMZDM_PENDING, SMZDM_CHECKIN_OK, SMZDM_PENDING], 3, "Fail assert", id="readback-false"),
    ],
)
async def test_smzdm_rejects_invalid_and_fake_success(monkeypatch, cookie, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("smzdm-signin.json"), {"variables": {"cookie": cookie}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 8. tieba-client-signin.json
# ---------------------------------------------------------------------------

TB_COOKIE = "BDUSS=synth_tb_bduss_val; STOKEN=synth_stoken"
TB_TBS_OK = {"is_login": 1, "tbs": "a1b2c3d4e5f6a7b8c9d0"}
TB_LIST_PENDING = {
    "no": 0,
    "data": {
        "like_forum": [
            {"forum_name": "Python", "is_sign": 0},
            {"forum_name": "Vim", "is_sign": 1},
            {"is_sign": 0, "forum_name": "Linux"},
        ]
    },
}
TB_LIST_ALL_SIGNED = {
    "no": 0,
    "data": {
        "like_forum": [
            {"forum_name": "Python", "is_sign": 1},
            {"forum_name": "Vim", "is_sign": 1},
            {"forum_name": "Linux", "is_sign": 1},
        ]
    },
}
TB_SIGN_OK = {"error_code": "0"}


async def test_tieba_pending_signs_only_unsigned_forums_with_md5_and_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [TB_TBS_OK, TB_LIST_PENDING, TB_SIGN_OK, TB_SIGN_OK, TB_LIST_ALL_SIGNED, LOG_OK]
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("tieba-client-signin.json"), {"variables": {"cookie": TB_COOKIE}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:5]] == [
        ("GET", "/dc/common/tbs"),
        ("GET", "/mo/q/newmoindex"),
        ("POST", "/c/c/forum/sign"),
        ("POST", "/c/c/forum/sign"),
        ("GET", "/mo/q/newmoindex"),
    ]
    for req, expected_kw in ((seen[2], "Python"), (seen[3], "Linux")):
        form = parse_qs(req.body.decode("utf-8"), strict_parsing=True)
        assert form["kw"][0] == expected_kw
        raw = f"BDUSS=synth_tb_bduss_valkw={expected_kw}tbs=a1b2c3d4e5f6a7b8c9d0tiebaclient!!!"
        assert form["sign"][0] == hashlib.md5(raw.encode("utf-8")).hexdigest().upper()
    summary = unicode_content(seen[5])
    assert "共 3 个吧" in summary and "本次新签 2 个吧" in summary
    assert "synth_tb_bduss_val" not in summary and "a1b2c3d4e5f6a7b8c9d0" not in summary


async def test_tieba_all_signed_skips_loop_and_readback(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"cookie": TB_COOKIE, "tb_pending_kws": ["stale_bar"]}, "session": []}
    await offline_fetcher(monkeypatch, [TB_TBS_OK, TB_LIST_ALL_SIGNED, LOG_OK], seen).do_fetch(
        load_tpl("tieba-client-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all("/c/c/forum/sign" not in r.url for r in seen)
    assert "本次新签 0 个吧" in unicode_content(seen[2])


@pytest.mark.parametrize(
    "cookie,replies,expected_calls,err",
    [
        pytest.param(TB_COOKIE, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("STOKEN=only", [TB_TBS_OK], 1, "Fail assert", id="missing-bduss"),
        pytest.param(TB_COOKIE, [{"is_login": 0, "tbs": ""}], 1, "Fail assert", id="is-login-zero"),
        pytest.param(
            TB_COOKIE,
            [TB_TBS_OK, TB_LIST_PENDING, TB_SIGN_OK, TB_SIGN_OK, TB_LIST_PENDING],
            5,
            "Fail assert",
            id="readback-still-has-unsigned",
        ),
    ],
)
async def test_tieba_rejects_invalid_and_fake_success(monkeypatch, cookie, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("tieba-client-signin.json"), {"variables": {"cookie": cookie}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 9. kurobbs-signin.json
# ---------------------------------------------------------------------------

KURO_TOKEN = "synth_kuro_auth_token_val"
KURO_GOLD_BEFORE = {"code": 200, "data": {"goldNum": 520}}
KURO_GOLD_AFTER = {"code": 200, "data": {"goldNum": 550}}
KURO_TASK_0 = {"code": 200, "data": {"dailyTask": [{"remark": "用户签到", "completeTimes": 0}]}}
KURO_TASK_1 = {"code": 200, "data": {"dailyTask": [{"completeTimes": 1, "remark": "用户签到"}]}}
KURO_SIGN_OK = {"code": 200, "data": {"continueDays": 8}}


async def test_kurobbs_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [KURO_GOLD_BEFORE, KURO_TASK_0, KURO_SIGN_OK, KURO_TASK_1, KURO_GOLD_AFTER, LOG_OK]
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("kurobbs-signin.json"), {"variables": {"token": KURO_TOKEN}, "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:5]] == [
        ("POST", "/encourage/gold/getTotalGold"),
        ("POST", "/encourage/level/getTaskProcess"),
        ("POST", "/user/signIn"),
        ("POST", "/encourage/level/getTaskProcess"),
        ("POST", "/encourage/gold/getTotalGold"),
    ]
    assert seen[0].headers["devcode"] == hashlib.md5(KURO_TOKEN.encode("utf-8")).hexdigest()
    assert seen[2].body.decode("utf-8") == "gameId=3"
    summary = unicode_content(seen[5])
    assert "连签 8 天" in summary and "550" in summary and KURO_TOKEN not in summary


async def test_kurobbs_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {"token": KURO_TOKEN, "kuro_signed": "0"}, "session": []}
    await offline_fetcher(monkeypatch, [KURO_GOLD_AFTER, KURO_TASK_1, LOG_OK], seen).do_fetch(
        load_tpl("kurobbs-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all("/user/signIn" not in r.url for r in seen)


@pytest.mark.parametrize(
    "token,replies,expected_calls,err",
    [
        pytest.param(KURO_TOKEN, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param("", [KURO_GOLD_BEFORE], 1, "Fail assert", id="empty-token"),
        pytest.param(
            KURO_TOKEN,
            [KURO_GOLD_BEFORE, KURO_TASK_0, KURO_SIGN_OK, KURO_TASK_0],
            4,
            "Fail assert",
            id="readback-complete-still-zero",
        ),
    ],
)
async def test_kurobbs_rejects_invalid_and_fake_success(monkeypatch, token, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("kurobbs-signin.json"), {"variables": {"token": token}, "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 10. jlc-signin.json
# ---------------------------------------------------------------------------

JLC_VARS = {"access_token": "synth_jlc_acc", "secret_key": "synth_jlc_sec"}
JLC_PENDING = {"success": True, "data": {"haveSignIn": False}}
JLC_SIGNED = {"success": True, "data": {"haveSignIn": True}}
JLC_SIGN_OK = {"success": True, "data": {"gainNum": 16}}
JLC_INTEGRAL = {"success": True, "data": {"integralVoucher": 420}}


async def test_jlc_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [JLC_PENDING, JLC_SIGN_OK, JLC_SIGNED, JLC_INTEGRAL, LOG_OK]
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("jlc-signin.json"), {"variables": dict(JLC_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, urlsplit(r.url).path) for r in seen[:4]] == [
        ("GET", "/api/activity/sign/getCurrentUserSignInConfig"),
        ("GET", "/api/activity/sign/signIn"),
        ("GET", "/api/activity/sign/getCurrentUserSignInConfig"),
        ("GET", "/api/activity/front/getCustomerIntegral"),
    ]
    summary = unicode_content(seen[4])
    assert "+16 金豆" in summary and "420" in summary
    assert "synth_jlc_acc" not in summary and "synth_jlc_sec" not in summary


async def test_jlc_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**JLC_VARS, "jlc_signed": "false"}, "session": []}
    await offline_fetcher(monkeypatch, [JLC_SIGNED, JLC_INTEGRAL, LOG_OK], seen).do_fetch(
        load_tpl("jlc-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all("/signIn" not in r.url for r in seen)


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(JLC_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({"access_token": "synth_jlc_acc", "secret_key": ""}, [JLC_PENDING], 1, "Fail assert", id="missing-secret"),
        pytest.param(JLC_VARS, [JLC_PENDING, JLC_SIGN_OK, JLC_PENDING], 3, "Fail assert", id="readback-still-false"),
    ],
)
async def test_jlc_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("jlc-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 11. newapi-token-signin.json
# ---------------------------------------------------------------------------

NA_VARS = {"base_url": "https://api.relay.example/", "access_token": "synth_na_tok", "user_id": "42"}
NA_PENDING = {"success": True, "data": {"stats": {"checked_in_today": False, "checkin_count": 4}}}
NA_SIGNED = {"success": True, "data": {"stats": {"checked_in_today": True, "checkin_count": 5}}}
NA_SIGN_OK = {"success": True, "data": {"quota_awarded": 500000}}
NA_SELF = {"success": True, "data": {"quota": 2500000, "username": "relay_user"}}


async def test_newapi_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    replies = [NA_PENDING, NA_SIGN_OK, NA_SIGNED, NA_SELF, LOG_OK]
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(
        load_tpl("newapi-token-signin.json"), {"variables": dict(NA_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:4]] == [
        ("GET", "https://api.relay.example/api/user/checkin"),
        ("POST", "https://api.relay.example/api/user/checkin"),
        ("GET", "https://api.relay.example/api/user/checkin"),
        ("GET", "https://api.relay.example/api/user/self"),
    ]
    assert seen[0].headers["Authorization"] == "Bearer synth_na_tok"
    assert seen[0].headers["New-API-User"] == "42"
    summary = unicode_content(seen[4])
    assert "relay_user" in summary and "+500000" in summary and "2500000" in summary
    assert "synth_na_tok" not in summary


async def test_newapi_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**NA_VARS, "na_signed": "false"}, "session": []}
    await offline_fetcher(monkeypatch, [NA_SIGNED, NA_SELF, LOG_OK], seen).do_fetch(
        load_tpl("newapi-token-signin.json"), env, proxies=[]
    )
    assert len(seen) == 3
    assert all(r.method == "GET" for r in seen[:2])


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(NA_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**NA_VARS, "base_url": "http://api.relay.example"}, [NA_PENDING], 1, "Fail assert", id="non-https"),
        pytest.param(NA_VARS, [NA_PENDING, NA_SIGN_OK, NA_PENDING], 3, "Fail assert", id="readback-still-false"),
    ],
)
async def test_newapi_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("newapi-token-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 12. sspanel-uim-signin.json
# ---------------------------------------------------------------------------

SSP_VARS = {"base_url": "https://panel.example.test", "cookie": "uid=7; email=synth_ssp_ck"}
SSP_PENDING_HTML = (
    '<html><head><title>用户中心</title></head><body>'
    '<button id="checkin" class="btn">点我签到</button><p>剩余流量：12.5 GB</p>'
    '<script>$.ajax({url:"/user/checkin"});</script></body></html>'
)
SSP_SIGNED_HTML = (
    '<html><head><title>用户中心</title></head><body>'
    '<a class="btn disabled">今日已签到</a><p>剩余流量：12.75 GB</p>'
    '<script>$.ajax({url:"/user/checkin"});</script></body></html>'
)
SSP_CHECKIN_OK = {"ret": 1, "msg": "获得了 256MB 流量", "trafficInfo": {"unUsedTraffic": "12.75GB"}}


async def test_sspanel_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await offline_fetcher(monkeypatch, [SSP_PENDING_HTML, SSP_CHECKIN_OK, SSP_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("sspanel-uim-signin.json"), {"variables": dict(SSP_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:3]] == [
        ("GET", "https://panel.example.test/user"),
        ("POST", "https://panel.example.test/user/checkin"),
        ("GET", "https://panel.example.test/user"),
    ]
    summary = unicode_content(seen[3])
    assert "256MB" in summary and "12.75" in summary and "synth_ssp_ck" not in summary


async def test_sspanel_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**SSP_VARS, "ssp_pending": 'id="checkin"'}, "session": []}
    await offline_fetcher(monkeypatch, [SSP_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("sspanel-uim-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all("/user/checkin" not in r.url for r in seen)


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(SSP_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**SSP_VARS, "base_url": "http://panel.example.test"}, [SSP_PENDING_HTML], 1, "Fail assert", id="non-https"),
        pytest.param(
            SSP_VARS,
            ['<html><head><title>登录</title></head><body><form action="/auth/login"><input name="passwd"></form></body></html>'],
            1,
            "AUTH_EXPIRED",
            id="login-form",
        ),
        pytest.param(SSP_VARS, [SSP_PENDING_HTML, SSP_CHECKIN_OK, SSP_PENDING_HTML], 3, "Fail assert", id="readback-still-pending"),
    ],
)
async def test_sspanel_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("sspanel-uim-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 13. discuz-paulsign-signin.json
# ---------------------------------------------------------------------------

PAUL_VARS = {"base_url": "https://bbs.paul.example", "cookie": "dz_auth=synth_paul_ck", "qdxq": "ym", "todaysay": "打卡测试"}
PAUL_PENDING_HTML = (
    '<html><body><script>var discuz_uid = "99";</script><a href="member.php?action=logout">退出</a>'
    '<form action="plugin.php?id=dsu_paulsign:sign&amp;operation=qiandao">'
    '<input type="hidden" name="formhash" value="aB12cD34" /></form><p>累计签到 6 天</p></body></html>'
)
PAUL_SIGNED_HTML = (
    '<html><body><script>var discuz_uid = "99";</script><a href="member.php?action=logout">退出</a>'
    '<div>您今天已经签到过了</div><p>累计签到 7 天</p></body></html>'
)
PAUL_SIGN_OK = "<root><![CDATA[恭喜你签到成功!获得随机奖励 金币 5]]></root>"


async def test_discuz_paulsign_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await offline_fetcher(monkeypatch, [PAUL_PENDING_HTML, PAUL_SIGN_OK, PAUL_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("discuz-paulsign-signin.json"), {"variables": dict(PAUL_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:3]] == [
        ("GET", "https://bbs.paul.example/plugin.php?id=dsu_paulsign:sign"),
        ("POST", "https://bbs.paul.example/plugin.php?id=dsu_paulsign:sign&operation=qiandao&infloat=1&inajax=1"),
        ("GET", "https://bbs.paul.example/plugin.php?id=dsu_paulsign:sign"),
    ]
    form = parse_qs(seen[1].body.decode("utf-8"), strict_parsing=True)
    assert form["formhash"][0] == "aB12cD34"
    assert form["qdxq"][0] == "ym"
    assert form["todaysay"][0] == "打卡测试"
    summary = unicode_content(seen[3])
    assert "恭喜你签到成功" in summary and "累计 7 天" in summary
    assert "synth_paul_ck" not in summary and "aB12cD34" not in summary


async def test_discuz_paulsign_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**PAUL_VARS, "paul_formhash": "stale123"}, "session": []}
    await offline_fetcher(monkeypatch, [PAUL_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("discuz-paulsign-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all("operation=qiandao" not in r.url for r in seen)


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(PAUL_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**PAUL_VARS, "base_url": "http://bbs.paul.example"}, [PAUL_PENDING_HTML], 1, "Fail assert", id="non-https"),
        pytest.param(
            PAUL_VARS,
            ['<html><body><script>var discuz_uid = "0";</script><a href="member.php?action=logout">退出</a><div>您今天已经签到过了</div></body></html>'],
            1,
            "Fail assert",
            id="uid-zero",
        ),
        pytest.param(PAUL_VARS, [PAUL_PENDING_HTML, PAUL_SIGN_OK, PAUL_PENDING_HTML], 3, "Fail assert", id="readback-still-pending"),
    ],
)
async def test_discuz_paulsign_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("discuz-paulsign-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 14. discuz-zqlj-signin.json
# ---------------------------------------------------------------------------

ZQLJ_VARS = {"base_url": "https://club.zqlj.example", "cookie": "fn_auth=synth_zqlj_ck"}
ZQLJ_PENDING_HTML = (
    '<html><body><script>var discuz_uid = "88";</script><a href="member.php?action=logout">退出</a>'
    '<a class="btna" href="plugin.php?id=zqlj_sign&amp;sign=9f8e7d6c5b">点击打卡</a>'
    '<p>连续打卡：3天</p><p>累计打卡：12天</p></body></html>'
)
ZQLJ_SIGNED_HTML = (
    '<html><body><script>var discuz_uid = "88";</script><a href="member.php?action=logout">退出</a>'
    '<span class="btna">今日已打卡</span><p>连续打卡：4天</p><p>累计打卡：13天</p></body></html>'
)
ZQLJ_SIGN_OK = "<html><body><div>恭喜您，打卡成功！获得 2 积分</div></body></html>"


async def test_discuz_zqlj_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await offline_fetcher(monkeypatch, [ZQLJ_PENDING_HTML, ZQLJ_SIGN_OK, ZQLJ_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("discuz-zqlj-signin.json"), {"variables": dict(ZQLJ_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:3]] == [
        ("GET", "https://club.zqlj.example/plugin.php?id=zqlj_sign"),
        ("GET", "https://club.zqlj.example/plugin.php?id=zqlj_sign&sign=9f8e7d6c5b"),
        ("GET", "https://club.zqlj.example/plugin.php?id=zqlj_sign"),
    ]
    summary = unicode_content(seen[3])
    assert "打卡成功" in summary and "连续 4 天" in summary and "累计 13 天" in summary
    assert "synth_zqlj_ck" not in summary and "9f8e7d6c5b" not in summary


async def test_discuz_zqlj_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**ZQLJ_VARS, "zqlj_sign": "deadbeef"}, "session": []}
    await offline_fetcher(monkeypatch, [ZQLJ_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("discuz-zqlj-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all("&sign=" not in r.url for r in seen)


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(ZQLJ_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**ZQLJ_VARS, "base_url": "http://club.zqlj.example"}, [ZQLJ_PENDING_HTML], 1, "Fail assert", id="non-https"),
        pytest.param(ZQLJ_VARS, ['<html><body><span>今日已打卡</span></body></html>'], 1, "Fail assert", id="guest-no-logout"),
        pytest.param(ZQLJ_VARS, [ZQLJ_PENDING_HTML, ZQLJ_SIGN_OK, ZQLJ_PENDING_HTML], 3, "Fail assert", id="readback-still-pending"),
    ],
)
async def test_discuz_zqlj_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("discuz-zqlj-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls


# ---------------------------------------------------------------------------
# 15. xiuno-sgsign-signin.json
# ---------------------------------------------------------------------------

XIUNO_VARS = {"base_url": "https://bbs.xiuno.example", "cookie": "bbs_token=synth_xiuno_ck"}
XIUNO_PENDING_HTML = (
    '<html><body><a href="my.htm">个人中心</a><span id="sign">签到</span>'
    '<p>连续签到：4天</p></body></html>'
)
XIUNO_SIGNED_HTML = (
    '<html><body><a href="my.htm">个人中心</a><span id="sign">已签</span>'
    '<p>连续签到：5天</p></body></html>'
)
XIUNO_SIGN_OK = {"code": "0", "message": "成功签到！今日排名第12名"}


async def test_xiuno_sgsign_pending_submits_and_reads_back(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    await offline_fetcher(monkeypatch, [XIUNO_PENDING_HTML, XIUNO_SIGN_OK, XIUNO_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("xiuno-sgsign-signin.json"), {"variables": dict(XIUNO_VARS), "session": []}, proxies=[]
    )
    assert [(r.method, r.url) for r in seen[:3]] == [
        ("GET", "https://bbs.xiuno.example/sg_sign.htm"),
        ("POST", "https://bbs.xiuno.example/sg_sign.htm"),
        ("GET", "https://bbs.xiuno.example/sg_sign.htm"),
    ]
    assert seen[1].headers["X-Requested-With"] == "XMLHttpRequest"
    summary = unicode_content(seen[3])
    assert "成功签到" in summary and "连续 5 天" in summary and "synth_xiuno_ck" not in summary


async def test_xiuno_sgsign_already_signed_skips_write(monkeypatch):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    env = {"variables": {**XIUNO_VARS, "xiuno_pending": "签到"}, "session": []}
    await offline_fetcher(monkeypatch, [XIUNO_SIGNED_HTML, LOG_OK], seen).do_fetch(
        load_tpl("xiuno-sgsign-signin.json"), env, proxies=[]
    )
    assert len(seen) == 2
    assert all(r.method == "GET" for r in seen[:1])


@pytest.mark.parametrize(
    "variables,replies,expected_calls,err",
    [
        pytest.param(XIUNO_VARS, [REVOKED], 1, "AUTH_EXPIRED", id="revoked"),
        pytest.param({**XIUNO_VARS, "base_url": "http://bbs.xiuno.example"}, [XIUNO_PENDING_HTML], 1, "Fail assert", id="non-https"),
        pytest.param(XIUNO_VARS, ['<html><body><span id="sign">已签</span></body></html>'], 1, "Fail assert", id="guest-no-my-link"),
        pytest.param(XIUNO_VARS, [XIUNO_PENDING_HTML, XIUNO_SIGN_OK, XIUNO_PENDING_HTML], 3, "Fail assert", id="readback-still-pending"),
    ],
)
async def test_xiuno_sgsign_rejects_invalid_and_fake_success(monkeypatch, variables, replies, expected_calls, err):
    monkeypatch.setattr(config, "require_success_assert", True)
    seen = []
    with pytest.raises(Exception, match=err):
        await offline_fetcher(monkeypatch, replies, seen).do_fetch(
            load_tpl("xiuno-sgsign-signin.json"), {"variables": dict(variables), "session": []}, proxies=[]
        )
    assert len(seen) == expected_calls

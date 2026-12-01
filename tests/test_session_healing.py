"""Integration & security tests for 4-Tier Session Auto-Healing Engine & MV3 Sync Extension."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import pathlib
import time

import aiohttp
from aiohttp import web
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session, create_async_engine
from sqlalchemy.orm import sessionmaker
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.web import create_signed_value
import umsgpack

import config
from db import basedb
from db.db_converter import DBconverter
from libs.ai.har_pipeline import split_auth_lifecycle_flows
import libs.fetcher as fetcher_mod
from libs.fetcher import Fetcher
from libs.rolling_session import (
    create_signed_session_token,
    extract_jwt_exp,
    merge_rfc6265_cookies,
    verify_signed_session_token,
)
from run import _init_database
from web.app import Application
import worker as worker_mod

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _make_jwt(exp: int, sub: str = "u1") -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    pld = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": exp}).encode()).decode().rstrip("=")
    return f"{hdr}.{pld}.sig"


def test_rfc6238_totp_and_jinja_filter_and_jwt_exp() -> None:
    secret_b32 = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # b"12345678901234567890"
    f = Fetcher()
    # RFC 6238 Appendix B test vector at T=59 (counter=1) -> SHA-1 8 digits = 94287082, 6 digits = 287082
    assert f.jinja_env.globals["totp"](secret_b32, digits=8, timestamp=59) == "94287082"
    expected_now = f.jinja_env.globals["totp"](secret_b32)
    rendered = f.jinja_env.from_string("{{ secret | totp }}").render(secret=secret_b32)
    assert rendered == expected_now
    assert len(rendered) == 6 and rendered.isdigit()

    exp_ts = int(time.time()) + 1234
    tok = _make_jwt(exp_ts)
    assert extract_jwt_exp(f"Bearer {tok}") == float(exp_ts)
    assert extract_jwt_exp("not-a-jwt") is None


def test_rfc6265_set_cookie_deletion_and_eviction() -> None:
    now = 1_800_000_000.0
    jar = [{"name": "sid", "value": "abc", "domain": "api.example.com", "path": "/", "expires": now + 3600}]
    after_del = merge_rfc6265_cookies(
        jar,
        set_cookie_headers=["sid=; Max-Age=0; Path=/", "fresh=xyz; Max-Age=120; HttpOnly; Secure"],
        request_url="https://api.example.com/v1/login",
        now=now,
    )
    assert [c["name"] for c in after_del] == ["fresh"]
    assert after_del[0]["httpOnly"] is True


@pytest.mark.asyncio
async def test_tier1_proactive_jwt_refresh_and_tier2_to_tier3_totp_fallback(monkeypatch) -> None:
    calls: list[str] = []
    totp_secret = "JBSWY3DPEHPK3PXP"
    fresh_jwt = _make_jwt(int(time.time()) + 3600, "fresh")
    near_exp_jwt = _make_jwt(int(time.time()) + 30, "expiring_soon")

    async def handle_checkin(request):
        auth = request.headers.get("Authorization", "")
        calls.append(f"checkin:{auth}")
        if fresh_jwt in auth or "relogged_at" in auth:
            return web.Response(status=200, text='{"code":0,"message":"签到成功"}', content_type="application/json")
        return web.Response(status=401, text='{"error":"token expired"}', content_type="application/json")

    async def handle_refresh(request):
        body = await request.json()
        calls.append(f"refresh:{body.get('refresh_token')}")
        if body.get("refresh_token") == "broken_rt":
            return web.Response(status=400, text='{"error":"invalid_grant"}', content_type="application/json")
        return web.json_response({"access_token": fresh_jwt, "refresh_token": "rt_2"})

    async def handle_login(request):
        body = await request.json()
        calls.append(f"login:{body.get('totp')}")
        if body.get("totp") == Fetcher().jinja_env.globals["totp"](totp_secret):
            resp = web.Response(
                status=200,
                text='{"access_token":"relogged_at","refresh_token":"rt_3"}',
                content_type="application/json",
            )
            resp.headers.add("Set-Cookie", "session_ck=ok123; Path=/; Max-Age=3600")
            return resp
        return web.Response(status=403, text='{"error":"bad otp"}', content_type="application/json")

    app = web.Application()
    app.router.add_post("/checkin", handle_checkin)
    app.router.add_post("/oauth/refresh", handle_refresh)
    app.router.add_post("/auth/login", handle_login)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"

    monkeypatch.setattr(fetcher_mod, "resolve_blocked_reason", lambda host, **kw: "")
    f = Fetcher()

    try:
        # Case A: Tier 1 proactive refresh fires BEFORE /checkin because exp <= now + 300
        env_proactive = {
            "variables": {"access_token": near_exp_jwt, "refresh_token": "rt_1", "_task_id": 7001, "_userid": 1},
            "session": [],
            "refresh_flow": [
                {
                    "request": {"method": "POST", "url": f"{base}/oauth/refresh", "headers": [], "cookies": [], "data": '{"refresh_token":"{{refresh_token}}"}'},
                    "rule": {
                        "success_asserts": [{"re": "200", "from": "status"}],
                        "failed_asserts": [],
                        "extract_variables": [
                            {"name": "access_token", "re": r'"access_token"\s*:\s*"([^"]+)"', "from": "content"},
                            {"name": "refresh_token", "re": r'"refresh_token"\s*:\s*"([^"]+)"', "from": "content"},
                        ],
                    },
                }
            ],
        }
        signin_tpl = [
            {
                "request": {"method": "POST", "url": f"{base}/checkin", "headers": [{"name": "Authorization", "value": "Bearer {{access_token}}"}], "cookies": [], "data": "{}"},
                "rule": {"success_asserts": [{"re": "签到成功", "from": "content"}], "failed_asserts": [], "extract_variables": []},
            }
        ]
        out_env, _ = await f.do_fetch(signin_tpl, env_proactive)
        assert calls[0] == "refresh:rt_1"
        assert calls[1] == f"checkin:Bearer {fresh_jwt}"
        assert out_env["variables"]["refresh_token"] == "rt_2"

        # Case B: Tier 2 refresh fails -> falls back to Tier 3 pure-protocol relogin_flow with TOTP
        calls.clear()
        env_fallback = {
            "variables": {"access_token": "stale_at", "refresh_token": "broken_rt", "totp_secret": totp_secret, "_task_id": 7002, "_userid": 1},
            "session": [],
            "refresh_flow": env_proactive["refresh_flow"],
            "relogin_flow": [
                {
                    "request": {"method": "POST", "url": f"{base}/auth/login", "headers": [], "cookies": [], "data": '{"totp":"{{totp_secret | totp}}"}'},
                    "rule": {
                        "success_asserts": [{"re": "200", "from": "status"}],
                        "failed_asserts": [],
                        "extract_variables": [
                            {"name": "access_token", "re": r'"access_token"\s*:\s*"([^"]+)"', "from": "content"},
                            {"name": "refresh_token", "re": r'"refresh_token"\s*:\s*"([^"]+)"', "from": "content"},
                        ],
                    },
                }
            ],
        }
        out2, _ = await f.do_fetch(signin_tpl, env_fallback)
        assert calls[1] == "refresh:broken_rt"
        assert calls[2].startswith("login:")
        assert calls[3] == "checkin:Bearer relogged_at"
        assert out2["variables"]["access_token"] == "relogged_at"
        assert out2["variables"]["refresh_token"] == "rt_3"
    finally:
        await f.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_tier1_keepalive_no_tasklog_and_tier4_recovery_link(monkeypatch) -> None:
    import tests.test_worker_do as twd

    async def handle_ka(request):
        resp = web.Response(status=200, text="ok")
        resp.headers.add("Set-Cookie", "ka_ck=alive99; Path=/; Max-Age=7200")
        return resp

    app = web.Application()
    app.router.add_get("/keepalive", handle_ka)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"

    monkeypatch.setattr(fetcher_mod, "resolve_blocked_reason", lambda host, **kw: "")
    monkeypatch.setattr(worker_mod, "Pusher", twd._FakePusher)

    db = twd.FakeDB()
    bw = worker_mod.BaseWorker(db=db)
    orig_fetcher = bw.fetcher
    ka_task = twd.make_task(
        init_env=await db.user.encrypt(10, {"keepalive_url": f"{base}/keepalive", "keepalive_interval": 1800}),
    )
    try:
        assert await bw.run_keepalive_once(ka_task) is True
        # Silent keepalive updates runtime_session without polluting tasklog
        assert len(db.tasklog_add_calls) == 0
        assert len(db.task_mod_calls) == 1
        saved_sess = await db.user.decrypt(10, db.task_mod_calls[-1]["session"])
        assert any(c["name"] == "ka_ck" and c["value"] == "alive99" for c in saved_sess)

        # Tier 4 signed recovery link pushed on terminal failure
        class _AuthFailFetcher:
            async def do_fetch(self, *a, **kw):
                raise RuntimeError("HTTP 401 unauthorized token expired")

        bw.fetcher = _AuthFailFetcher()
        twd._FakePusher.contents = []
        assert await bw.do(twd.make_task(retry_count=0, last_failed_count=0)) is False
        pushed_msg = twd._FakePusher.contents[-1]
        assert "/session/recover?token=" in pushed_msg
        tok = pushed_msg.split("/session/recover?token=", 1)[1].split()[0]
        claims = verify_signed_session_token(tok, expected_purpose="recover")
        assert claims and claims["uid"] == 10 and claims["tid"] == 1

        # CHALLENGE_BLOCKED also halts without bypass and includes signed recovery link
        class _ChallengeFetcher:
            async def do_fetch(self, *a, **kw):
                raise RuntimeError("HTTP 403 Cloudflare Turnstile verify you are human")

        bw.fetcher = _ChallengeFetcher()
        twd._FakePusher.contents = []
        assert await bw.do(twd.make_task(id=2)) is False
        assert db.task_mod_calls[-1]["disabled"] is True
        assert db.task_mod_calls[-1]["next"] is None
        assert "CHALLENGE_BLOCKED" in twd._FakePusher.contents[-1]
        assert "/session/recover?token=" in twd._FakePusher.contents[-1]
    finally:
        await orig_fetcher.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_tier4_session_sync_recover_routes_and_ai_auth_splitter(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "sync_test.db"
    monkeypatch.setattr(config.sqlite3, "path", str(db_path))
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setattr(
        basedb,
        "async_session",
        async_scoped_session(
            sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
            scopefunc=asyncio.current_task,
        ),
    )
    db = await _init_database(logging.getLogger(__name__))
    await DBconverter().convert_new_type(db)
    await db.user.add("owner@example.com", "owner-pass-123", "127.0.0.1")
    await db.user.add("other@example.com", "other-pass-123", "127.0.0.1")
    owner = await db.user.get(email="owner@example.com", fields=("id",))
    other = await db.user.get(email="other@example.com", fields=("id",))

    tpl_id = await db.tpl.add(owner["id"], b"", await db.user.encrypt(owner["id"], []), "[]", init_env="{}")
    await db.tpl.mod(tpl_id, sitename="SyncSite", siteurl="https://api.syncsite.example.com/checkin")
    task_id = await db.task.add(tpl_id, owner["id"], await db.user.encrypt(owner["id"], {}))
    await db.task.mod(task_id, disabled=1, next=None)
    other_task_id = await db.task.add(tpl_id, other["id"], await db.user.encrypt(other["id"], {}))

    owner_cookie = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": owner["id"]})).decode()
    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"

    try:
        async with aiohttp.ClientSession(cookies={"user": owner_cookie}) as authed:
            tok_resp = await authed.post(f"{base}/api/session/token")
            assert tok_resp.status == 200
            sync_token = (await tok_resp.json())["token"]

            # Wave 5 Gate 2: Optimistic /task/<id>/quick API + IDOR & BROWSER_VERIFY guards
            q_toggle = await authed.post(f"{base}/task/{task_id}/quick", json={"op": "toggle_disable"})
            assert q_toggle.status == 200 and (await q_toggle.json())["disabled"] == 0
            q_note = await authed.post(f"{base}/task/{task_id}/quick", json={"op": "set_note", "value": "fast-note"})
            assert q_note.status == 200 and (await q_note.json())["note"] == "fast-note"
            q_grp = await authed.post(f"{base}/task/{task_id}/quick", json={"op": "set_group", "value": "Daily"})
            assert q_grp.status == 200 and (await q_grp.json())["_groups"] == "Daily"
            q_push = await authed.post(f"{base}/task/{task_id}/quick", json={"op": "toggle_push", "key": "pushen"})
            assert q_push.status == 200 and (await q_push.json())["pushsw"]["pushen"] is False
            q_idor = await authed.post(f"{base}/task/{other_task_id}/quick", json={"op": "toggle_disable"})
            assert q_idor.status == 401 or q_idor.status == 403
            await db.task.mod(task_id, disabled=1, browser_state=2)
            q_bv = await authed.post(f"{base}/task/{task_id}/quick", json={"op": "toggle_disable"})
            assert q_bv.status == 400
            await db.task.mod(task_id, disabled=1, browser_state=0)

        async with aiohttp.ClientSession() as ext:
            # Unauthorized sync rejected
            unauth = await ext.post(f"{base}/api/session/sync", json={"domain": "api.syncsite.example.com", "cookies": []})
            assert unauth.status == 401

            # Cross-user IDOR task_id rejected with 403
            idor = await ext.post(
                f"{base}/api/session/sync",
                headers={"Authorization": f"Bearer {sync_token}"},
                json={"domain": "api.syncsite.example.com", "task_id": other_task_id, "cookies": [{"name": "sid", "value": "x"}]},
            )
            assert idor.status == 403

            # Valid domain match updates runtime_session and re-enables disabled task
            ok_sync = await ext.post(
                f"{base}/api/session/sync",
                headers={"Authorization": f"Bearer {sync_token}"},
                json={"domain": "syncsite.example.com", "cookies": [{"name": "sid", "value": "ext_live_ck"}]},
            )
            assert ok_sync.status == 200
            assert (await ok_sync.json())["updated_tasks"] == 1
            t_after = await db.task.get(task_id)
            assert t_after["disabled"] == 0 and t_after["next"] is not None

            # Signed recovery link GET + POST
            bad_rec = await ext.get(f"{base}/session/recover?token=tampered.sig")
            assert bad_rec.status == 403

            rec_tok = create_signed_session_token(owner["id"], task_id, purpose="recover", ttl=600)
            await db.task.mod(task_id, disabled=1, next=None)
            get_rec = await ext.get(f"{base}/session/recover?token={rec_tok}")
            assert get_rec.status == 200
            assert "default-src 'self'" in get_rec.headers.get("Content-Security-Policy", "")
            post_rec = await ext.post(
                f"{base}/session/recover",
                data={"token": rec_tok, "cookie_header": "sid=recovered_ck", "access_token": "at_recovered"},
            )
            assert post_rec.status == 200
            t_restored = await db.task.get(task_id)
            assert t_restored["disabled"] == 0
            dec_env = await db.user.decrypt(owner["id"], t_restored["env"])
            assert dec_env["access_token"] == "at_recovered"
    finally:
        await app.fetcher.close()
        server.stop()
        await engine.dispose()


def test_ai_auth_lifecycle_splitter_and_mv3_extension_manifest() -> None:
    steps = [
        {"request": {"method": "POST", "url": "https://s.example.com/auth/login", "data": '{"user":"a","totp":"123456"}'}},
        {"request": {"method": "POST", "url": "https://s.example.com/oauth2/token", "data": '{"grant_type":"refresh_token","refresh_token":"r1"}'}},
        {"request": {"method": "POST", "url": "https://s.example.com/v2/checkin/daily", "data": '{"action":"signin"}'}},
    ]
    split = split_auth_lifecycle_flows(steps)
    assert len(split["relogin_flow"]) == 1
    assert "{{totp_secret | totp}}" in split["relogin_flow"][0]["request"]["data"]
    assert len(split["refresh_flow"]) == 1
    assert len(split["signin_flow"]) == 1

    ext_dir = _ROOT / "web" / "static" / "get-cookies-extension"
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["version"] == "2.4.0"
    sw_text = (ext_dir / "service_worker.js").read_text(encoding="utf-8")
    assert "chrome.cookies.onChanged.addListener" in sw_text
    assert "/api/session/sync" in sw_text
    assert "domainMatchesAllowlist" in sw_text
    opt_html = (ext_dir / "options" / "options.html").read_text(encoding="utf-8")
    assert "syncToken" in opt_html and "syncDomains" in opt_html

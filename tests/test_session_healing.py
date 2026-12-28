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
from libs.cookie_utils import CookieSession
from libs.fetcher import Fetcher
from libs.rolling_session import (
    RollingSessionJar,
    create_signed_session_token,
    extract_jwt_exp,
    merge_rfc6265_cookies,
    parse_set_cookie_header,
    verify_signed_session_token,
)
from libs.signin_receipt import collect_trial_known_values, sanitize_trial_error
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
        rejected = web.json_response({'error': 'token expired'}, status=401)
        rejected.set_cookie('rejected_session', 'discard', path='/')
        return rejected

    async def handle_refresh(request):
        assert 'rejected_session' not in request.cookies
        body = await request.json()
        calls.append(f"refresh:{body.get('refresh_token')}")
        if body.get("refresh_token") == "broken_rt":
            return web.Response(status=400, text='{"error":"invalid_grant"}', content_type="application/json")
        return web.json_response({"access_token": fresh_jwt, "refresh_token": "rt_2"})

    async def handle_login(request):
        assert 'rejected_session' not in request.cookies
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

    async def handle_graphql(request):
        return web.json_response({'errors': [{'message': 'operation failed'}]})

    app = web.Application()
    app.router.add_post("/checkin", handle_checkin)
    app.router.add_post('/graphql', handle_graphql)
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
            "allow_relogin": True,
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
        graphql = {'request': dict(signin_tpl[0]['request'], url=f'{base}/graphql'),
                   'rule': {'success_asserts': [{'re': '200', 'from': 'status'}]}}
        with pytest.raises(Exception, match='服务端返回失败结果'):
            await f.do_fetch([graphql], {'variables': {}, 'session': []}, proxies=[])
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
    import secrets
    from db import DB
    from db.redisdb import RedisDB
    from libs._utils import crypto
    monkeypatch.setattr(config, 'cookie_secret', secrets.token_hex(32))
    ephemeral_key = secrets.token_bytes(32)
    monkeypatch.setattr(config, 'aes_key', ephemeral_key)
    # These legacy functions bind the application key at import time.
    for cipher in (crypto.aes_encrypt, crypto.aes_decrypt):
        monkeypatch.setattr(cipher, '__defaults__', (config.aes_key, *cipher.__defaults__[1:]))
    monkeypatch.setattr(config, 'db_type', 'sqlite3')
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
    db = DB()
    db.redis = RedisDB(host='')
    await DBconverter().convert_new_type(db)
    await db.user.add("owner@example.com", "owner-pass-123", "127.0.0.1")
    await db.user.add("other@example.com", "other-pass-123", "127.0.0.1")
    owner = await db.user.get(email="owner@example.com", fields=("id",))
    other = await db.user.get(email="other@example.com", fields=("id",))

    tpl_id = await db.tpl.add(owner["id"], b"", await db.user.encrypt(owner["id"], []), "[]", init_env="{}")
    seen = []
    async def observe(request):
        seen.append((request.headers.get('Authorization'), request.headers.get('X-Refresh'), request.headers.get('Cookie')))
        response = web.Response(text='签到成功 access=rotated-at refresh=rotated-rt')
        if request.query.get('rotate'):
            response.set_cookie('sid', 'rotated-cookie', path='/')
        return response
    sink = web.Application()
    sink.router.add_get('/checkin', observe)
    receiver = web.AppRunner(sink)
    await receiver.setup()
    await web.TCPSite(receiver, '127.0.0.1', 0).start()
    endpoint = f'http://127.0.0.1:{receiver.addresses[0][1]}/checkin'
    monkeypatch.setattr(fetcher_mod, 'resolve_blocked_reason', lambda host, **kw: '')
    await db.tpl.mod(tpl_id, sitename='SyncSite', siteurl=endpoint)
    seed = {'access_token': 'initial', 'refresh_token': 'initial-rt', 'cookie': 'sid=initial', '_account_group': 'shared'}
    task_id = await db.task.add(tpl_id, owner['id'], await db.user.encrypt(owner['id'], seed))
    await db.task.mod(task_id, disabled=1, next=None)
    other_task_id = await db.task.add(tpl_id, other["id"], await db.user.encrypt(other["id"], {}))

    owner_cookie = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": owner["id"]})).decode()
    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"

    async def outbound(tid):
        runtime, _, _ = await worker_mod.load_task_runtime_env(db, await db.task.get(tid))
        headers = [{'name': k, 'value': v} for k, v in [('Authorization', 'Bearer {{ access_token }}'), ('X-Refresh', '{{ refresh_token }}'), ('Cookie', '{{ cookie }}')]]
        flow = [{'request': {'method': 'GET', 'url': endpoint, 'headers': headers, 'cookies': []},
                 'rule': {'success_asserts': [], 'failed_asserts': [], 'extract_variables': []}}]
        await app.fetcher.build_response({**flow[0], 'env': runtime}, {}, False, False, False)
        return seen[-1]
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
                json={'domain': '127.0.0.1', 'cookies': [{'name': 'sid', 'value': 'ext_live_ck'}]},
            )
            assert ok_sync.status == 200
            assert (await ok_sync.json())["updated_tasks"] == 1
            t_after = await db.task.get(task_id)
            assert t_after["disabled"] == 0 and t_after["next"] is not None
            second = await db.task.add(tpl_id, owner['id'], await db.user.encrypt(owner['id'], {**seed, 'cookie': 'sid=B'}))
            b_before = await db.task.get(second)
            payload = {'domain': '127.0.0.1', 'access_token': 'replacement', 'refresh_token': 'next-rt',
                       'cookies': [{'name': 'sid', 'value': 'A'}]}
            async def sync(**overrides):
                return await ext.post(f'{base}/api/session/sync', headers={'Authorization': f'Bearer {sync_token}'}, json={**payload, **overrides})
            conflict = await sync()
            assert conflict.status == 409 and conflict.reason == 'Conflict'
            assert (await conflict.json()) == {'ok': False, 'error': '同站点有多个任务，请绑定具体任务 ID'}
            assert (await sync(task_id=task_id, domain='another.example')).status == 400
            assert (await sync(task_id=task_id, cookies=[{'name': 'sid', 'value': 'X', 'domain': 'another.example'}])).status == 400
            assert await db.task.get(task_id) == t_after and await db.task.get(second) == b_before
            assert (await sync(task_id=task_id)).status == 200
            assert await db.task.get(second) == b_before
            assert await outbound(second) == ('Bearer initial', 'initial-rt', 'sid=B')
            assert await outbound(task_id) == ('Bearer replacement', 'next-rt', 'sid=A')
            bw = worker_mod.BaseWorker(db=db)
            try:
                rotate = [{'request': {'method': 'GET', 'url': endpoint + '?rotate=1', 'headers': [], 'cookies': []},
                           'rule': {'success_asserts': [{'re': '签到成功', 'from': 'content'}], 'failed_asserts': [],
                                    'extract_variables': [{'name': k, 'from': 'content', 're': pattern}
                                                          for k, pattern in [('access_token', r'access=(\S+)'), ('refresh_token', r'refresh=(\S+)')]]}}]
                await db.tpl.mod(tpl_id, tpl=await db.user.encrypt(owner['id'], rotate))
                assert await bw.do(await db.task.get(task_id)) is True
                assert await outbound(task_id) == ('Bearer rotated-at', 'rotated-rt', 'sid=rotated-cookie')
                for failed in (False, True):
                    fresh_token = f'synced-during-run-{failed}'
                    async def race(task, tpl, runtime, sql_session):
                        response = await sync(task_id=task_id, **{'access_token': fresh_token})
                        assert response.status == 200
                        if failed:
                            raise ValueError('old credential rejected')
                        return runtime
                    monkeypatch.setattr(bw, '_execute_har_signin', race)
                    assert db.batcher is not None
                    assert await bw.do(await db.task.get(task_id)) is False
                    await db.batcher.flush()
                    assert (await outbound(task_id))[0] == f'Bearer {fresh_token}'
                    assert not (await db.task.get(task_id))['disabled']
            finally:
                await bw.fetcher.close()
            await db.task.delete(second)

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
            assert await outbound(task_id) == ('Bearer at_recovered', 'next-rt', 'sid=recovered_ck')
        async with aiohttp.ClientSession(cookies={'user': owner_cookie}) as authed:
            edited = await authed.post(f'{base}/task/{task_id}/edit', data={
                '_binux_tplid': str(tpl_id), '_binux_note': '', '_binux_proxy': '', '_binux_retry_count': '', '_binux_retry_interval': '',
                'cookie': 'sid=edited', 'access_token': 'edited-at', 'refresh_token': 'edited-rt'}, allow_redirects=False)
            assert edited.status == 302
            assert await outbound(task_id) == ('Bearer edited-at', 'edited-rt', 'sid=edited')
    finally:
        await receiver.cleanup()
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
    opt_html = (ext_dir / "options" / "options.html").read_text(encoding="utf-8")
    assert "syncToken" in opt_html and "syncDomains" in opt_html


@pytest.mark.asyncio
async def test_my_dashboard_enabled_task_hides_disabled_badge_and_css_layers(tmp_path, monkeypatch) -> None:
    import re

    css_text = (_ROOT / "web" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert css_text.count("@layer components{") == 1
    comp_idx = css_text.find("@layer components{")
    badge_idx = css_text.find(".qd-badge{")
    util_idx = css_text.find("@layer utilities{")
    assert 0 <= comp_idx < badge_idx < util_idx, "Custom .qd-badge must live inside @layer components before @layer utilities"
    assert "until-found" in css_text

    db_path = tmp_path / "dashboard_badge_test.db"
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
    await db.user.add("dash@example.com", "dash-pass-123", "127.0.0.1")
    user = await db.user.get(email="dash@example.com", fields=("id",))

    tpl_id = await db.tpl.add(user["id"], b"", await db.user.encrypt(user["id"], []), "[]", init_env="{}")
    await db.tpl.mod(tpl_id, sitename="DashSite", siteurl="https://api.dash.example.com/checkin")
    enabled_tid = await db.task.add(tpl_id, user["id"], await db.user.encrypt(user["id"], {}))
    await db.task.mod(enabled_tid, disabled=0, note="   ")
    disabled_tid = await db.task.add(tpl_id, user["id"], await db.user.encrypt(user["id"], {}))
    await db.task.mod(disabled_tid, disabled=1, note="real_note")

    cookie = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": user["id"]})).decode()
    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"

    try:
        async with aiohttp.ClientSession(cookies={"user": cookie}) as client:
            resp = await client.get(f"{base}/my/")
            assert resp.status == 200
            html = await resp.text()

        en_row = re.search(rf'<tr[^>]*data-task-row="{enabled_tid}"[\s\S]*?</tr>', html)
        dis_row = re.search(rf'<tr[^>]*data-task-row="{disabled_tid}"[\s\S]*?</tr>', html)
        assert en_row and dis_row

        en_html = en_row.group(0)
        dis_html = dis_row.group(0)
        en_badge = re.search(r'<span[^>]*data-task-disabled-badge[^>]*>', en_html)
        dis_badge = re.search(r'<span[^>]*data-task-disabled-badge[^>]*>', dis_html)
        assert en_badge and re.search(r'\shidden(?=[\s>/])', en_badge.group(0))
        en_cls = re.search(r'class="([^"]*)"', en_badge.group(0))
        assert en_cls and "hidden" not in en_cls.group(1).split()
        assert dis_badge and not re.search(r'\shidden(?=[\s>/])', dis_badge.group(0))

        en_copy = re.search(r'<button[^>]*data-task-note-copy[^>]*>', en_html)
        dis_copy = re.search(r'<button[^>]*data-task-note-copy[^>]*>', dis_html)
        assert en_copy and re.search(r'\shidden(?=[\s>/])', en_copy.group(0))
        assert dis_copy and not re.search(r'\shidden(?=[\s>/])', dis_copy.group(0))
        assert "+ 备注" in en_html
    finally:
        await app.fetcher.close()
        server.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_httponly_set_cookie_multistep_and_trial_diagnostics(tmp_path, monkeypatch) -> None:
    from urllib.parse import quote_plus
    from libs.ai.har_redaction import redact_text
    import tests.test_worker_do as twd

    # 1. CookieSession.from_json cleanly accepts Playwright storage_state, MV3 cookies, Domain= dedup & Max-Age=0 deletion
    now = time.time()
    merged = merge_rfc6265_cookies(
        [],
        new_cookies=[
            {
                "name": "pw_sess",
                "value": "pw_val",
                "domain": "www.kejiwanjia.net",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "no_restriction",
            },
            {
                "name": "ext_sess",
                "value": "ext_val",
                "domain": ".kejiwanjia.net",
                "path": "/",
                "expirationDate": now + 3600,
                "httpOnly": True,
                "hostOnly": False,
                "storeId": "0",
                "session": False,
                "sameSite": "unspecified",
            },
        ],
        request_url="https://www.kejiwanjia.net/wp-json/jwt-auth/v1/token",
        now=now,
    )
    assert {c["name"] for c in merged} == {"pw_sess", "ext_sess"}
    jar = CookieSession()
    jar.from_json(merged)
    assert jar["pw_sess"] == "pw_val"
    assert jar["ext_sess"] == "ext_val"
    dumped_pw = next(c for c in jar.to_json() if c["name"] == "pw_sess")
    dumped_ext = next(c for c in jar.to_json() if c["name"] == "ext_sess")
    assert dumped_pw.get("sameSite") == "None" and dumped_pw.get("httpOnly") is True
    assert "sameSite" not in dumped_ext

    class _ReqStub:
        def __init__(self, url: str) -> None:
            self.url = url
            self.headers = {}

    cookie_hdr = jar.get_cookie_header(_ReqStub("https://www.kejiwanjia.net/wp-json/b2/v1/userMission"))
    assert "pw_sess=pw_val" in cookie_hdr and "ext_sess=ext_val" in cookie_hdr

    # P1-1 / P2-1 / N2: Domain=example.com canonicalizes, self-heals legacy bare+dot duplicates, deletes cleanly, rejects cross-domain
    assert parse_set_cookie_header("evil=1; Domain=victim.com; Path=/", request_url="https://attacker.example.com/p", now=now) is None
    assert parse_set_cookie_header("tld=1; Domain=com; Path=/", request_url="https://api.example.com/p", now=now) is None
    for legacy_prior in (
        [
            {"name": "leg", "value": "stale", "domain": "example.com", "path": "/"},
            {"name": "leg", "value": "fresh", "domain": ".example.com", "path": "/"},
        ],
        [
            {"name": "leg", "value": "fresh", "domain": ".example.com", "path": "/"},
            {"name": "leg", "value": "stale", "domain": "example.com", "path": "/"},
        ],
    ):
        _, healed = RollingSessionJar.merge_atomic({}, legacy_prior, {}, [], succeeded=True, now=now)
        assert len(healed) == 1 and healed[0]["domain"] == ".example.com" and healed[0]["value"] == "fresh"

    dom_hdr = ("dom_sid=d1; Domain=example.com; Path=/; HttpOnly; Max-Age=3600", "https://api.example.com/login")
    dom_jar = CookieSession()
    dom_jar.from_json(merge_rfc6265_cookies([], set_cookie_headers=[dom_hdr], now=now))
    _, dom_persisted_1 = RollingSessionJar.merge_atomic(
        {}, [], {}, dom_jar.to_json(), succeeded=True, set_cookie_headers=[dom_hdr], now=now,
    )
    assert len([c for c in dom_persisted_1 if c["name"] == "dom_sid"]) == 1
    assert dom_persisted_1[0]["domain"] == ".example.com"
    dom_jar_check = CookieSession()
    dom_jar_check.from_json(dom_persisted_1)
    assert dom_jar_check.get_cookie_header(_ReqStub("https://api.example.com/checkin")).count("dom_sid=d1") == 1
    del_hdr = ("dom_sid=; Domain=example.com; Path=/; Max-Age=0", "https://api.example.com/logout")
    _, dom_persisted_2 = RollingSessionJar.merge_atomic(
        {}, dom_persisted_1, {}, [], succeeded=True, set_cookie_headers=[del_hdr], now=now + 10,
    )
    assert not any(c["name"] == "dom_sid" for c in dom_persisted_2)

    # P3-2: COOKIE_HDR_VALUE does not double-wrap {{cookie}}}} or swallow the rest of a minified JS line
    assert redact_text(
        'Cookie: a=1; b=CookieSecret666\n{"cookie": "JsonSecret"}\n{cookie:e,x:1}'
    ) == 'Cookie: {{cookie}}\n{"cookie": "{{cookie}}"}\n{cookie:{{cookie}},x:1}'

    # 2. Full 5-step kejiwanjia.net-style flow across Run 1, Run 2 (worker), Run 3 (/task/<id>/run), Run 4 (lock race) + trial redaction
    seen_login_cookies: list[str] = []
    seen_mission_auth: list[str] = []
    run4_entered = asyncio.Event()
    run4_release = asyncio.Event()

    async def handle_token(request):
        seen_login_cookies.append(request.headers.get("Cookie", ""))
        form = await request.post()
        assert form.get("username") == "u@example.com"
        assert form.get("password") == "SuperSecretPwd999"
        run_no = len(seen_login_cookies)
        if run_no == 4:
            run4_entered.set()
            await run4_release.wait()
        resp = web.Response(
            status=200,
            text=json.dumps(
                {
                    "token": f"jwt_tok_{run_no}",
                    "link": "https://www.kejiwanjia.net/u/101",
                },
                separators=(",", ":"),
            ),
            content_type="application/json",
        )
        sid_val = ("xyz", "xyz2", "xyz3", "xyz4")[min(run_no - 1, 3)]
        resp.headers.add(
            "Set-Cookie",
            f"PHPSESSID={sid_val}; Path=/; HttpOnly; SameSite=Lax; Max-Age=3600",
        )
        return resp

    async def handle_get_mission(request):
        assert request.headers.get("Authorization", "").startswith("Bearer jwt_tok_")
        assert "PHPSESSID=" in request.headers.get("Cookie", "")
        return web.json_response([])

    async def handle_user_mission(request):
        auth = request.headers.get("Authorization", "")
        seen_mission_auth.append(auth)
        assert "PHPSESSID=" in request.headers.get("Cookie", "")
        return web.json_response("15")

    async def handle_user_info(request):
        assert "PHPSESSID=" in request.headers.get("Cookie", "")
        return web.Response(
            status=200,
            text='{"credit":"115","name":"u1","other":{},"lv":{"name":"VIP","desc":""}}',
            content_type="application/json",
        )

    site_app = web.Application()
    site_app.router.add_post("/wp-json/jwt-auth/v1/token", handle_token)
    site_app.router.add_post("/wp-json/b2/v1/getUserMission", handle_get_mission)
    site_app.router.add_post("/wp-json/b2/v1/userMission", handle_user_mission)
    site_app.router.add_post("/wp-json/b2/v1/getUserInfo", handle_user_info)
    site_runner = web.AppRunner(site_app)
    await site_runner.setup()
    await web.TCPSite(site_runner, "127.0.0.1", 0).start()
    site_base = f"http://127.0.0.1:{site_runner.addresses[0][1]}"

    db_path = tmp_path / "httponly_multistep.db"
    monkeypatch.setattr(config.sqlite3, "path", str(db_path))
    monkeypatch.setattr(config.redis, "host", "")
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
    await db.user.add("multi@example.com", "multi-pass-123", "127.0.0.1")
    user = await db.user.get(email="multi@example.com", fields=("id",))

    tpl_steps = [
        {
            "request": {
                "method": "POST",
                "url": f"{site_base}/wp-json/jwt-auth/v1/token",
                "headers": [{"name": "Content-Type", "value": "application/x-www-form-urlencoded"}],
                "cookies": [],
                "data": "username={{username|urlencode}}&password={{password|urlencode}}",
            },
            "rule": {
                "success_asserts": [{"re": "200", "from": "status"}],
                "failed_asserts": [{"re": '"code"', "from": "content"}],
                "extract_variables": [
                    {"name": "token", "re": '"token":"(.+?)"', "from": "content"},
                ],
            },
        },
        {
            "request": {
                "method": "POST",
                "url": f"{site_base}/wp-json/b2/v1/getUserMission",
                "headers": [{"name": "Authorization", "value": "Bearer {{token}}"}],
                "cookies": [],
                "data": "count=1&paged=1",
            },
            "rule": {"success_asserts": [{"re": "200", "from": "status"}], "failed_asserts": [], "extract_variables": []},
        },
        {
            "request": {
                "method": "POST",
                "url": f"{site_base}/wp-json/b2/v1/userMission",
                "headers": [{"name": "Authorization", "value": "Bearer {{token}}"}],
                "cookies": [],
                "data": "",
            },
            "rule": {
                "success_asserts": [{"re": "200", "from": "status"}],
                "failed_asserts": [],
                "extract_variables": [{"name": "credit", "re": r'"(\d+)"', "from": "content"}],
            },
        },
        {
            "request": {
                "method": "POST",
                "url": f"{site_base}/wp-json/b2/v1/getUserInfo",
                "headers": [{"name": "Authorization", "value": "Bearer {{token}}"}],
                "cookies": [],
                "data": "ref=null",
            },
            "rule": {
                "success_asserts": [{"re": "200", "from": "status"}],
                "failed_asserts": [],
                "extract_variables": [
                    {"name": "zjf", "re": r'"credit":"(\d+)",', "from": "content"},
                    {"name": "name", "re": r'"name":"(.+?)"', "from": "content"},
                    {"name": "lvname", "re": r'},"lv":{"name":"(.+?)",', "from": "content"},
                ],
            },
        },
        {
            "request": {
                "method": "POST",
                "url": "api://util/unicode",
                "headers": [],
                "cookies": [],
                "data": "content=用户名：{{name}}，等级：{{lvname}}，总积分：{{zjf}}\\r\\n 签到结果：恭喜！您今天获得了 {{credit}} 积分",
            },
            "rule": {
                "success_asserts": [
                    {"re": "200", "from": "status"},
                    {"re": '"状态": "200"', "from": "content"},
                ],
                "failed_asserts": [],
                "extract_variables": [{"name": "__log__", "re": '"转换后": "(.*)"', "from": "content"}],
            },
        },
    ]

    tpl_id = await db.tpl.add(
        user["id"],
        b"",
        await db.user.encrypt(user["id"], tpl_steps),
        json.dumps(["username", "password"]),
        init_env="{}",
    )
    task_id = await db.task.add(
        tpl_id,
        user["id"],
        await db.user.encrypt(
            user["id"],
            {"username": "u@example.com", "password": "SuperSecretPwd999", "_account_group": "grp_kjwj",
             "_binux_allow_relogin": True},
        ),
    )

    monkeypatch.setattr(fetcher_mod, "resolve_blocked_reason", lambda host, **kw: "")
    monkeypatch.setattr(worker_mod, "Pusher", twd._FakePusher)

    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    qd_base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    monkeypatch.setattr(fetcher_mod, "local_host", qd_base)

    bw = worker_mod.BaseWorker(db=db)
    try:
        # Run 1 persists httpOnly Set-Cookie into task.session
        task1 = await db.task.get(task_id)
        assert await bw.do(task1) is True
        if getattr(db, "batcher", None) is not None:
            await db.batcher.flush()
        task_after_1 = await db.task.get(task_id)
        saved_sess_1 = await db.user.decrypt(user["id"], task_after_1["session"])
        assert any(c["name"] == "PHPSESSID" and c["value"] == "xyz" and c.get("httpOnly") is True for c in saved_sess_1)

        # Run 2 loads httpOnly cookie via CookieSession.from_json without raising TypeError
        assert await bw.do(task_after_1) is True
        if getattr(db, "batcher", None) is not None:
            await db.batcher.flush()
        assert "PHPSESSID=xyz" in seen_login_cookies[1]
        assert seen_mission_auth == ["Bearer jwt_tok_1", "Bearer jwt_tok_2"]
        task_after_2 = await db.task.get(task_id)
        saved_sess_2 = await db.user.decrypt(user["id"], task_after_2["session"])
        assert len([c for c in saved_sess_2 if c["name"] == "PHPSESSID"]) == 1
        assert any(c["name"] == "PHPSESSID" and c["value"] == "xyz2" and c.get("httpOnly") is True for c in saved_sess_2)

        # 3. A live manual run persists this task's rotated session and metadata.
        cookie = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": user["id"]})).decode()
        async with aiohttp.ClientSession(cookies={"user": cookie}) as client:
            manual_resp = await client.post(f"{qd_base}/task/{task_id}/run")
            assert manual_resp.status == 200
            assert manual_resp.headers["X-QD-Result"] == "success"
            manual_html = await manual_resp.text()
            assert "运行成功" in manual_html
            assert "PHPSESSID=xyz2" in seen_login_cookies[2]

        task_after_3 = await db.task.get(task_id)
        saved_sess_3 = await db.user.decrypt(user["id"], task_after_3["session"])
        saved_env_3 = await db.user.decrypt(user["id"], task_after_3["env"])
        assert len([c for c in saved_sess_3 if c["name"] == "PHPSESSID"]) == 1
        assert any(c["name"] == "PHPSESSID" and c["value"] == "xyz3" and c.get("httpOnly") is True for c in saved_sess_3)
        assert saved_env_3.get("_account_group") == "grp_kjwj"
        assert isinstance(saved_env_3.get("_expires_at"), (int, float)) and saved_env_3["_expires_at"] > time.time()

        # N1: Concurrent manual /task/<id>/run vs scheduled worker.do skips duplicate run after lock release
        await db.task.mod(task_id, next=int(time.time()) - 5)
        stale_due_task = await db.task.get(task_id)
        async with aiohttp.ClientSession(cookies={"user": cookie}) as client:
            manual_fut = asyncio.create_task(client.post(f"{qd_base}/task/{task_id}/run"))
            await asyncio.wait_for(run4_entered.wait(), timeout=10.0)
            sched_fut = asyncio.create_task(bw.do(stale_due_task))
            await asyncio.sleep(0.05)
            run4_release.set()
            manual_resp4 = await manual_fut
            sched_ran = await sched_fut
            assert manual_resp4.status == 200
            assert "运行成功" in await manual_resp4.text()
            assert sched_ran is False
            assert len(seen_login_cookies) == 4

        # 4. Trial error redaction covers raw, URL-encoded, JSON-escaped, Bearer, Cookie header & proxy secrets
        pwd_special = 'Sec"ret+Pass!999'
        proxy_url = "http://puser:ProxySecret888@127.0.0.1:8080"
        trial_known = collect_trial_known_values({"password": pwd_special, "_binux_proxy": proxy_url})
        for raw_msg, forbidden in (
            (f"err urlenc {quote_plus(pwd_special)}", quote_plus(pwd_special)),
            (f"err json {json.dumps(pwd_special)}", json.dumps(pwd_special)[1:-1]),
            ("Authorization: Bearer BearerSecret777 failed", "BearerSecret777"),
            ("Cookie: a=1; b=CookieSecret666 rejected", "CookieSecret666"),
            ("proxy auth failed ProxySecret888", "ProxySecret888"),
        ):
            scrubbed = sanitize_trial_error(raw_msg, trial_known)
            assert forbidden not in scrubbed and pwd_special not in scrubbed

        async def _broken_step_fetch(*args, **kwargs):
            raise TypeError(f"broken loader {quote_plus(pwd_special)} Authorization: Bearer BearerSecret777 ProxySecret888")

        monkeypatch.setattr(app.fetcher, "fetch", _broken_step_fetch)
        async with aiohttp.ClientSession(cookies={"user": cookie}) as client:
            trial_resp = await client.post(
                f"{qd_base}/tpl/{tpl_id}/run?format=json",
                headers={"X-QD-Editor": "1"},
                json={
                    "env": {
                        "variables": {
                            "username": "u@example.com",
                            "password": pwd_special,
                            "_binux_proxy": proxy_url,
                        },
                        "session": [],
                    }
                },
            )
            assert trial_resp.status == 200
            payload = await trial_resp.json()
            serialized_payload = json.dumps(payload)
            assert payload["success"] is False
            assert payload["failed_step"] == 1
            assert "broken loader" in payload["message"]
            assert "broken loader" in payload["steps"][0]["message"]
            for secret_val in (pwd_special, quote_plus(pwd_special), "BearerSecret777", "ProxySecret888"):
                assert secret_val not in serialized_payload
    finally:
        await bw.fetcher.close()
        await app.fetcher.close()
        server.stop()
        await site_runner.cleanup()
        await engine.dispose()

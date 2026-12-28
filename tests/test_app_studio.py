"""Integration tests for Wave 2.5 protocol/crypto engine & Wave 4 App Studio backend."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import types
import zipfile

import aiohttp
from aiohttp import web
from Crypto.Cipher import AES, PKCS1_OAEP, PKCS1_v1_5
from Crypto.PublicKey import RSA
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
import libs.fetcher as fetcher_mod
from libs.apk_workbench import APK_MAX_UNCOMPRESSED, validate_apk_upload
from libs.fetcher import Fetcher
from libs.rolling_session import RollingSessionJar, SigninStatus
from run import _init_database
from web.app import Application
import worker as worker_mod


def _make_apk_bytes(entries: dict[str, bytes], corrupt_magic: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    raw = buf.getvalue()
    if corrupt_magic:
        return b"NOPE" + raw[4:]
    return raw


# ---------------------------------------------------------------------------
# Wave 2.5: Signing Primitives & Protocol Engine
# ---------------------------------------------------------------------------


def test_jinja_signing_primitives_and_roundtrips() -> None:
    f = Fetcher()
    env = f.jinja_env

    # HMAC & timestamp / uuid4 / nonce
    ts = int(env.from_string("{{timestamp_ms()}}").render())
    assert ts > 1_700_000_000_000
    uid = env.from_string("{{uuid4()}}").render()
    assert re.fullmatch(r"[0-9a-f-]{36}", uid)
    tok = env.from_string("{{nonce(20)}}").render()
    assert re.fullmatch(r"[0-9a-f]{20}", tok)

    sig256 = env.from_string("{{hmac_sha256('hello', 'secret')}}").render()
    sig512 = env.from_string("{{hmac_sha512('hello', 'secret')}}").render()
    assert len(sig256) == 64
    assert len(sig512) == 128

    # AES-GCM roundtrip (12-byte nonce + ciphertext + 16-byte tag)
    aes_key = "0123456789abcdef"
    packed_b64 = env.from_string("{{aes_gcm_encrypt('checkin-ok', key, nonce='123456789012', aad='hdr')}}").render(key=aes_key)
    raw = base64.b64decode(packed_b64)
    iv, ct, tag = raw[:12], raw[12:-16], raw[-16:]
    cipher = AES.new(aes_key.encode(), AES.MODE_GCM, nonce=iv)
    cipher.update(b"hdr")
    assert cipher.decrypt_and_verify(ct, tag) == b"checkin-ok"

    # RSA PKCS1_OAEP & PKCS1_v1_5 roundtrip
    priv = RSA.generate(2048)
    pub_pem = priv.publickey().export_key().decode()
    ct_oaep_b64 = env.from_string("{{rsa_encrypt('token-xyz', pub, 'oaep')}}").render(pub=pub_pem)
    assert PKCS1_OAEP.new(priv).decrypt(base64.b64decode(ct_oaep_b64)) == b"token-xyz"

    ct_v15_b64 = env.from_string("{{rsa_encrypt('token-v15', pub)}}").render(pub=pub_pem)
    assert PKCS1_v1_5.new(priv).decrypt(base64.b64decode(ct_v15_b64), None) == b"token-v15"


@pytest.mark.asyncio
async def test_fetcher_graphql_sse_refresh_and_already_signed(monkeypatch) -> None:
    seen = {"auth": [], "gql": []}

    async def handle_graphql(request):
        body = await request.json()
        seen["gql"].append(body)
        return web.Response(
            text=json.dumps({"data": {"claim": {"ok": True, "msg": "今日已签到"}}}, ensure_ascii=False),
            content_type="application/json",
        )

    async def handle_sse(request):
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream; charset=utf-8"})
        await resp.prepare(request)
        await resp.write(b"event: progress\ndata: {\"step\":1}\n\ndata: {\"receipt\":\"sse-ok\"}\n\n")
        await resp.write_eof()
        return resp

    async def handle_checkin(request):
        auth = request.headers.get("Authorization", "")
        seen["auth"].append(auth)
        if auth != "Bearer fresh_token":
            return web.Response(status=401, text='{"error":"token expired"}', content_type="application/json")
        return web.Response(status=200, text='{"code":0,"message":"签到成功"}', content_type="application/json")

    async def handle_refresh(request):
        return web.json_response({"access_token": "fresh_token", "refresh_token": "rt_2"})

    app = web.Application()
    app.router.add_post("/graphql", handle_graphql)
    app.router.add_get("/sse", handle_sse)
    app.router.add_post("/checkin", handle_checkin)
    app.router.add_post("/oauth/refresh", handle_refresh)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    base = f"http://127.0.0.1:{port}"

    monkeypatch.setattr(fetcher_mod, "resolve_blocked_reason", lambda host, **kw: "")
    f = Fetcher()

    try:
        # 1. GraphQL + allow_already_signed idempotency
        gql_res = await f.fetch(
            {
                "request": {
                    "method": "GET",
                    "url": f"{base}/graphql",
                    "headers": [],
                    "cookies": [],
                    "data": "",
                    "graphql": {
                        "operationName": "DailyClaim",
                        "query": "mutation DailyClaim($u: String!) { claim(user: $u) { ok msg } }",
                        "variables": {"u": "{{user_name}}"},
                    },
                },
                "rule": {
                    "success_asserts": [{"re": "signin_done_marker", "from": "content"}],
                    "failed_asserts": [],
                    "extract_variables": [],
                    "allow_already_signed": True,
                },
                "env": {"variables": {"user_name": "alice"}, "session": []},
            }
        )
        assert seen["gql"][0]["operationName"] == "DailyClaim"
        assert seen["gql"][0]["variables"] == {"u": "alice"}
        assert gql_res["status"] == SigninStatus.ALREADY_SIGNED
        assert gql_res["success"] is True

        # 2. SSE streaming extraction
        sse_res = await f.fetch(
            {
                "request": {"method": "GET", "url": f"{base}/sse", "headers": [], "cookies": [], "data": ""},
                "rule": {
                    "success_asserts": [{"re": "sse-ok", "from": "content"}],
                    "failed_asserts": [],
                    "extract_variables": [{"name": "__log__", "re": r'"receipt":"([^"]+)"', "from": "content"}],
                },
                "env": {"variables": {}, "session": []},
            }
        )
        assert sse_res["success"] is True
        assert sse_res["env"]["variables"]["__log__"] == "sse-ok"

        # 3. 401 AUTH_EXPIRED auto-recovery via env["refresh_flow"]
        env_refresh = {
            "variables": {"access_token": "expired_tok"},
            "session": [],
            "refresh_flow": [
                {
                    "request": {"method": "POST", "url": f"{base}/oauth/refresh", "headers": [], "cookies": [], "data": "{}"},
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
                "request": {
                    "method": "POST",
                    "url": f"{base}/checkin",
                    "headers": [{"name": "Authorization", "value": "Bearer {{access_token}}"}],
                    "cookies": [],
                    "data": "{}",
                },
                "rule": {"success_asserts": [{"re": "签到成功", "from": "content"}], "failed_asserts": [], "extract_variables": []},
            }
        ]
        out_env, _ = await f.do_fetch(signin_tpl, env_refresh)
        assert seen["auth"] == ["Bearer expired_tok", "Bearer fresh_token"]
        assert out_env["variables"]["access_token"] == "fresh_token"
        assert out_env["variables"]["refresh_token"] == "rt_2"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_fetcher_websocket_ssrf_block_and_success(monkeypatch) -> None:
    async def ws_handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            await ws.send_str(json.dumps({"echo": msg.data, "ok": True}))
            break
        return ws

    app = web.Application()
    app.router.add_get("/ws", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]

    f = Fetcher()
    try:
        # Unpatched loopback WebSocket must be SSRF-blocked
        blocked_res = await f.fetch(
            {
                "request": {"method": "GET", "url": f"ws://127.0.0.1:{port}/ws", "headers": [], "cookies": [], "data": "ping"},
                "rule": {"success_asserts": [{"re": "200", "from": "status"}], "failed_asserts": [], "extract_variables": []},
                "env": {"variables": {}, "session": []},
            }
        )
        assert blocked_res["success"] is False

        # Positive loopback test with explicit SSRF override in test harness
        monkeypatch.setattr(fetcher_mod, "resolve_blocked_reason", lambda host, **kw: "")
        ok_res = await f.fetch(
            {
                "request": {"method": "GET", "url": f"ws://127.0.0.1:{port}/ws", "headers": [], "cookies": [], "data": "checkin"},
                "rule": {"success_asserts": [{"re": '"echo": "checkin"', "from": "content"}], "failed_asserts": [], "extract_variables": []},
                "env": {"variables": {}, "session": []},
            }
        )
        assert ok_res["success"] is True
        assert ok_res["status"] == SigninStatus.SUCCESS
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_worker_challenge_blocked_halts_cleanly_without_bypass(monkeypatch) -> None:
    import tests.test_worker_do as twd

    db = twd.FakeDB()

    class _ChallengeFetcher:
        async def do_fetch(self, *a, **kw):
            raise RuntimeError("HTTP 403 Cloudflare Turnstile verify you are human")

    monkeypatch.setattr(worker_mod, "Pusher", twd._FakePusher)
    twd._FakePusher.calls = []
    twd._FakePusher.contents = []
    bw = worker_mod.BaseWorker(db=db)
    bw.fetcher = _ChallengeFetcher()
    res = await bw.do(twd.make_task())
    assert res is False
    assert db.task_mod_calls[-1]["disabled"] is True
    assert db.task_mod_calls[-1]["next"] is None
    assert "CHALLENGE_BLOCKED" in twd._FakePusher.contents[-1]


# ---------------------------------------------------------------------------
# Wave 4: APK Security & App Studio HTTP / WebSocket Handlers
# ---------------------------------------------------------------------------


def test_validate_apk_upload_security_checks() -> None:
    good = _make_apk_bytes({"AndroidManifest.xml": b"manifest", "classes.dex": b"dex"})
    meta = validate_apk_upload(good, "demo.apk")
    assert meta["filename"] == "demo.apk"
    assert meta["entry_count"] == 2
    assert len(meta["sha256_short"]) == 12

    with pytest.raises(ValueError, match="AndroidManifest"):
        validate_apk_upload(_make_apk_bytes({"classes.dex": b"dex"}), "nomanifest.apk")
    with pytest.raises(ValueError, match="\\.apk"):
        validate_apk_upload(good, "demo.exe")
    with pytest.raises(ValueError, match="魔数"):
        validate_apk_upload(_make_apk_bytes({"AndroidManifest.xml": b"x"}, corrupt_magic=True), "demo.apk")
    with pytest.raises(ValueError, match="路径穿越"):
        validate_apk_upload(_make_apk_bytes({"../../etc/passwd": b"bad"}), "demo.apk")

    class _FakeZipInfo:
        def __init__(self, filename, file_size):
            self.filename = filename
            self.file_size = file_size

    class _FakeZip:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def infolist(self):
            return [_FakeZipInfo("big.bin", APK_MAX_UNCOMPRESSED + 1)]

    orig_zf = zipfile.ZipFile
    try:
        zipfile.ZipFile = _FakeZip  # type: ignore[misc]
        with pytest.raises(ValueError, match="异常"):
            validate_apk_upload(good, "bomb.apk")
    finally:
        zipfile.ZipFile = orig_zf  # type: ignore[misc]


@pytest.mark.asyncio
async def test_app_studio_routes_csp_ws_ssrf_and_synthesize(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "studio_test.db"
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
    await db.user.add("studio@example.com", "studio-pass-123", "127.0.0.1")
    user = await db.user.get(email="studio@example.com", fields=("id",))
    cookie_val = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": user["id"]})).decode()

    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    ws_base = f"ws://127.0.0.1:{sockets[0].getsockname()[1]}"

    try:
        async with aiohttp.ClientSession() as client:
            # 1. Auth gate
            anon = await client.get(f"{base}/app-studio/", allow_redirects=False)
            assert anon.status in (302, 401, 403)

        async with aiohttp.ClientSession(cookies={"user": cookie_val}) as authed:
            # 2. Strict CSP page render & zero inline violations
            page = await authed.get(f"{base}/app-studio/")
            assert page.status == 200
            csp = page.headers.get("Content-Security-Policy", "")
            assert "default-src 'self'" in csp
            assert "script-src 'self'" in csp
            assert "style-src 'self'" in csp
            assert "'unsafe-inline'" not in csp
            html = await page.text()
            assert "onclick=" not in html
            assert ' style="' not in html
            assert "Frida" not in html
            assert "Unpin" not in html

            mime = "application/x-www-form-urlencoded"
            receipt = '{"message":"签到成功"}'
            entry = {
                "request": {
                    "method": "POST", "url": "https://example.com/checkin",
                    "postData": {"mimeType": mime, "params": [
                        {"name": "area", "value": "a b"}, {"name": "area", "value": "&"},
                    ]},
                },
                "response": {"status": 200, "content": {
                    "mimeType": "application/json", "encoding": "base64",
                    "text": base64.b64encode(receipt.encode()).decode(),
                }},
            }
            imported = await authed.post(f"{base}/app-studio/session", json={
                "mode": "har", "har": {"log": {"entries": [entry]}},
            })
            assert imported.status == 200
            session = await imported.json()
            assert json.loads(session["entries"][0]["response_body"]) == json.loads(receipt)
            built = await authed.post(f"{base}/app-studio/session/{session['session']}/synthesize", json={})
            assert built.status == 200
            draft = await built.json()
            request = draft["task_tpl"][0]["request"]
            assert request["data"] == "area=a+b&area=%26"
            assert request["headers"] == [{"name": "Content-Type", "value": mime}]
            assert draft["har"]["log"]["entries"][0]["request"]["postData"]["mimeType"] == mime

            # 3. Demo session creation + WS live broadcast
            sess_res = await authed.post(f"{base}/app-studio/session", json={"mode": "demo"})
            assert sess_res.status == 200
            sess_data = await sess_res.json()
            sid = sess_data["session"]
            assert len(sess_data["entries"]) >= 3

            async with authed.ws_connect(f"{ws_base}/app-studio/session/{sid}/ws") as ws:
                snap = json.loads(await ws.receive_str())
                assert snap["type"] == "snapshot"

                # SSRF guard blocks metadata ingress cleanly with 403
                ssrf = await authed.post(
                    f"{base}/app-studio/session/{sid}/action",
                    json={"action": "ingest_flow", "flow": {"url": "http://169.254.169.254/latest/meta-data/"}},
                )
                assert ssrf.status == 403

                tap = await authed.post(f"{base}/app-studio/session/{sid}/action", json={"action": "tap_graphql"})
                assert tap.status == 200
                pushed = json.loads(await ws.receive_str())
                assert pushed["type"] == "flow"
                assert pushed["data"]["kind"] == "GraphQL"

            # 4. Synthesize template
            synth = await authed.post(
                f"{base}/app-studio/session/{sid}/synthesize",
                json={"sitename": "Demo Studio Checkin"},
            )
            assert synth.status == 200
            synth_data = await synth.json()
            assert synth_data["ok"] is True
            assert len(synth_data["tpl"]) >= 1
            assert synth_data["har"]["log"]["entries"]

            # A valid ZIP or even a reported healthy heartbeat cannot fake an installed app.
            import time
            import libs.apk_device as device
            monkeypatch.delenv('QD_APK_ADB_SERIAL', raising=False)
            monkeypatch.setattr(device, '_device', None)
            heartbeat = tmp_path / 'status.json'
            heartbeat.write_text(json.dumps({'checked_at': time.time(), 'android_booted': True,
                                              'egress_ready': True, 'proxy_ready': True}), encoding='utf-8')
            monkeypatch.setenv('QD_APK_SANDBOX_STATUS_FILE', str(heartbeat))
            upload = f'{base}/app-studio/apk?filename=debug.apk'
            headers = {'Content-Type': 'application/octet-stream', 'X-QD-Studio': '1'}
            apk = _make_apk_bytes({'AndroidManifest.xml': b'<manifest/>'})
            await db.user.mod(user['id'], role='user', status='Enable')
            denied = await authed.post(upload, headers=headers, data=apk)
            assert denied.status == 403
            await db.user.mod(user['id'], role='admin', status='Enable')
            cross = await authed.post(upload, headers={**headers, 'Origin': 'https://other.invalid'}, data=apk)
            assert cross.status == 403
            invalid = await authed.post(upload, headers=headers, data=b'not an android package')
            assert invalid.status == 400
            assert (await invalid.json())['code'] == 'apk_preflight_failed'
            offline = await authed.post(upload, headers=headers, data=apk)
            result = await offline.json()
            assert offline.status == 503 and result['code'] == 'sandbox_offline'
            assert result['entries'] == [] and 'session' not in result
            assert not any(s.mode == 'apk_sandbox' for s in app.app_studio_manager.sessions.values())
    finally:
        await app.fetcher.close()
        server.stop()
        await engine.dispose()

"""Opt-in browser/device acceptance: QD_STUDIO_LIVE_APK is the dedicated offline button fixture.

The fixture's single full-screen button changes to CHECKED IN. The operator must
pin its hash and configure an independently isolated Android emulator in advance.
Never uses a personal device or a live QD account.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
from pathlib import Path

import pytest


@pytest.mark.skipif(
    not os.getenv("QD_STUDIO_LIVE_APK"), reason="requires a dedicated Android test VM and signed fixture"
)
@pytest.mark.parametrize("preset", [False, True])
async def test_installed_app_button_save_replay_and_uninstall(tmp_path, monkeypatch, preset):
    from playwright.async_api import async_playwright, expect
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_scoped_session,
        create_async_engine,
    )
    from sqlalchemy.orm import sessionmaker
    from tornado.httpserver import HTTPServer
    from tornado.netutil import bind_sockets

    import config
    from db import basedb
    from libs.apk_device import get_device
    from libs.apk_presets import CATALOG
    from run import _init_database
    from web.app import Application
    from worker import BaseWorker

    apk = Path(os.environ["QD_STUDIO_LIVE_APK"])
    with apk.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == os.environ["QD_APK_ALLOWED_SHA256"]
    pkg = "org.qdtoday.studiofixture"
    if preset:
        monkeypatch.setitem(
            CATALOG,
            pkg,
            {
                "name": "Offline fixture",
                "steps": [{"label": "签到", "text": "RUN CHECKIN"}],
                "receipts": ["CHECKED IN"],
            },
        )

    async def installed():
        import subprocess

        args = [
            os.environ.get("QD_APK_ADB", "adb"),
            "-s",
            os.environ["QD_APK_ADB_SERIAL"],
            "shell",
            "cmd",
            "package",
            "list",
            "packages",
            "--user",
            "0",
            pkg,
        ]
        output = await asyncio.to_thread(subprocess.check_output, args, timeout=45)
        return ("package:" + pkg) in output.decode().splitlines()

    assert not await installed(), "the fixture must not be preinstalled"
    monkeypatch.setenv("QD_APK_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    path = tmp_path / "studio.db"
    monkeypatch.setattr(config.sqlite3, "path", str(path))
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(basedb, "engine", engine)
    monkeypatch.setattr(
        basedb,
        "async_session",
        async_scoped_session(
            sessionmaker(engine, class_=AsyncSession, expire_on_commit=False), scopefunc=asyncio.current_task
        ),
    )  # type: ignore[arg-type]
    db = await _init_database(logging.getLogger(__name__))
    account, pwd = "android-smoke@example.invalid", secrets.token_urlsafe(20)
    await db.user.add(account, pwd, "127.0.0.1")
    user = await db.user.get(email=account, fields=("id",))
    assert isinstance(user, dict)
    uid = user["id"]
    await db.user.mod(uid, role="admin", status="Enable")
    app = Application(db)
    server = HTTPServer(app)  # Leave Tornado's normal max_body_size in place.
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = "http://127.0.0.1:" + str(sockets[0].getsockname()[1])
    sid = None
    worker = BaseWorker(db)
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            async with browser:
                page = await browser.new_page(viewport={"width": 1440, "height": 960})
                page.set_default_timeout(90000)
                await page.goto(base + "/app-studio/")
                await page.locator("#email").fill(account)
                await page.locator("#password").fill(pwd)
                await page.locator('button[formaction^="/login"]').click()
                await page.wait_for_url("**/my/")
                await page.goto(base + "/app-studio/")
                # Verify the browser submits every captured auth stage to /har/save.
                entries = [
                    {
                        "request": {
                            "method": "POST",
                            "url": "https://example.org" + route,
                            "headers": [],
                            "postData": {"mimeType": "application/json", "text": json.dumps(data)},
                        },
                        "response": {
                            "status": 200,
                            "headers": [],
                            "content": {"mimeType": "application/json", "text": "{}"},
                        },
                    }
                    for route, data in [
                        ("/auth/login", {"username": "tester", "password": "fixture"}),
                        ("/oauth/token", {"grant_type": "refresh_token"}),
                        ("/daily/checkin", {}),
                    ]
                ]
                await page.locator("#as-apk-input").set_input_files(
                    {
                        "name": "stages.har",
                        "mimeType": "application/json",
                        "buffer": json.dumps({"log": {"entries": entries}}).encode(),
                    }
                )
                await expect(page.locator(".as-flow-row")).to_have_count(3)
                for checkbox in await page.locator(".as-flow-check").all():
                    await checkbox.check()
                await page.locator("#as-synthesize-btn").click()
                await expect(page.locator("#as-trial-status")).to_have_text("已合成模板")
                async with page.expect_response(lambda r: r.url.endswith("/har/save")) as har_saved:
                    await page.locator("#as-save-btn").click()
                har_id = (await (await har_saved.value).json())["id"]
                saved_row = await db.tpl.get(har_id, fields=("tpl",))
                assert isinstance(saved_row, dict)
                stages = await db.user.decrypt(uid, saved_row["tpl"])
                assert isinstance(stages, list)
                assert sorted(s["auth_stage"] for s in stages) == ["refresh", "relogin", "signin"]
                first_frame = asyncio.get_running_loop().create_future()

                def capture_initial_frame(res):
                    if res.url.endswith("/frame") and not first_frame.done():
                        first_frame.set_result(res)

                page.on("response", capture_initial_frame)
                print("LIVE: browser HAR save persisted all three stages")
                async with page.expect_file_chooser() as chooser:
                    await page.locator("#as-upload-trigger").click()
                async with page.expect_response(lambda r: "/app-studio/apk?" in r.url, timeout=300000) as upload:
                    await (await chooser.value).set_files(str(apk))
                response = await upload.value
                # DevTools can evict the network entry for a 100+ MiB POST; the page,
                # the foreground app and the server lease are the actual user-visible signals.
                if response.status != 200:
                    await expect(page.locator("#as-trial-box.is-fail")).to_be_visible()
                    pytest.fail(f'upload HTTP {response.status}: {await page.locator("#as-trial-log").inner_text()}')
                await expect(page.locator("#as-trial-status")).to_have_text("设备已启动")
                leases = [
                    s
                    for s in getattr(app, "app_studio_manager").sessions.values()
                    if s.mode == "apk_sandbox" and s.owner == uid
                ]
                assert len(leases) == 1
                live = leases[0]
                sid = live.id
                assert live.meta["package"] == pkg and not live.entries and await installed()
                first = await asyncio.wait_for(first_frame, timeout=90)
                assert first.status == 200 and first.headers.get("content-type") == "image/png", first.status
                await expect(page.locator('#as-device-frame[src^="blob:"]')).to_be_visible(timeout=30000)
                await expect(page.locator("#as-device-frame")).not_to_have_js_property("naturalWidth", 0, timeout=30000)
                assert await page.locator("#as-phone-canvas").is_hidden()
                print("LIVE: uploaded", apk.stat().st_size, "bytes; foreground", live.meta["activity"])
                toggle = page.locator("#as-rec-btn")
                await toggle.click()
                await expect(toggle).to_have_attribute("aria-pressed", "false")
                async with page.expect_response(lambda r: r.url.endswith("/action")) as paused:
                    await page.locator("#as-device-frame").click()
                assert (await paused.value).status == 409 and not live.ui_actions
                await toggle.click()
                await expect(toggle).to_have_attribute("aria-pressed", "true")
                if preset:
                    async with page.expect_response(lambda r: r.url.endswith("/save-macro")) as saved:
                        await page.locator("#as-presets button:visible").click()
                else:
                    async with page.expect_response(lambda r: r.url.endswith("/action")) as action:
                        await page.locator("#as-device-frame").click()
                    result = await action.value
                    action_body = await result.json()
                    assert result.status == 200 and action_body.get("macro_count") == 1, action_body
                    print("LIVE: device action accepted and recorded")
                    await page.locator("#as-receipt-text").fill("NOT A RECEIPT")
                    async with page.expect_response(lambda r: r.url.endswith("/save-macro")) as negative:
                        await page.locator("#as-save-macro-btn").click()
                    assert (await negative.value).status == 400
                    await page.locator("#as-receipt-text").fill("CHECKED IN")
                    async with page.expect_response(lambda r: r.url.endswith("/save-macro")) as saved:
                        await page.locator("#as-save-macro-btn").click()
                response = await saved.value
                body = await response.json()
                assert response.status == 200, body
                await expect(page.locator("#as-trial-status")).to_have_text("SAVED")
                if preset:
                    stored = await db.tpl.get(body["id"], fields=("tpl",))
                    macro = await db.user.decrypt(uid, stored["tpl"])
                    assert macro["device_apk"]["preset"] == pkg
                    assert macro["device_apk"]["expected_text"] == "CHECKED IN"
                await page.locator("#as-close-device").click()
                await expect(page.locator("#as-close-device")).to_be_hidden(timeout=120000)
                assert not await installed()
                print("LIVE: recording device released; starting Worker replay")
                sid = None
        tid = await db.task.add(body["id"], uid, await db.user.encrypt(uid, {}))
        await db.task.mod(tid, pushsw='{"pushen":false}', retry_count=0)
        assert await worker.do(await db.task.get(tid))
        row = await db.task.get(tid)
        assert isinstance(row, dict)
        runtime = await db.user.decrypt(uid, row["env"])
        assert row["success_count"] == 1 and len(runtime["__screenshot_sha256__"]) == 64
        assert not await installed()
        print(
            "LIVE: tapped, confirmed CHECKED IN; Worker replayed on fresh install; package removed after both sessions"
        )
    finally:
        if sid:
            await get_device().close(sid)
        await worker.fetcher.close()
        await app.fetcher.close()
        server.stop()
        await server.close_all_connections()
        await engine.dispose()

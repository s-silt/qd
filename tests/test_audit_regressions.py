import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from db.db_converter import DBconverter
from libs import apk_artifacts, apk_device, subscription_http
from libs.signin_har import _field_template
from libs.worker_notifications import WorkerNotifications
from run import _init_database
from tests.signin_fixtures import offline_fetcher, steps
from tests.test_chaos_resilience import isolated_sqlite_db  # noqa: F401
from web.handlers import subscribe


async def test_partial_repository_failure_can_retry(isolated_sqlite_db, monkeypatch):  # noqa: F811
    db = await _init_database(logging.getLogger(__name__))
    await DBconverter().convert_new_type(db)
    monkeypatch.setattr(subscribe, "proxies", [])
    index = {"har": {"demo": {"name": "demo", "filename": "demo.har", "version": "1", "content": "[]"}}}
    failed = True

    async def history(request):
        if failed and request.match_info["repo"] == "second":
            raise web.HTTPServiceUnavailable()
        return web.json_response(index)

    app = web.Application()
    app.router.add_get("/{repo}/tpls_history.json", history)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()

    # Allow only this test's local HTTP fixture in place of public DNS.
    async def local_base(url, timeout):
        assert url.raw_host == "127.0.0.1" and url.port == runner.addresses[0][1]
        return url

    monkeypatch.setattr(subscription_http, "_public_base", local_base)
    handler = object.__new__(subscribe.SubscribeUpdatingHandler)
    handler.application = SimpleNamespace(db=db)
    handler.close_all = AsyncMock()
    handler.send_global_message = AsyncMock()
    repos = [
        dict(
            reponame=name, repourl=f"http://127.0.0.1:{runner.addresses[0][1]}/{name}", repobranch="main", repoacc=False
        )
        for name in ("first", "second")
    ]
    try:
        await db.site.mod(1, repos=json.dumps({"lastupdate": 0, "repos": repos}))
        await handler.update("1")
        assert handler.close_all.await_args.args[0] == 4001
        assert json.loads((await db.site.get(1))["repos"])["lastupdate"] == 0
        assert len(await db.pubtpl.list()) == 1
        failed = False
        await handler.update("1")
        assert handler.close_all.await_args.args[0] == 1000
        assert json.loads((await db.site.get(1))["repos"])["lastupdate"] > 0
        assert len(await db.pubtpl.list()) == 2
        await db.pubtpl.clear(reponame="second")
        assert [row["reponame"] for row in await db.pubtpl.list()] == ["first"]
    finally:
        await runner.cleanup()
        await isolated_sqlite_db.dispose()


@pytest.mark.parametrize("slot", ["query", "form"])
def test_distinct_field_placeholders(slot):
    fields = [("item", "a"), ("item", "b"), ("ITEM", "c"), ("item_2", "d")]
    text = _field_template(slot, fields, {})
    assert [pair.split("=")[1] for pair in text.split("&")] == [
        "{{" + slot + "_" + name + "|urlencode}}" for name in ("item", "item_3", "item_4", "item_2")
    ]


@pytest.mark.parametrize("page", ["var formhash = 'abc123';", "<input name='formhash' value='abc123'>"])
async def test_enshan_formhash(monkeypatch, page):
    seen = []
    replies = [page, {"success": True, "message": "签到成功"}]
    env = {"variables": {"cookie": "session=offline"}, "session": []}
    await offline_fetcher(monkeypatch, replies, seen).do_fetch(steps("right-enshan"), env, proxies=[])
    assert seen[1].body == b"formhash=abc123"


async def test_webhook_only_batch():
    worker = WorkerNotifications()
    worker.db = AsyncMock()
    worker.db.task.list.return_value = [dict(id=1, tplid=1, pushsw='{"pushen":true}', disabled=0, note="")]
    worker.db.tasklog.list.return_value = [dict(taskid=1, ctime=99, msg="ok")]
    worker.db.tpl.list.return_value = [dict(id=1, sitename="test")]
    tool = AsyncMock()
    await worker._push_batch_for_user({"id": 1}, {"time": 100, "sw": True}, tool, None)
    assert tool.pusher.await_args.args[2] & 0x1000


async def test_emulator_replay_spacing(monkeypatch, tmp_path):
    pin = "a" * 64
    monkeypatch.setenv("QD_APK_ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setenv("QD_APK_ALLOWED_SHA256", pin)
    (tmp_path / f"{pin}.apk").touch()
    device = AsyncMock()
    device.confirm.side_effect = [False, True]
    device.frame.return_value = b"frame"
    monkeypatch.setattr(apk_device, "get_device", lambda: device)
    sleep = AsyncMock()
    monkeypatch.setattr(apk_artifacts, "asyncio", SimpleNamespace(sleep=sleep))
    macro = {
        "device_apk": dict(sha256=pin, bundle_kind="apk", expected_text="完成"),
        "steps": [dict(type="tap", nx=0.5, ny=0.4, ts=ts) for ts in (100, 102)],
    }
    await apk_artifacts.replay_approved_package(macro, {})
    sleep.assert_awaited_once_with(2)
    assert device.action.await_count == 2


async def test_transport_cancellation_during_retry(monkeypatch):
    from tornado.httpclient import HTTPError

    from libs import fetcher

    client = fetcher.Fetcher()
    monkeypatch.setattr(fetcher, "pycurl", object())
    monkeypatch.setattr(fetcher.config, "allow_retry", True)
    error = HTTPError(599)
    error.errno = 61
    fetch = AsyncMock(side_effect=[error, asyncio.CancelledError()])
    monkeypatch.setattr(client.client, "fetch", fetch)
    obj = {
        "request": dict(method="GET", url="https://example.org/", headers=[], cookies=[]),
        "rule": {},
        "env": {"variables": {}, "session": []},
    }
    with pytest.raises(asyncio.CancelledError):
        await client.build_response(obj)


async def test_market_selection_and_clear_beyond_1000(isolated_sqlite_db):  # noqa: F811
    db = await _init_database(logging.getLogger(__name__))
    await DBconverter().convert_new_type(db)
    try:
        async with db.transaction() as session:
            for number in range(1001):
                await db.pubtpl.add(
                    dict(name=str(number), filename=str(number), reponame="demo", version="9"), sql_session=session
                )
            await db.pubtpl.add(dict(name="renamed", filename="0", reponame="demo", version="10"), sql_session=session)
        rows = await db.pubtpl.latest(fields=("name",))
        assert len(rows) == 1001
        assert {row["name"] for row in rows if row["filename"] == "0"} == {"renamed"}
        assert await db.pubtpl.clear() == 1002
        assert not await db.pubtpl.list()
    finally:
        await isolated_sqlite_db.dispose()

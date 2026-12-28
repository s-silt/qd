"""Wave 5 Gate 5 Chaos & Resilience tests: malicious upstreams, offline sidecars, and graceful shutdown."""

from __future__ import annotations

import asyncio
import base64
import gzip
import html
import json
import logging
import pathlib
import re
import sqlite3
import time
import tracemalloc
from contextlib import asynccontextmanager, closing

import aiohttp
from aiohttp import web
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session, create_async_engine
from sqlalchemy.orm import sessionmaker
from tornado import httpclient
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.web import create_signed_value
import umsgpack

import config
import db.basedb as basedb
from db.db_converter import DBconverter
import libs.fetcher as fetcher_mod
from run import _init_database, graceful_shutdown
from web.app import Application
import worker as worker_mod


@pytest.fixture
def isolated_sqlite_db(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "chaos.db"
    monkeypatch.setattr(config.sqlite3, "path", str(db_file))
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", connect_args={"timeout": 15})
    monkeypatch.setattr(basedb, "engine", engine)
    monkeypatch.setattr(
        basedb,
        "async_session",
        async_scoped_session(
            sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
            scopefunc=asyncio.current_task,
        ),
    )
    return engine


@pytest.mark.asyncio
async def test_subscription_import_save_update_and_trial(isolated_sqlite_db, monkeypatch):
    database = await _init_database(logging.getLogger(__name__))
    await DBconverter().convert_new_type(database)
    await database.user.add("market@example.com", "market-test-pass", "127.0.0.1")
    uid = (await database.user.get(email="market@example.com", fields=("id",)))["id"]
    steps = [{
        "comment": "签到",
        "request": {"url": "https://example.test/checkin", "method": "GET", "headers": [], "cookies": []},
        "rule": {"success_asserts": [{"re": "{{expected}}", "from": "content"}]},
    }]
    row = await database.pubtpl.add(dict(
        name="签到", filename="签到.har", reponame="default",
        content=base64.b64encode(json.dumps(steps).encode()).decode(),
    ))
    await database.site.mod(1, repos=json.dumps({"lastupdate": time.time(), "repos": []}))
    app = Application(database)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    cookie = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": uid, "role": "user"})).decode()
    source = {"reponame": "default", "name": "签到.har"}
    try:
        async with aiohttp.ClientSession(cookies={"user": cookie}) as client:
            market = await client.get(f"{base}/subscribe/{uid}/")
            assert market.status == 200
            link = re.search(r'href="(/har/edit[?][^"]+)"', await market.text())
            assert link
            editor = base + html.unescape(link[1])
            page = await client.get(editor)
            assert 'data-source-name="签到.har"' in await page.text()
            response = await client.post(editor, json={})
            assert response.status == 200
            draft = await response.json()
            assert draft["har"]["log"]["entries"][0]["comment"] == "签到"
            assert draft["env"] == {"expected": ""}
            draft["setting"]["sitename"] = "自定义"
            saved = await client.post(base + "/har/save", params=source, json={**draft, "tpl": steps})
            tid = (await saved.json())["id"]
            form = await client.get(base + "/task/new", params={"tplid": tid})
            assert 'name="expected"' in await form.text()

            async def failed(*args, **kwargs):
                raise ValueError("未匹配到签到成功")

            monkeypatch.setattr(app.fetcher, "do_fetch", failed)
            trial = await client.post(base + "/tpl/run", data={"_binux_tplid": str(tid), "env": "{}"})
            assert trial.headers["X-QD-Result"] == "failed"
            assert "未匹配到签到成功" in await trial.text()
            steps[0]["comment"] = "新版"
            await database.pubtpl.mod(row, content=json.dumps(steps))
            url = f"{base}/tpl/{tid}/edit"
            params = {"tplurl": "签到.har|default"}
            refreshed = await (await client.post(url, params=params, json={})).json()
            assert refreshed["har"]["log"]["entries"][0]["comment"] == "新版"
            assert refreshed["setting"]["sitename"] == "自定义"
            original = await (await client.post(url, json={})).json()
            assert original["har"]["log"]["entries"][0]["comment"] == "签到"
            await database.pubtpl.mod(row, content="broken!")
            assert (await client.post(url, params=params, json={})).status == 422
    finally:
        await app.fetcher.close()
        server.stop()
        await isolated_sqlite_db.dispose()


@pytest.mark.asyncio
async def test_write_batcher_rollback_retry_with_concurrent_enqueue(isolated_sqlite_db, monkeypatch):
    database = await _init_database(logging.getLogger(__name__))
    batcher = database.batcher
    batcher.flush_delay = 30.0
    tpl = await database.tpl.add(1, b"", b"", "", b"")
    tid = await database.task.add(tpl, 1, b"")
    fields = ("success_count", "failed_count")
    assert await database.tpl.get(tpl, fields=fields) == dict(success_count=0, failed_count=0)

    at_commit, release = asyncio.Event(), asyncio.Event()
    fail_once = True
    transaction = database.transaction

    @asynccontextmanager
    async def fail_first_commit():
        nonlocal fail_once
        async with transaction() as session:
            yield session
            if fail_once:
                fail_once = False
                at_commit.set()
                await release.wait()
                raise RuntimeError("forced transaction rollback")

    monkeypatch.setattr(database, "transaction", fail_first_commit)
    try:
        batcher.enqueue_post_execution(tid, {"next": 100}, True, "first", tpl)
        waiting = asyncio.create_task(batcher.flush())
        await asyncio.wait_for(at_commit.wait(), 5)
        cancelled_waiter = asyncio.create_task(batcher.flush())
        await asyncio.sleep(0)
        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter
        batcher.enqueue_post_execution(tid, {"next": 200}, False, "second", tpl)
        release.set()
        with pytest.raises(RuntimeError, match="forced transaction rollback"):
            await waiting
        assert batcher.pending_next == {tid: 200}
        assert await database.tpl.get(tpl, fields=fields) == dict(success_count=0, failed_count=0)
        with closing(sqlite3.connect(config.sqlite3.path)) as reader:
            assert reader.execute("SELECT count(*) FROM tasklog WHERE taskid=?", (tid,)).fetchone() == (0,)
            await asyncio.gather(batcher.flush(), batcher.flush())
            assert reader.execute("SELECT msg FROM tasklog WHERE taskid=? ORDER BY id", (tid,)).fetchall() == [
                ("first",), ("second",)
            ]
            assert reader.execute("SELECT next FROM task WHERE id=?", (tid,)).fetchone() == (200,)
            assert reader.execute("SELECT success_count, failed_count FROM tpl WHERE id=?", (tpl,)).fetchone() == (1, 1)
        assert not batcher.pending_next
        assert await database.tpl.get(tpl, fields=fields) == dict(success_count=1, failed_count=1)
    finally:
        release.set()
        await batcher.flush()
        await isolated_sqlite_db.dispose()


@pytest.mark.asyncio
async def test_log_cleanup_beyond_display_limit_and_task_rollback(isolated_sqlite_db):
    database = await _init_database(logging.getLogger(__name__))
    try:
        tpl = await database.tpl.add(1, b"", b"", "", b"")
        tid = await database.task.add(tpl, 1, b"")
        other = await database.task.add(tpl, 1, b"")
        with closing(sqlite3.connect(config.sqlite3.path)) as reader:
            reader.executemany(
                "INSERT INTO tasklog (taskid, success, ctime) VALUES (?, ?, ?)",
                [(tid, 0, 100)] * 1001 + [(tid, 1, 99), (tid, 1, 101), (other, 0, 99)],
            )
            reader.commit()
            assert await database.tasklog.delete_for_task(tid, before=100) == 1
            assert await database.tasklog.delete_for_task(tid, success=0) == 1001
            with pytest.raises(RuntimeError, match="rollback"):
                async with database.transaction() as session:
                    await database.task.delete(tid, sql_session=session)
                    raise RuntimeError("rollback")
            assert await database.task.get(tid, fields=("id",)) == {"id": tid}
            assert await database.tasklog.list(taskid=tid, fields=("ctime",)) == [{"ctime": 101}]
            assert await database.task.delete(tid) == 1
            assert reader.execute("SELECT taskid FROM tasklog").fetchall() == [(other,)]
    finally:
        await isolated_sqlite_db.dispose()


@pytest.mark.asyncio
async def test_batched_log_cleanup_uses_each_tasks_cutoff(isolated_sqlite_db):
    database = await _init_database(logging.getLogger(__name__))
    try:
        tpl = await database.tpl.add(1, b"", b"", "", b"")
        older = await database.task.add(tpl, 1, b"")
        newer = await database.task.add(tpl, 1, b"")
        with closing(sqlite3.connect(config.sqlite3.path)) as reader:
            reader.executemany(
                "INSERT INTO tasklog (taskid, success, msg, ctime) VALUES (?, 1, 'old', 150)",
                [(older,), (newer,)],
            )
            reader.commit()
            for tid, cutoff in ((older, 100), (newer, 200)):
                database.batcher.enqueue_post_execution(tid, {"next": 500}, True, "new", clear_before_ts=cutoff)
            await database.flush()
            assert reader.execute("SELECT taskid FROM tasklog WHERE msg='old'").fetchall() == [(older,)]
    finally:
        await isolated_sqlite_db.dispose()


@pytest.mark.asyncio
async def test_chaos_malicious_upstreams_decompression_bomb_slowloris_bad_charset(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_ssrf = fetcher_mod.resolve_blocked_reason
    monkeypatch.setattr(
        fetcher_mod,
        "resolve_blocked_reason",
        lambda host, public_only=False: "" if host == "127.0.0.1" else orig_ssrf(host, public_only=public_only),
    )

    bomb_gz = gzip.compress(b"A" * (16 * 1024 * 1024), compresslevel=9)

    async def handle_raw_bomb(request):
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/plain"})
        await resp.prepare(request)
        chunk = b"X" * (256 * 1024)
        for _ in range(200):  # 50MB stream
            try:
                await resp.write(chunk)
            except Exception:
                break
        return resp

    async def handle_gzip_bomb(_request):
        # Compressed wire size < 30KB (< 1MB limit), expands to 16MB in memory if unguarded
        return web.Response(
            body=bomb_gz,
            headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        )

    async def handle_corrupt_gzip(_request):
        return web.Response(
            body=b"\x1f\x8b\x08\x00\xde\xad\xbe\xefcorrupted_gzip_payload",
            headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        )

    async def handle_slowloris(request):
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/plain"})
        await resp.prepare(request)
        try:
            await resp.write(b"hi")
            await asyncio.sleep(5.0)
        except Exception:
            pass
        return resp

    async def handle_bad_charset(_request):
        return web.Response(
            body=b"\xff\xfe\x80\x81\x99status=ok_decoded\xfe\xff",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    mock_app = web.Application()
    mock_app.router.add_get("/raw-bomb", handle_raw_bomb)
    mock_app.router.add_get("/gzip-bomb", handle_gzip_bomb)
    mock_app.router.add_get("/corrupt-gzip", handle_corrupt_gzip)
    mock_app.router.add_get("/slowloris", handle_slowloris)
    mock_app.router.add_get("/bad-charset", handle_bad_charset)

    runner = web.AppRunner(mock_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]

    f = fetcher_mod.Fetcher(download_size_limit=512 * 1024)

    def _tpl(path: str, timeout: float = 5.0):
        return (
            [
                {
                    "request": {"method": "GET", "url": f"http://127.0.0.1:{port}{path}", "headers": [], "cookies": []},
                    "rule": {"success_asserts": [{"re": "status=ok_decoded", "from": "content"}], "failed_asserts": [], "extract_variables": []},
                }
            ],
            {"variables": {"_request_timeout": timeout, "_connect_timeout": timeout}, "session": []},
        )

    try:
        def _req(path: str, timeout: float = 5.0) -> httpclient.HTTPRequest:
            return httpclient.HTTPRequest(
                url=f"http://127.0.0.1:{port}{path}",
                method="GET",
                connect_timeout=timeout,
                request_timeout=timeout,
                allow_ipv6=False,
            )

        # 1. Raw 50MB chunked bomb halted without OOM
        with pytest.raises(httpclient.HTTPError) as exc1:
            await f._fetch_aiohttp(_req("/raw-bomb"))
        assert exc1.value.code == 599
        tpl, env = _tpl("/raw-bomb")
        with pytest.raises(Exception):
            await f.do_fetch(tpl, env)

        # 2. Gzip bomb (<30KB wire, 16MB expanded) halted cleanly at <= 512KB + 64KB chunk
        tracemalloc.start()
        try:
            with pytest.raises(httpclient.HTTPError) as exc2:
                await f._fetch_aiohttp(_req("/gzip-bomb"))
            assert exc2.value.code == 599
            _, peak_bytes = tracemalloc.get_traced_memory()
            assert peak_bytes < 8 * 1024 * 1024
        finally:
            tracemalloc.stop()

        # 3. Corrupted gzip fails cleanly with HTTPError 599
        with pytest.raises(httpclient.HTTPError) as exc3:
            await f._fetch_aiohttp(_req("/corrupt-gzip"))
        assert exc3.value.code == 599
        tpl, env = _tpl("/corrupt-gzip")
        with pytest.raises(Exception):
            await f.do_fetch(tpl, env)

        # 4. Infinite Slowloris stream aborts cleanly within short request timeout
        with pytest.raises(httpclient.HTTPError) as exc4:
            await f._fetch_aiohttp(_req("/slowloris", timeout=0.35))
        assert exc4.value.code == 599

        # 5. Invalid byte sequence with lying UTF-8 charset decodes safely and matches content assertion
        tpl, env = _tpl("/bad-charset")
        out_env, _ = await f.do_fetch(tpl, env)
        assert out_env is not None
    finally:
        await f.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_chaos_sidecar_offline_isolation_and_graceful_shutdown(
    isolated_sqlite_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_ssrf = fetcher_mod.resolve_blocked_reason
    monkeypatch.setattr(
        fetcher_mod,
        "resolve_blocked_reason",
        lambda host, public_only=False: "" if host == "127.0.0.1" else orig_ssrf(host, public_only=public_only),
    )
    monkeypatch.setenv("QD_APK_SANDBOX_RPC", "http://127.0.0.1:1/rpc")
    monkeypatch.setenv("QD_APK_SANDBOX_ALLOW_LOCAL", "1")
    monkeypatch.setattr(config, "ai_workbench_browser", False)

    # Local healthy upstream for pure-protocol tasks
    async def ok_checkin(_req):
        return web.json_response({"ok": True, "msg": "pure_ok"})

    mock_app = web.Application()
    mock_app.router.add_get("/pure", ok_checkin)
    runner = web.AppRunner(mock_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    http_port = runner.addresses[0][1]

    database = await _init_database(logging.getLogger(__name__))
    await DBconverter().convert_new_type(database)
    await database.user.add("chaos@example.com", "chaos-pass-123", "127.0.0.1")
    user = await database.user.get(email="chaos@example.com", fields=("id",))
    uid = user["id"]

    # Create 1 offline sidecar macro template + 1 pure-protocol HTTP template
    macro_doc = {"kind": "apk_ui_macro", "version": 1, "steps": [{"type": "tap", "nx": 0.5, "ny": 0.5}]}
    macro_tpl_id = await database.tpl.add(uid, b"", await database.user.encrypt(uid, macro_doc), "[]", init_env="{}")
    macro_task_id = await database.task.add(macro_tpl_id, uid, await database.user.encrypt(uid, {}))

    pure_rules = [
        {
            "request": {"method": "GET", "url": f"http://127.0.0.1:{http_port}/pure", "headers": [], "cookies": []},
            "rule": {"success_asserts": [{"re": "pure_ok", "from": "content"}], "failed_asserts": [], "extract_variables": []},
        }
    ]
    pure_tpl_id = await database.tpl.add(uid, b"", await database.user.encrypt(uid, pure_rules), "[]", init_env="{}")
    pure_task_ids = []
    for _ in range(5):
        tid = await database.task.add(pure_tpl_id, uid, await database.user.encrypt(uid, {}))
        pure_task_ids.append(tid)

    # Verify HTTP routes degrade cleanly (never 500) when browser sidecar is offline
    app = Application(database)
    srv = HTTPServer(app)
    socks = bind_sockets(0, address="127.0.0.1")
    srv.add_sockets(socks)
    qd_base = f"http://127.0.0.1:{socks[0].getsockname()[1]}"
    cookie = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": uid})).decode()

    qw = worker_mod.QueueWorker(database)
    try:
        async with aiohttp.ClientSession(cookies={"user": cookie}) as cl:
            resp = await cl.post(
                f"{qd_base}/ai-workbench/browser",
                headers={"Content-Type": "application/json", "X-QD-Workbench": "1"},
                json={"url": "https://example.com"},
            )
            assert resp.status == 400
            body = await resp.json()
            assert "error" in body and resp.status < 500

        # Sidecar task fails cleanly while all 5 pure-protocol tasks succeed
        macro_task = await database.task.get(macro_task_id)
        assert await qw.do(macro_task, manual=True) is False
        for ptid in pure_task_ids:
            pt = await database.task.get(ptid)
            assert await qw.do(pt, manual=False) is True
        await database.flush()
        for ptid in pure_task_ids:
            row = await database.task.get(ptid)
            assert row["success_count"] == 1

        # Enqueue 50 buffered tasklogs with long flush_delay to simulate abrupt SIGTERM before flush
        database.batcher.flush_delay = 30.0
        target_next = 1893456000.0
        for idx in range(50):
            tid = pure_task_ids[idx % len(pure_task_ids)]
            database.batcher.enqueue_post_execution(
                tid,
                {"next": target_next + idx, "mtime": 1700000000.0 + idx},
                log_success=True,
                log_msg=f"buffered_log_{idx}",
            )
        assert len(database.batcher._tasklogs) == 50

        # Trigger graceful_shutdown -> must drain WriteBatcher 100% into SQLite
        await graceful_shutdown(http_server=srv, app=app, database=database, worker=qw, drain_timeout=3.0)
        assert len(database.batcher._tasklogs) == 0
        persisted_logs = []
        for ptid in pure_task_ids:
            persisted_logs.extend(await database.tasklog.list(taskid=ptid, limit=100))
        buffered_msgs = {r["msg"] for r in persisted_logs if str(r.get("msg", "")).startswith("buffered_log_")}
        assert len(buffered_msgs) == 50
    finally:
        await runner.cleanup()
        await isolated_sqlite_db.dispose()

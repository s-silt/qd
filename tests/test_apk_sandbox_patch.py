"""Tests for Wave 4 compliant patch: arch probe, Split APKs, egress firewall, and apk_ui_macro replay."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import pathlib
import zipfile

import aiohttp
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
import libs.apk_workbench as apk_wb
from libs.apk_workbench import (
    build_apk_ui_macro,
    replay_apk_ui_macro,
    validate_apk_upload,
    validate_ui_action,
)
from run import _init_database
from web.app import Application
import worker as worker_mod

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SANDBOX_CTL_PATH = _ROOT / "services" / "apk-sandbox" / "sandbox_ctl.py"
_SPEC = importlib.util.spec_from_file_location("sandbox_ctl", _SANDBOX_CTL_PATH)
assert _SPEC and _SPEC.loader
_SANDBOX_CTL = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SANDBOX_CTL)


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_host_arch_probe_and_adb_install_cmd() -> None:
    arm = _SANDBOX_CTL.detect_host_arch_plan("aarch64")
    assert arm == {
        "host_arch": "aarch64",
        "execution_mode": "native_arm64",
        "requires_translation": False,
        "arm64_ready": True,
    }
    x86_off = _SANDBOX_CTL.detect_host_arch_plan("x86_64", has_arm64_binfmt=False)
    assert x86_off["execution_mode"] == "ndk_translation_bridge"
    assert x86_off["requires_translation"] is True
    assert x86_off["arm64_ready"] is False

    x86_on = _SANDBOX_CTL.detect_host_arch_plan("amd64", has_arm64_binfmt=True)
    assert x86_on["host_arch"] == "x86_64"
    assert x86_on["arm64_ready"] is True

    assert _SANDBOX_CTL.build_adb_install_cmd(["base.apk"]) == ["adb", "install", "-R", "base.apk"]
    assert _SANDBOX_CTL.build_adb_install_cmd(["base.apk", "split_arm64.apk"]) == [
        "adb",
        "install-multiple",
        "-R",
        "base.apk",
        "split_arm64.apk",
    ]
    with pytest.raises(ValueError):
        _SANDBOX_CTL.build_adb_install_cmd(["../evil.apk"])
    with pytest.raises(ValueError):
        _SANDBOX_CTL.build_adb_install_cmd([])


def test_egress_firewall_ordering_and_compliance_boundaries() -> None:
    fw_text = (_ROOT / "services" / "apk-sandbox" / "egress_firewall.sh").read_text(encoding="utf-8")
    fw_rules = "\n".join(
        ln for ln in fw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")
    )
    compose_text = (_ROOT / "docker-compose.apk.yml").read_text(encoding="utf-8")

    # The device namespace only permits the explicit proxy address and port.
    assert "network_mode: service:apk-egress" in compose_text
    assert "internal: true" in compose_text and "condition: service_healthy" in compose_text
    for cidr in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                 "100.64.0.0/10", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10"):
        assert cidr in fw_rules
    assert fw_rules.index("--dport 8080 -j ACCEPT") < fw_rules.index("-d $cidr -j REJECT")
    assert "-p udp --dport 443 -j REJECT" in fw_rules
    assert "iptables ip6tables" in fw_rules and 'echo "-A $chain -j REJECT"' in fw_rules
    assert '"--mode", "regular@8080"' in compose_text

    # Prohibited bypass/spoofing capabilities must remain completely absent from active code/rules
    combined = fw_text + "\n" + compose_text + "\n" + _SANDBOX_CTL_PATH.read_text(encoding="utf-8")
    active_code = "\n".join(
        ln for ln in combined.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
    )
    for forbidden in ("--ssl-insecure", "conscrypt", "/system/etc/security/cacerts", "Frida", "SSL_CTX_set_verify", "ro.build.tags=release-keys"):
        assert forbidden.lower() not in active_code.lower()


def test_split_apk_validation_apks_and_xapk() -> None:
    base_apk = _zip_bytes({"AndroidManifest.xml": b"<manifest/>", "classes.dex": b"dex"})
    arm64_split = _zip_bytes({"lib/arm64-v8a/libsign.so": b"\x7fELF"})

    apks_bundle = _zip_bytes({"base-master.apk": base_apk, "split_config.arm64_v8a.apk": arm64_split})
    meta_apks = validate_apk_upload(apks_bundle, "demo.apks")
    assert meta_apks["bundle_kind"] == "apks"
    assert meta_apks["split_count"] == 2
    assert "arm64-v8a" in meta_apks["abis"]

    xapk_bundle = _zip_bytes({"manifest.json": b"{}", "com.demo.apk": base_apk, "config.armeabi_v7a.apk": _zip_bytes({"lib/armeabi-v7a/liba.so": b"\x7fELF"})})
    meta_xapk = validate_apk_upload(xapk_bundle, "demo.xapk")
    assert meta_xapk["bundle_kind"] == "xapk"
    assert "armeabi-v7a" in meta_xapk["abis"]

    # Nested traversal inside split APK must be rejected
    evil_split = _zip_bytes({"../../etc/hosts": b"127.0.0.1"})
    with pytest.raises(ValueError, match="路径穿越"):
        validate_apk_upload(_zip_bytes({"base.apk": base_apk, "split.apk": evil_split}), "evil.apks")

    # Bundle with no nested APKs must fail cleanly
    with pytest.raises(ValueError, match="Split APK"):
        validate_apk_upload(_zip_bytes({"README.txt": b"no apks"}), "empty.xapk")


@pytest.mark.asyncio
async def test_apk_ui_macro_teardown_challenge_halt_and_worker(monkeypatch) -> None:
    import tests.test_worker_do as twd

    # CAPTCHA steps must never be recordable
    with pytest.raises(ValueError, match="人机验证"):
        validate_ui_action({"type": "tap", "nx": 0.5, "ny": 0.5, "label": "Turnstile 滑块验证"})

    macro = build_apk_ui_macro(
        [
            {"type": "tap", "nx": 0.5, "ny": 0.48, "label": "daily_checkin"},
            {"type": "swipe", "nx": 0.5, "ny": 0.7, "nx2": 0.5, "ny2": 0.3, "duration_ms": 220},
        ],
        site_name="Demo App Macro",
        meta={"filename": "demo.apks", "abis": ["arm64-v8a"]},
    )
    assert macro["teardown_policy"] == "ephemeral_destroy"

    # 1. Success path invokes teardown cleanly
    events: list[str] = []

    async def ok_runner(m, e):
        events.append("run_ok")
        return {"screen_text": "签到成功 +15", "screenshot_sha256": "abc123"}

    async def on_teardown(m, e):
        events.append("teardown")

    env_out = await replay_apk_ui_macro(macro, {"variables": {}, "session": []}, rpc_runner=ok_runner, teardown=on_teardown)
    assert events == ["run_ok", "teardown"]
    assert "沙箱已销毁释放" in env_out["variables"]["__log__"]
    assert env_out["variables"]["__screenshot_sha256__"] == "abc123"

    # 2. Exception & CHALLENGE_BLOCKED still invoke teardown (zero leaked containers)
    events.clear()

    async def challenge_runner(m, e):
        events.append("run_challenge")
        return {"screen_text": "请完成 Turnstile 人机验证"}

    with pytest.raises(RuntimeError, match="CHALLENGE_BLOCKED"):
        await replay_apk_ui_macro(macro, {"variables": {}, "session": []}, rpc_runner=challenge_runner, teardown=on_teardown)
    assert events == ["run_challenge", "teardown"]

    # 3. Worker end-to-end integration with apk_ui_macro
    db = twd.FakeDB()
    db.tpl_row["tpl"] = macro

    async def worker_replay_ok(m, e):
        e["variables"]["__log__"] = "macro ok"
        return e

    monkeypatch.setattr(worker_mod, "replay_apk_ui_macro", worker_replay_ok)
    monkeypatch.setattr(worker_mod, "Pusher", twd._FakePusher)
    bw = worker_mod.BaseWorker(db=db)
    assert await bw.do(twd.make_task()) is True
    assert db.tasklog_add_calls[-1]["msg"] == "macro ok"

    async def worker_replay_challenge(m, e):
        raise RuntimeError("HTTP 403 CHALLENGE_BLOCKED: 人机验证")

    monkeypatch.setattr(worker_mod, "replay_apk_ui_macro", worker_replay_challenge)
    twd._FakePusher.contents = []
    assert await bw.do(twd.make_task()) is False
    assert db.task_mod_calls[-1]["disabled"] is True
    assert db.task_mod_calls[-1]["next"] is None
    assert "CHALLENGE_BLOCKED" in twd._FakePusher.contents[-1]


@pytest.mark.asyncio
async def test_app_studio_ui_event_ws_and_save_macro_route(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "studio_macro.db"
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
    await db.user.add("macro@example.com", "macro-pass-123", "127.0.0.1")
    user = await db.user.get(email="macro@example.com", fields=("id",))
    cookie_val = create_signed_value(config.cookie_secret, "user", umsgpack.packb({"id": user["id"]})).decode()

    app = Application(db)
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    ws_base = f"ws://127.0.0.1:{sockets[0].getsockname()[1]}"

    try:
        async with aiohttp.ClientSession(cookies={"user": cookie_val}) as client:
            sess_res = await client.post(f"{base}/app-studio/session", json={"mode": "demo"})
            sid = (await sess_res.json())["session"]

            async with client.ws_connect(f"{ws_base}/app-studio/session/{sid}/ws") as ws:
                snap = json.loads(await ws.receive_str())
                assert snap["type"] == "snapshot"
                assert snap["data"]["ui_actions"] == []

                r1 = await client.post(
                    f"{base}/app-studio/session/{sid}/action",
                    json={"action": "ui_event", "event_type": "swipe", "nx": 0.5, "ny": 0.7, "nx2": 0.5, "ny2": 0.3, "duration_ms": 200},
                )
                assert r1.status == 200
                assert (await r1.json())["macro_count"] == 1
                ws_msg = json.loads(await ws.receive_str())
                assert ws_msg["type"] == "macro_step"
                assert ws_msg["data"]["macro_count"] == 1

            # CAPTCHA action rejected with 400
            bad = await client.post(
                f"{base}/app-studio/session/{sid}/action",
                json={"action": "ui_event", "event_type": "tap", "nx": 0.5, "ny": 0.5, "selector": "#captcha-btn"},
            )
            assert bad.status == 400

            saved = await client.post(
                f"{base}/app-studio/session/{sid}/save-macro",
                json={"sitename": "Fallback Macro Task"},
            )
            assert saved.status == 200
            saved_data = await saved.json()
            assert saved_data["ok"] is True
            assert saved_data["step_count"] == 1

            tpl_row = await db.tpl.get(saved_data["id"], fields=("tpl", "sitename"))
            assert tpl_row["sitename"] == "Fallback Macro Task"
            decrypted = await db.user.decrypt(user["id"], tpl_row["tpl"])
            assert decrypted["kind"] == "apk_ui_macro"
            assert len(decrypted["steps"]) == 1
    finally:
        await app.fetcher.close()
        server.stop()
        await engine.dispose()

@pytest.mark.asyncio
async def test_offline_macro_cannot_generate_success_in_dry_run(monkeypatch):
    import socket

    monkeypatch.delenv("QD_APK_SANDBOX_RPC", raising=False)
    macro = build_apk_ui_macro([{"type": "tap", "nx": 0.5, "ny": 0.5}])
    macro["mode"] = "dry_run"
    with pytest.raises(apk_wb.SandboxOfflineError, match="sandbox_offline"):
        await replay_apk_ui_macro(macro, {})
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        monkeypatch.setenv("QD_APK_SANDBOX_RPC", f"http://127.0.0.1:{unavailable.getsockname()[1]}/")
        monkeypatch.setenv("QD_APK_SANDBOX_ALLOW_LOCAL", "1")
        with pytest.raises(apk_wb.SandboxOfflineError, match="sandbox_offline"):
            await replay_apk_ui_macro(macro, {})


def test_heartbeat_stale_or_failed_checks_are_offline(tmp_path, monkeypatch):
    import time
    path = tmp_path / "status.json"
    monkeypatch.setenv("QD_APK_SANDBOX_STATUS_FILE", str(path))
    now = time.time()
    healthy = dict(checked_at=now, android_booted=True, egress_ready=True, proxy_ready=True)
    for patch in ({"android_booted": False}, {"egress_ready": False}, {"proxy_ready": False},
                  {"checked_at": now - 40}, {"checked_at": now + 100}):
        path.write_text(json.dumps({**healthy, **patch}), encoding="utf-8")
        assert apk_wb.sandbox_status()["state"] == "offline"


def test_scoped_gateway_export_needs_an_upstream_response(tmp_path, monkeypatch):
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("qd_gateway", _SANDBOX_CTL_PATH.with_name("mitm_addon.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "sample.har"
    url = "https://debug.example.invalid/check"
    addon = module.QDAppStudioAddon([url], path)
    addon.running()
    flow = SimpleNamespace(
        metadata={}, request=SimpleNamespace(method="POST", url=url + "?token=private-test",
                                             timestamp_start=1500, timestamp_end=1500.025, http_version="HTTP/2"),
        response=SimpleNamespace(status_code=204, reason="private-test", headers={}, raw_content=b"", timestamp_start=1500.1, timestamp_end=1500.125,
                                 http_version="HTTP/2"),
        server_conn=SimpleNamespace(timestamp_start=None),
    )
    monkeypatch.setattr(module, "block_reason_for_host", lambda host: None)
    addon.request(flow)
    addon.response(flow)
    assert json.loads(path.read_text())["log"]["entries"] == []
    flow.server_conn.timestamp_start = 1500
    addon.response(flow)
    rows = json.loads(path.read_text())["log"]["entries"]
    assert len(rows) == 1 and rows[0]["request"]["url"] == url
    assert rows[0]["time"] == 125 and rows[0]["response"]["status"] == 204
    assert rows[0]["timings"] == {"send": 25, "wait": 75, "receive": 25}
    assert "private-test" not in path.read_text()

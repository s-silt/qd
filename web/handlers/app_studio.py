"""Tornado handlers and WebSocket stream for QD App Studio (APK/HAR capture & AI template synthesis)."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlparse

import tornado.web

from libs.apk_presets import CATALOG
from libs.signin_har import request_text, response_text
from web.handlers.base import BaseHandler, BaseWebSocketHandler, logger_web_handler


def _apk():
    from libs import apk_workbench

    return apk_workbench


_STUDIO_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self' ws: wss:; style-src 'self'; script-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def _studio_manager(application):
    mgr = getattr(application, "app_studio_manager", None)
    if mgr is None:
        mgr = _apk().AppStudioManager()
        application.app_studio_manager = mgr
    return mgr


async def _broadcast_event(session, event_type: str, payload: Any) -> None:
    if not session.ws_clients:
        return
    frame = json.dumps({"type": event_type, "data": payload}, ensure_ascii=False)
    for ws in list(session.ws_clients):
        try:
            await ws.write_message(frame)
        except Exception:
            session.ws_clients.discard(ws)


class AppStudioPage(BaseHandler):
    @tornado.web.authenticated
    async def get(self):
        self.set_header("Cache-Control", "no-store")
        self.set_header("Referrer-Policy", "no-referrer")
        self.set_header("X-Frame-Options", "DENY")
        self.set_header("Content-Security-Policy", _STUDIO_CSP)
        return await self.render(
            "app_studio.html",
            owner=self.current_user["id"],
            presets=CATALOG,
            max_apk_mb=_apk().APK_MAX_BYTES // (1024 * 1024),
        )


class AppStudioSessionHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self):
        self.set_header("Cache-Control", "no-store")
        mgr = _studio_manager(self.application)
        owner = self.current_user["id"]

        if self.request.files:
            self.set_status(415)
            return await self.finish(
                {"ok": False, "error": "APK 请通过 /app-studio/apk 以二进制流上传；此端点只接收 HAR 或演示请求"}
            )

        try:
            body = json.loads(self.request.body or b"{}")
        except ValueError:
            self.set_status(400)
            return await self.finish({"ok": False, "error": "无效的 JSON 请求体"})

        if not isinstance(body, dict) or body.get("mode") not in ("har", "demo"):
            self.set_status(400)
            return await self.finish({"ok": False, "error": "请选择 HAR 导入或演示模式"})
        mode = body["mode"]
        if mode == "har":
            har = body.get("har")
            log = har.get("log") if isinstance(har, dict) else None
            har_entries = log.get("entries") if isinstance(log, dict) else None
            if not isinstance(har_entries, list) or not har_entries:
                self.set_status(400)
                return await self.finish({"ok": False, "error": "HAR 中缺少请求条目"})
            flows = []
            for e in har_entries:
                req = e.get("request") if isinstance(e, dict) else None
                resp = e.get("response") if isinstance(e, dict) else None
                if not (
                    isinstance(req, dict)
                    and isinstance(resp, dict)
                    and isinstance(resp.get("status"), int)
                    and 100 <= resp["status"] <= 599
                ):
                    self.set_status(400)
                    return await self.finish({"ok": False, "error": "HAR 条目缺少有效的 HTTP 响应状态"})
                post_data = req.get("postData") if isinstance(req.get("postData"), dict) else {}
                resp_content = resp.get("content") if isinstance(resp.get("content"), dict) else {}
                try:
                    body_text = request_text(post_data)
                except ValueError as exc:
                    self.set_status(400)
                    return await self.finish({"ok": False, "error": str(exc)})
                flows.append(
                    {
                        "method": req.get("method", "GET"),
                        "url": req.get("url", ""),
                        "status": resp["status"],
                        "duration_ms": e.get("time"),
                        "mime": post_data.get("mimeType") or resp_content.get("mimeType") or "application/json",
                        "headers": req.get("headers") or [],
                        "response_headers": resp.get("headers") or [],
                        "body": body_text,
                        "request_mime": post_data.get("mimeType"),
                        "response_body": response_text(resp_content, 128 * 1024),
                    }
                )
            sess = mgr.create(
                owner, "har_import", meta={"filename": "imported.har", "ssrf_guard": "active"}, initial_flows=flows
            )
            return await self.finish(
                {
                    "ok": True,
                    "session": sess.id,
                    "mode": sess.mode,
                    "meta": sess.meta,
                    "entries": sess.entries,
                    "ui_actions": sess.ui_actions,
                }
            )

        sess = mgr.create(
            owner,
            "demo",
            meta={
                "filename": "DailyCheckin-Demo.apk",
                "bundle_kind": "apk",
                "split_count": 1,
                "abis": ["arm64-v8a"],
                "size_bytes": 4821900,
                "sha256_short": "demo7c8a41f0",
                "ssrf_guard": "active",
            },
            initial_flows=_apk().build_demo_app_flows(),
        )
        return await self.finish(
            {
                "ok": True,
                "session": sess.id,
                "mode": sess.mode,
                "meta": sess.meta,
                "entries": sess.entries,
                "ui_actions": sess.ui_actions,
            }
        )


class AppStudioActionHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self, sid: str):
        mgr = _studio_manager(self.application)
        sess = mgr.get(sid, self.current_user["id"])
        if not sess:
            raise tornado.web.HTTPError(404)
        try:
            body = json.loads(self.request.body or b"{}")
        except ValueError:
            raise tornado.web.HTTPError(400)
        if not isinstance(body, dict):
            raise tornado.web.HTTPError(400)
        action = str(body.get("action") or "")
        live = sess.mode == "apk_sandbox"
        if live:
            from web.handlers.app_device import require_device_admin

            await require_device_admin(self)
            if action == "ingest_flow":
                self.set_status(409)
                return await self.finish({"ok": False, "error": "Android 仿真会话只显示网关观测到的流量"})

        if action == "record_toggle":
            sess.recording = not sess.recording
            if live:
                sess._capture_from = time.time()
            await _broadcast_event(sess, "state", {"recording": sess.recording, "count": len(sess.entries)})
            return await self.finish({"ok": True, "recording": sess.recording})

        if action == "clear_flows":
            sess.entries.clear()
            if live:
                sess._capture_from = time.time()
            if body.get("clear_macro", True):
                sess.ui_actions.clear()
            await _broadcast_event(sess, "cleared", {"count": 0, "macro_count": len(sess.ui_actions)})
            return await self.finish({"ok": True, "entries": [], "macro_count": len(sess.ui_actions)})

        if action == "ui_event":
            try:
                if live:
                    from libs.apk_device import DeviceError, get_device
                    from web.handlers.app_device import device_failure

                    if not sess.recording:
                        self.set_status(409)
                        return await self.finish({"ok": False, "error": "请先恢复录制，再操作模拟器"})
                    step = _apk().validate_ui_action(body)
                    if len(sess.ui_actions) >= _apk().APK_MACRO_MAX_STEPS:
                        raise ValueError("已达到录制步数上限")
                    try:
                        await get_device().action(sid, step)
                    except DeviceError as exc:
                        return await device_failure(self, exc)
                ui_step = sess.add_ui_action(body)
            except ValueError as exc:
                self.set_status(400)
                return await self.finish({"ok": False, "error": str(exc)})
            await _broadcast_event(sess, "macro_step", {"step": ui_step, "macro_count": len(sess.ui_actions)})
            return await self.finish({"ok": True, "macro_step": ui_step, "macro_count": len(sess.ui_actions)})

        if action == "ingest_flow":
            raw = body.get("flow") or {}
            if not isinstance(raw, dict):
                self.set_status(400)
                return await self.finish({"ok": False, "error": "流量条目格式错误"})
            reason = _apk().check_sandbox_egress(str(raw.get("url") or ""))
            if reason:
                self.set_status(403)
                return await self.finish({"ok": False, "error": f"SSRF Guard 拦截: {reason}"})
            if not sess.recording:
                return await self.finish({"ok": True, "ignored": True})
            if not isinstance(raw.get("status"), int) or not 100 <= raw["status"] <= 599:
                self.set_status(400)
                return await self.finish({"ok": False, "error": "流量条目缺少有效的 HTTP 响应状态"})
            item = sess.add_flow(raw)
            await _broadcast_event(sess, "flow", item)
            return await self.finish({"ok": True, "entry": item})

        if action in ("tap_login", "tap_checkin", "tap_graphql"):
            if sess.mode != "demo":
                self.set_status(409)
                return await self.finish({"ok": False, "error": "示例操作仅适用于演示会话"})
            if not sess.recording:
                return await self.finish({"ok": True, "ignored": True, "message": "录制已暂停"})
            ts_now = int(time.time() * 1000)
            if action == "tap_login":
                raw = {
                    "method": "POST",
                    "url": "https://api.mobile-demo.example.com/oauth2/token",
                    "status": 200,
                    "duration_ms": 31.5,
                    "mime": "application/json",
                    "headers": [{"name": "Content-Type", "value": "application/json"}],
                    "body": json.dumps(
                        {"grant_type": "refresh_token", "refresh_token": "rt_live_007", "timestamp": ts_now}
                    ),
                    "response_body": json.dumps(
                        {"access_token": f"at_live_{ts_now % 10000}", "refresh_token": f"rt_live_{ts_now % 9999}"}
                    ),
                }
            elif action == "tap_graphql":
                raw = {
                    "method": "POST",
                    "url": "https://api.mobile-demo.example.com/graphql",
                    "status": 200,
                    "duration_ms": 42.1,
                    "mime": "application/json",
                    "headers": [{"name": "Authorization", "value": "Bearer at_live_demo"}],
                    "body": json.dumps(
                        {
                            "operationName": "ClaimDailyBonus",
                            "query": "mutation ClaimDailyBonus($nonce: String!) { claimBonus(nonce: $nonce) { ok message points } }",
                            "variables": {"nonce": "f1a2b3c4d5e67890", "ts": ts_now},
                        }
                    ),
                    "response_body": json.dumps(
                        {"data": {"claimBonus": {"ok": True, "message": "签到成功", "points": 20}}}
                    ),
                }
            else:
                raw = {
                    "method": "POST",
                    "url": "https://api.mobile-demo.example.com/v2/checkin/daily",
                    "status": 200,
                    "duration_ms": 53.0,
                    "mime": "application/json",
                    "headers": [
                        {"name": "Authorization", "value": "Bearer at_live_demo"},
                        {"name": "Cookie", "value": f"sid=s_{ts_now % 1000}"},
                    ],
                    "body": json.dumps({"action": "daily_checkin", "timestamp": ts_now, "nonce": "b8d1e4f209c37a11"}),
                    "response_body": json.dumps(
                        {"code": 0, "message": "签到成功", "data": {"reward_points": 15, "consecutive_days": 8}}
                    ),
                }
            item = sess.add_flow(raw)
            default_coords = {"tap_login": (0.5, 0.37), "tap_checkin": (0.5, 0.48), "tap_graphql": (0.5, 0.58)}
            dnx, dny = default_coords[action]
            ui_step = sess.add_ui_action(
                {
                    "type": "tap",
                    "nx": body.get("nx", dnx),
                    "ny": body.get("ny", dny),
                    "label": action,
                }
            )
            await _broadcast_event(sess, "flow", item)
            await _broadcast_event(sess, "macro_step", {"step": ui_step, "macro_count": len(sess.ui_actions)})
            return await self.finish(
                {"ok": True, "entry": item, "macro_step": ui_step, "macro_count": len(sess.ui_actions)}
            )

        self.set_status(400)
        return await self.finish({"ok": False, "error": "未知操作"})


class AppStudioSynthesizeHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self, sid: str):
        mgr = _studio_manager(self.application)
        sess = mgr.get(sid, self.current_user["id"])
        if not sess:
            raise tornado.web.HTTPError(404)
        try:
            body = json.loads(self.request.body or b"{}")
        except ValueError:
            raise tornado.web.HTTPError(400)
        selected_ids = set(str(x) for x in (body.get("entry_ids") or []))
        chosen = [e for e in sess.entries if (not selected_ids or e["id"] in selected_ids)]
        if not chosen:
            chosen = [e for e in sess.entries if not e.get("noise")]
        try:
            result = _apk().synthesize_qd_template(
                chosen, site_name=str(body.get("sitename") or sess.meta.get("filename") or "App 签到模板")[:80]
            )
        except ValueError as exc:
            self.set_status(400)
            return await self.finish({"ok": False, "error": str(exc)})
        return await self.finish({"ok": True, **result})


class AppStudioSaveMacroHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self, sid: str):
        mgr = _studio_manager(self.application)
        userid = self.current_user["id"]
        sess = mgr.get(sid, userid)
        if not sess:
            raise tornado.web.HTTPError(404)
        try:
            body = json.loads(self.request.body or b"{}")
        except ValueError:
            raise tornado.web.HTTPError(400)
        if not isinstance(body, dict):
            raise tornado.web.HTTPError(400)
        steps = body.get("steps") or sess.ui_actions
        sitename = str(body.get("sitename") or sess.meta.get("filename") or "App UI 兜底任务")[:80]
        try:
            preset = body.get("preset") is True
            if preset and sess.mode != "apk_sandbox":
                raise ValueError("请先上传对应的 Android 安装包")
            if sess.mode == "apk_sandbox":
                from libs.apk_device import DeviceError, get_device
                from web.handlers.app_device import device_failure, require_device_admin

                await require_device_admin(self)
                if "steps" in body or not sess.meta.get("replay_available"):
                    raise ValueError("Android 仿真宏仅保存已执行的动作，并需要管理员配置 QD_APK_ARTIFACT_DIR")
                package = sess.meta.get("package")
                try:
                    if preset:
                        if package not in CATALOG or not sess.recording or sess.ui_actions:
                            raise ValueError("请在匹配的 App 启动后、录制其他动作前运行内置模板")
                        sitename = CATALOG[package]["name"] + " 签到"
                        steps, expected = await get_device().preset(sid, package)
                    else:
                        expected = body.get("expected_text")
                        if not isinstance(expected, str) or not 1 <= len(expected.strip()) <= 80:
                            raise ValueError("请填写终态画面中应精确匹配的回执文本（最多 80 字）")
                        if not await get_device().confirm(sid, expected.strip()):
                            raise ValueError("当前设备画面没有指定回执，不保存未确认的宏")
                except DeviceError as exc:
                    return await device_failure(self, exc)
            macro_doc = _apk().build_apk_ui_macro(steps, site_name=sitename, meta=sess.meta)
            if sess.mode == "apk_sandbox":
                macro_doc["device_apk"] = {
                    "sha256": sess.meta["sha256"],
                    "bundle_kind": sess.meta["bundle_kind"],
                    "expected_text": expected.strip(),
                }
                if preset:
                    macro_doc["device_apk"]["preset"] = package
        except ValueError as exc:
            self.set_status(400)
            return await self.finish({"ok": False, "error": str(exc)})

        async with self.db.transaction() as sql_session:
            enc_tpl = await self.db.user.encrypt(userid, macro_doc, sql_session=sql_session)
            tpl_id = await self.db.tpl.add(userid, b"", enc_tpl, "[]", init_env="{}", sql_session=sql_session)
            await self.db.tpl.mod(
                tpl_id,
                sitename=macro_doc["sitename"],
                siteurl="https://app-studio.local",
                note=f"APK UI Macro ({len(macro_doc['steps'])} steps, ephemeral teardown)",
                interval=86400,
                mtime=time.time(),
                updateable=0,
                _groups="App Studio",
                sql_session=sql_session,
            )
        return await self.finish({"ok": True, "id": tpl_id, "step_count": len(macro_doc["steps"])})


class AppStudioCloseHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self, sid: str):
        mgr = _studio_manager(self.application)
        sess = mgr.get(sid, self.current_user["id"])
        if sess and sess.mode == "apk_sandbox":
            from libs.apk_device import DeviceError, get_device
            from web.handlers.app_device import device_failure, require_device_admin

            await require_device_admin(self)
            try:
                await get_device().close(sid)
            except DeviceError as exc:
                return await device_failure(self, exc)
        closed = mgr.close(sid, self.current_user["id"])
        return await self.finish({"ok": closed})


class AppStudioWsHandler(BaseWebSocketHandler):
    def check_origin(self, origin: str) -> bool:
        parsed_origin = urlparse(origin)
        org = parsed_origin.netloc.lower()
        host = (self.request.headers.get("Host") or "").lower()
        return org == host

    async def open(self, sid: str):
        user = self.current_user
        if not user:
            self.close(code=4401, reason="Unauthorized")
            return
        mgr = _studio_manager(self.application)
        sess = mgr.get(sid, user["id"])
        if not sess:
            self.close(code=4404, reason="Session Not Found")
            return
        self._studio_sid = sid
        self._studio_owner = user["id"]
        sess.ws_clients.add(self)
        await self.write_message(
            json.dumps(
                {
                    "type": "snapshot",
                    "data": {"entries": sess.entries, "ui_actions": sess.ui_actions, "recording": sess.recording},
                },
                ensure_ascii=False,
            )
        )

    def on_message(self, message):
        logger_web_handler.debug("AppStudio WS msg received: %s", str(message)[:120])

    def on_close(self):
        mgr = getattr(self.application, "app_studio_manager", None)
        sid = getattr(self, "_studio_sid", None)
        owner = getattr(self, "_studio_owner", None)
        if mgr and sid and owner is not None:
            sess = mgr.get(sid, owner)
            if sess:
                sess.ws_clients.discard(self)


handlers = [
    (r"/app-studio/?", AppStudioPage),
    (r"/app-studio/session", AppStudioSessionHandler),
    (r"/app-studio/session/([A-Za-z0-9_-]+)/action", AppStudioActionHandler),
    (r"/app-studio/session/([A-Za-z0-9_-]+)/synthesize", AppStudioSynthesizeHandler),
    (r"/app-studio/session/([A-Za-z0-9_-]+)/save-macro", AppStudioSaveMacroHandler),
    (r"/app-studio/session/([A-Za-z0-9_-]+)/close", AppStudioCloseHandler),
    (r"/app-studio/session/([A-Za-z0-9_-]+)/ws", AppStudioWsHandler),
]

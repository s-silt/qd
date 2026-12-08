"""Authenticated streaming APK upload and owner-scoped live device frames."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

import tornado.web
from tornado.http1connection import HTTP1Connection
from tornado.iostream import StreamClosedError

from web.handlers.base import BaseHandler
from web.handlers.app_studio import _apk, _studio_manager


async def require_device_admin(handler):
    user = handler.current_user
    if not user:
        raise tornado.web.HTTPError(401)
    current = await handler.db.user.get(user['id'], fields=('role', 'status'))
    if not current or current['role'] != 'admin' or current['status'] != 'Enable':
        raise tornado.web.HTTPError(403, '设备操作仅允许已启用的管理员')
    origin = handler.request.headers.get('Origin')
    if origin and urlsplit(origin).netloc.lower() != handler.request.host.lower():
        raise tornado.web.HTTPError(403, '拒绝跨站设备请求')
    if handler.request.method == 'POST' and handler.request.headers.get('X-QD-Studio') != '1':
        raise tornado.web.HTTPError(403, '设备操作必须从 App Studio 发起')


def device_failure(handler, exc):
    handler.set_status(exc.status)
    return handler.finish({'ok': False, 'code': exc.code, 'error': str(exc), 'mode': 'apk_sandbox', 'entries': []})


@tornado.web.stream_request_body
class DeviceUploadHandler(BaseHandler):
    def initialize(self):
        self.file = None
        self.path = None
        self.owns_slot = False
        self.disconnected = False
        self.installing = False

    def write_error(self, status_code, **kwargs):
        # prepare() can reject a stream before its body is consumed. Do not let
        # an HTTP/1 client reuse the connection with that body still in flight.
        self.set_header('Connection', 'close')
        info = kwargs.get('exc_info')
        error = info[1] if info else None
        message = error.log_message if isinstance(error, tornado.web.HTTPError) and error.log_message else self._reason
        self.finish({'ok': False, 'error': message, 'mode': 'apk_sandbox', 'entries': []})

    def prepare(self) -> Any:
        super().prepare()
        return self._open_upload()

    async def _open_upload(self):
        self.set_header('Cache-Control', 'no-store')
        if self.request.method != 'POST':
            raise tornado.web.HTTPError(405)
        await require_device_admin(self)
        if self.disconnected:
            return
        if self.request.headers.get('Content-Type', '').split(';')[0] != 'application/octet-stream':
            raise tornado.web.HTTPError(415, '请使用二进制流上传安装包')
        self.filename = self.get_query_argument('filename', '')
        if (not self.filename or len(self.filename) > 200 or any(ord(c) < 32 for c in self.filename)
                or '/' in self.filename or '\\' in self.filename or Path(self.filename).suffix.lower() not in ('.apk', '.apks', '.xapk')):
            raise tornado.web.HTTPError(400, '需要 APK / APKS / XAPK 文件名')
        limit = _apk().APK_MAX_BYTES
        raw_len = self.request.headers.get('Content-Length', '')
        if not raw_len.isdecimal():
            raise tornado.web.HTTPError(411)
        if not 0 < int(raw_len) <= limit:
            raise tornado.web.HTTPError(413)
        if self.application.settings.get('_device_uploading'):
            raise tornado.web.HTTPError(409, '已有安装包正在上传或启动')
        conn = self.request.connection
        if not isinstance(conn, HTTP1Connection):
            raise tornado.web.HTTPError(503, '传输层不支持受限流式上传')
        self.application.settings['_device_uploading'] = self.owns_slot = True
        conn.set_max_body_size(limit)
        self.file = tempfile.NamedTemporaryFile(prefix='qd-studio-', suffix=Path(self.filename).suffix.lower(), delete=False)
        self.path = Path(self.file.name)

    def data_received(self, chunk):
        if self.file is not None:
            self.file.write(chunk)

    def _cleanup(self):
        if self.file is not None:
            self.file.close()
            self.file = None
        if self.path is not None:
            self.path.unlink(missing_ok=True)
            self.path = None
        if self.owns_slot:
            self.application.settings['_device_uploading'] = self.owns_slot = False

    def on_connection_close(self):
        self.disconnected = True
        if not self.installing:
            self._cleanup()
        super().on_connection_close()

    def on_finish(self):
        if not self.installing:
            self._cleanup()

    async def post(self):
        from libs.apk_artifacts import retain_approved_package
        from libs.apk_device import DeviceError, get_device

        path = self.path
        assert self.file is not None and path is not None
        self.file.close()
        self.file = None
        self.installing = True
        mgr = _studio_manager(self.application)
        owner = self.current_user['id']
        sess = None
        meta = None
        device = get_device()
        launched = published = False
        try:
            meta = await asyncio.to_thread(_apk().validate_apk_upload, path, self.filename)
            if self.disconnected:
                return
            sess = mgr.create(owner, 'apk_sandbox', meta=meta)
            meta.update(await device.install(sess.id, path, self.filename))
            launched = True
            if self.disconnected:
                return
            # install() verified the foreground activity. Capture a PNG on the frame
            # request, not twice at startup, and don't renew an idle operator's lease.
            meta['replay_available'] = await asyncio.to_thread(retain_approved_package, path, meta)
            meta['capture_state'] = 'gateway_metadata' if os.getenv('QD_CAPTURE_HAR_PATH') else 'manual_har'
            sess.last_active = sess.created_at = time.time()
            if self.disconnected:
                return
            await self.finish({'ok': True, 'session': sess.id, 'mode': sess.mode, 'meta': meta,
                               'entries': [], 'ui_actions': []})
            published = not self.disconnected
        except StreamClosedError:
            self.disconnected = True  # never leave an unpublished installation leased
        except DeviceError as exc:
            if not self.disconnected:
                await device_failure(self, exc)
        except ValueError as exc:
            if not self.disconnected:
                self.set_status(400)
                code = 'apk_preflight_failed' if meta is None else 'apk_import_failed'
                await self.finish({'ok': False, 'code': code, 'error': str(exc)})
        finally:
            try:
                if sess is not None and not published:
                    mgr.close(sess.id, owner)
                    if launched:
                        await device.close(sess.id)
            finally:
                self.installing = False
                self._cleanup()


class DeviceFrameHandler(BaseHandler):
    async def get(self, sid):
        from libs.apk_device import DeviceError, get_device
        from libs.apk_capture import captured_metadata
        from web.handlers.app_studio import _broadcast_event

        self.set_header('Cache-Control', 'no-store')
        await require_device_admin(self)
        sess = _studio_manager(self.application).get(sid, self.current_user['id'])
        if not sess or sess.mode != 'apk_sandbox':
            raise tornado.web.HTTPError(404)
        try:
            frame = await get_device().frame(sid)
        except DeviceError as exc:
            return await device_failure(self, exc)
        if sess.recording:
            for flow in await captured_metadata(sess):
                item = sess.add_flow(flow)
                if not item.get('blocked_reason'):
                    await _broadcast_event(sess, 'flow', item)
        self.set_header('Content-Type', 'image/png')
        self.set_header('X-Content-Type-Options', 'nosniff')
        try:
            await self.finish(frame)
        except StreamClosedError:
            return  # The operator navigated away while the device was capturing.


handlers = [
    (r'/app-studio/apk', DeviceUploadHandler),
    (r'/app-studio/session/([A-Za-z0-9_-]+)/frame', DeviceFrameHandler),
]

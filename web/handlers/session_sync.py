"""Tier 4 session synchronization API (MV3 extension) and signed recovery endpoints."""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List
from urllib.parse import urlsplit

import tornado.web

from web.handlers.base import BaseHandler


def _rs():
    from libs import rolling_session
    return rolling_session

_RECOVER_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)


def _domain_matches(target_host: str, domain: str) -> bool:
    th = (target_host or "").strip().lstrip(".").lower()
    dm = (domain or "").strip().lstrip(".").lower()
    if not th or not dm:
        return False
    return th == dm or th.endswith("." + dm) or dm.endswith("." + th)


def _parse_cookie_text(raw: str, domain: str = "") -> List[Dict[str, Any]]:
    cookies: List[Dict[str, Any]] = []
    for part in (raw or "").split(";"):
        seg = part.strip()
        if "=" not in seg:
            continue
        k, _, v = seg.partition("=")
        k, v = k.strip(), v.strip()
        if k:
            cookies.append({"name": k, "value": v, "domain": domain, "path": "/"})
    return cookies


class SessionTokenHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self):
        self.set_header("Cache-Control", "no-store")
        uid = self.current_user["id"]
        ttl = 30 * 86400
        tok = _rs().create_signed_session_token(uid, None, purpose="ext_sync", ttl=ttl)
        return await self.finish({"ok": True, "token": tok, "expires_in": ttl})


class SessionSyncHandler(BaseHandler):
    async def post(self):
        self.set_header("Cache-Control", "no-store")
        auth = self.request.headers.get("Authorization") or ""
        if not auth.lower().startswith("bearer "):
            self.set_status(401)
            return await self.finish({"ok": False, "error": "缺少同步 Bearer Token"})
        claims = _rs().verify_signed_session_token(auth[7:].strip(), expected_purpose="ext_sync")
        if not claims:
            self.set_status(401)
            return await self.finish({"ok": False, "error": "同步 Token 无效或已过期"})

        try:
            body = json.loads(self.request.body or b"{}")
        except ValueError:
            self.set_status(400)
            return await self.finish({"ok": False, "error": "无效 JSON 请求体"})

        uid = int(claims["uid"])
        domain = str(body.get("domain") or "").strip().lstrip(".").lower()
        cookies = body.get("cookies") or []
        access_token = str(body.get("access_token") or "").strip()
        task_id = body.get("task_id")

        if task_id is not None:
            task = await self.db.task.get(int(task_id))
            if not task or task["userid"] != uid:
                self.set_status(403)
                return await self.finish({"ok": False, "error": "无权操作指定任务"})
            candidates = [task]
        else:
            if not domain:
                self.set_status(400)
                return await self.finish({"ok": False, "error": "缺少 domain 或 task_id"})
            all_tasks = await self.db.task.list(userid=uid, limit=200)
            candidates = []
            for t in all_tasks or ():
                tpl = await self.db.tpl.get(t["tplid"], fields=("id", "siteurl"))
                host = urlsplit((tpl or {}).get("siteurl") or "").hostname or ""
                if _domain_matches(host, domain):
                    candidates.append(t)

        updated = 0
        now_ts = time.time()
        new_vars = {"access_token": access_token} if access_token else {}
        async with self.db.transaction() as sql_session:
            for t in candidates:
                prior_vars = await self.db.user.decrypt(uid, t.get("env") or b"", sql_session=sql_session) if t.get("env") else {}
                prior_cookies = await self.db.user.decrypt(uid, t.get("session") or b"", sql_session=sql_session) if t.get("session") else []
                m_vars, m_cookies = _rs().RollingSessionJar.merge_atomic(
                    prior_vars, prior_cookies, new_vars, cookies, succeeded=True, now=now_ts
                )
                enc_env = await self.db.user.encrypt(uid, m_vars, sql_session=sql_session)
                enc_sess = await self.db.user.encrypt(uid, m_cookies, sql_session=sql_session)
                patch: Dict[str, Any] = {"env": enc_env, "session": enc_sess, "mtime": now_ts}
                if t.get("disabled"):
                    patch.update(disabled=0, last_failed_count=0, next=now_ts + 5)
                await self.db.task.mod(t["id"], sql_session=sql_session, **patch)
                updated += 1
        return await self.finish({"ok": True, "updated_tasks": updated})


class SessionRecoverHandler(BaseHandler):
    def _verify(self) -> Dict[str, Any]:
        self.set_header("Cache-Control", "no-store")
        self.set_header("Content-Security-Policy", _RECOVER_CSP)
        token = self.get_argument("token", "")
        claims = _rs().verify_signed_session_token(token, expected_purpose="recover")
        if not claims or claims.get("tid") is None:
            raise tornado.web.HTTPError(403, reason="恢复链接签名无效或已过期")
        return claims

    async def get(self):
        claims = self._verify()
        task = await self.db.task.get(int(claims["tid"]))
        if not task or task["userid"] != int(claims["uid"]):
            raise tornado.web.HTTPError(404)
        tpl = await self.db.tpl.get(task["tplid"], fields=("id", "sitename", "siteurl"))
        return await self.render(
            "session_recover.html",
            token=self.get_argument("token", ""),
            task=task,
            tpl=tpl or {},
            saved=False,
        )

    async def post(self):
        claims = self._verify()
        uid = int(claims["uid"])
        tid = int(claims["tid"])
        task = await self.db.task.get(tid)
        if not task or task["userid"] != uid:
            raise tornado.web.HTTPError(404)
        tpl = await self.db.tpl.get(task["tplid"], fields=("id", "sitename", "siteurl")) or {}
        host = urlsplit(tpl.get("siteurl") or "").hostname or ""
        cookies = _parse_cookie_text(self.get_argument("cookie_header", ""), domain=host)
        access_token = self.get_argument("access_token", "").strip()
        now_ts = time.time()
        async with self.db.transaction() as sql_session:
            prior_vars = await self.db.user.decrypt(uid, task.get("env") or b"", sql_session=sql_session) if task.get("env") else {}
            prior_cookies = await self.db.user.decrypt(uid, task.get("session") or b"", sql_session=sql_session) if task.get("session") else []
            m_vars, m_cookies = _rs().RollingSessionJar.merge_atomic(
                prior_vars,
                prior_cookies,
                {"access_token": access_token} if access_token else {},
                cookies,
                succeeded=True,
                now=now_ts,
            )
            enc_env = await self.db.user.encrypt(uid, m_vars, sql_session=sql_session)
            enc_sess = await self.db.user.encrypt(uid, m_cookies, sql_session=sql_session)
            await self.db.task.mod(
                tid,
                env=enc_env,
                session=enc_sess,
                disabled=0,
                last_failed_count=0,
                next=now_ts + 5,
                sql_session=sql_session,
            )
        return await self.render(
            "session_recover.html",
            token=self.get_argument("token", ""),
            task=task,
            tpl=tpl,
            saved=True,
        )


handlers = [
    (r"/api/session/token", SessionTokenHandler),
    (r"/api/session/sync", SessionSyncHandler),
    (r"/session/recover", SessionRecoverHandler),
]

"""Tier 4 session synchronization API (MV3 extension) and signed recovery endpoints."""

from __future__ import annotations

import json
import re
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
    return th == dm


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


async def _replace_credentials(db, task, domain, updates, cookies, *, replace_cookies, resume):
    if task.get('browser_state'):
        raise tornado.web.HTTPError(409, '浏览器任务需在工作台恢复')
    uid = task['userid']
    now = time.time()
    updates['_credential_epoch'] = str(time.time_ns())
    async with db.transaction() as tx:
        prior = await db.user.decrypt(uid, task['env'], sql_session=tx) if task.get('env') else {}
        jar = await db.user.decrypt(uid, task['session'], sql_session=tx) if task.get('session') else []
        if replace_cookies:
            # A browser snapshot / recovery header replaces, rather than mixes with, the site's old login.
            jar = [c for c in jar if c.get('domain') and not _domain_matches(domain, c['domain'])]
        variables, jar = _rs().RollingSessionJar.merge_atomic(prior, jar, updates, cookies, succeeded=True, now=now)
        if replace_cookies:
            variables['cookie'] = '; '.join(f"{c['name']}={c['value']}" for c in jar
                                          if _domain_matches(domain, c.get('domain')) and c.get('path', '/') == '/')
        patch = {'env': await db.user.encrypt(uid, variables, sql_session=tx),
                 'session': await db.user.encrypt(uid, jar, sql_session=tx)}
        if resume:
            patch.update(disabled=0, last_failed_count=0, next=now + 5)
        expected = {k: task.get(k) for k in ('userid', 'tplid', 'mtime', 'init_env', 'env', 'session')}
        if await db.task.mod(task['id'], expected=expected, sql_session=tx, **patch) != 1:
            raise tornado.web.HTTPError(409, '任务已变更，请重新同步')


class SessionTokenHandler(BaseHandler):
    @tornado.web.authenticated
    async def post(self):
        self.set_header("Cache-Control", "no-store")
        uid = self.current_user["id"]
        ttl = 30 * 86400
        tok = _rs().create_signed_session_token(uid, None, purpose="ext_sync", ttl=ttl)
        return await self.finish({"ok": True, "token": tok, "expires_in": ttl})


class SessionSyncHandler(BaseHandler):
    def write_error(self, status_code, **kwargs):
        error = kwargs.get('exc_info', (None, None))[1]
        msg = error.log_message if isinstance(error, tornado.web.HTTPError) else None
        self.set_header('Cache-Control', 'no-store')
        self.finish({'ok': False, 'error': msg or '同步失败'})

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

        if not isinstance(body, dict):
            raise tornado.web.HTTPError(400, '请求必须是对象')
        uid = int(claims["uid"])
        domain = str(body.get("domain") or "").strip().lstrip(".").lower()
        cookies = body.get('cookies', [])
        task_id = body.get("task_id")

        if task_id is not None:
            if type(task_id) is not int or task_id <= 0:
                raise tornado.web.HTTPError(400, '无效任务 ID')
            task = await self.db.task.get(task_id)
            if not task or task["userid"] != uid:
                self.set_status(403)
                return await self.finish({"ok": False, "error": "无权操作指定任务"})
            tpl = await self.db.tpl.get(task["tplid"], fields=("id", "siteurl"))
            if not _domain_matches(urlsplit((tpl or {}).get("siteurl") or "").hostname, domain):
                raise tornado.web.HTTPError(400, '任务网站与同步域名不符')
            candidates = [task]
        else:
            if not domain:
                self.set_status(400)
                return await self.finish({"ok": False, "error": "缺少 domain 或 task_id"})
            all_tasks = await self.db.task.list(userid=uid, fields=('id', 'tplid'), limit=None)
            hosts = {}
            candidates = []
            for t in all_tasks or ():
                if t['tplid'] not in hosts:
                    tpl = await self.db.tpl.get(t['tplid'], fields=('id', 'siteurl'))
                    hosts[t['tplid']] = urlsplit((tpl or {}).get('siteurl') or '').hostname or ''
                if _domain_matches(hosts[t['tplid']], domain):
                    candidates.append(t)
                    if len(candidates) > 1:
                        raise tornado.web.HTTPError(409, '同站点有多个任务，请绑定具体任务 ID')
            if candidates:
                task = await self.db.task.get(candidates[0]['id'])
                if not task or task['userid'] != uid or task['tplid'] != candidates[0]['tplid']:
                    raise tornado.web.HTTPError(409, '任务已变更，请重新同步')
                candidates = [task]
        if not candidates:
            raise tornado.web.HTTPError(404, '未找到对应站点任务')
        if any(k in body and (not isinstance(body[k], str) or re.search(r'[\x00-\x1f\x7f]', body[k]))
               for k in ('access_token', 'refresh_token')):
            raise tornado.web.HTTPError(400, 'Token 格式无效')
        if not isinstance(cookies, list) or any(
            not isinstance(c, dict) or not isinstance(c.get('name'), str)
            or not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", c['name'])
            or not isinstance(c.get('value'), str) or re.search(r'[;\x00-\x1f\x7f]', c['value'])
            or not isinstance(c.get('path', '/'), str) or not c.get('path', '/').startswith('/')
            or not isinstance(c.get('domain', domain), str) or not _domain_matches(domain, c.get('domain', domain))
            for c in cookies
        ):
            raise tornado.web.HTTPError(400, 'Cookie 无效或不属于请求站点')
        cookies = [dict(c, domain=domain) for c in cookies]

        updates = {k: body[k].strip() for k in ('access_token', 'refresh_token') if isinstance(body.get(k), str) and body[k].strip()}
        snapshot = bool(cookies) or (body.get('cookie_snapshot') is True and body.get('cookies') == [])
        if not updates and not snapshot:
            raise tornado.web.HTTPError(400, '缺少凭据')
        task = candidates[0]
        await _replace_credentials(self.db, task, domain, updates, cookies, replace_cookies=snapshot,
                                   resume=task.get('disabled') and bool(cookies or updates))
        return await self.finish({'ok': True, 'updated_tasks': 1})


class SessionRecoverHandler(BaseHandler):
    def _verify(self) -> Dict[str, Any]:
        self.set_header("Cache-Control", "no-store")
        self.set_header("Content-Security-Policy", _RECOVER_CSP)
        token = self.get_argument("token", "")
        claims = _rs().verify_signed_session_token(token, expected_purpose="recover")
        if not claims or claims.get("tid") is None:
            raise tornado.web.HTTPError(403, '恢复链接签名无效或已过期')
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
        updates = {k: v for k, v in (("access_token", access_token), ("refresh_token", self.get_argument('refresh_token', '').strip()),
                                     ("cookie", self.get_argument('cookie_header', '').strip())) if v}
        if not updates or (updates.get('cookie') and (not host or not cookies)):
            raise tornado.web.HTTPError(400, '缺少有效凭据')
        await _replace_credentials(self.db, task, host, updates, cookies, replace_cookies=bool(cookies), resume=True)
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

#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-06 11:55:41
# pylint: disable=broad-exception-raised

import asyncio
import base64
import functools
import json
import os
import random
import re
import time
import traceback
import urllib.parse as urlparse
import zlib
from datetime import datetime
from io import BytesIO
from typing import Any, Dict, Iterable, Tuple
from weakref import WeakKeyDictionary

from jinja2.sandbox import SandboxedEnvironment as Environment
from tornado import httpclient, simple_httpclient
from tornado.escape import native_str
from tornado.httputil import HTTPHeaders

import config
from libs import cookie_utils, utils
from libs.log import Log
from libs.parse_url import parse_url
from libs.rolling_session import (
    _GLOBAL_AUTH_COORDINATOR,
    SigninStatus,
    classify_signin_outcome,
    compute_session_expires_at,
    merge_rfc6265_cookies,
    parse_set_cookie_header,
)
from libs.safe_eval import safe_eval
from libs.security import resolve_blocked_reason
from libs.signin_receipt import (
    collect_trial_known_values,
    receipt_log,
    sanitize_trial_error,
    site_signin_receipt,
)

logger_fetcher = Log("QD.Http.Fetcher").getlogger()
if config.use_pycurl:
    try:
        import pycurl  # type: ignore
    except ImportError as e:
        if config.display_import_warning:
            logger_fetcher.warning(
                'Import PyCurl module falied: "%s". \nTips: This warning message is only for prompting, it will not affect running of QD framework.',
                e,
            )
        pycurl = None
else:
    pycurl = None  # pylint: disable=invalid-name
local_host = f"http://{config.bind}:{config.port}".replace("0.0.0.0", "localhost")
NOT_RETRY_CODE = config.not_retry_code
_SLASH_RE = re.compile(r"^/(.*?)/([gimsu]*)$")


def _env_bool(name, default):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# [D #7] TLS 证书校验默认开启 (安全默认)。
# 兼容开关优先级: config.validate_cert > 环境变量 QD_VALIDATE_CERT > 默认 True。
# 模板可在 request 中显式设置 validate_cert=False, 仅对自签名站点放开。
DEFAULT_VALIDATE_CERT = getattr(config, "validate_cert", None)
if DEFAULT_VALIDATE_CERT is None:
    DEFAULT_VALIDATE_CERT = _env_bool("QD_VALIDATE_CERT", True)
DEFAULT_VALIDATE_CERT = bool(DEFAULT_VALIDATE_CERT)

# [D #38] _proxy 注入防护: 仅允许的代理 scheme 白名单。
ALLOWED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
_EMPTY_COOKIES = cookie_utils.CookieSession()
_MISSING = object()
_RESERVED_JINJA_NAMES = frozenset(
    {"_cookies", "loop", "true", "false", "none", "True", "False", "None", "self"}
)
_SHARED_AIO_SESSIONS: WeakKeyDictionary = WeakKeyDictionary()
_AIOHTTP_MOD = None
_DEFAULT_AIO_TIMEOUT = None


def _aiohttp():
    global _AIOHTTP_MOD, _DEFAULT_AIO_TIMEOUT
    if _AIOHTTP_MOD is None:
        import aiohttp as _aio
        _AIOHTTP_MOD = _aio
        _DEFAULT_AIO_TIMEOUT = _aio.ClientTimeout(
            connect=config.connect_timeout, total=config.request_timeout
        )
    return _AIOHTTP_MOD


@functools.lru_cache(maxsize=2048)
def _compile_regex(pattern: str, flags: int = 0):
    return re.compile(pattern, flags)


class Fetcher(object):
    def __init__(self, download_size_limit=config.download_size_limit):
        if pycurl:
            httpclient.AsyncHTTPClient.configure(
                "tornado.curl_httpclient.CurlAsyncHTTPClient"
            )
        else:
            httpclient.AsyncHTTPClient.configure(
                "tornado.simple_httpclient.SimpleAsyncHTTPClient",
                max_clients=512,
            )
        self.client = httpclient.AsyncHTTPClient()
        self.download_size_limit = download_size_limit
        self.jinja_env = Environment()
        self.jinja_env.globals = utils.jinja_globals
        self.jinja_env.globals.update(utils.jinja_inner_globals)
        self.jinja_env.filters.update(utils.jinja_globals)
        self._tpl_cache: Dict[str, Any] = {}
        self._aio_sessions = _SHARED_AIO_SESSIONS

    async def close(self) -> None:
        for sess in list(_SHARED_AIO_SESSIONS.values()):
            if not sess.closed:
                await sess.close()
        _SHARED_AIO_SESSIONS.clear()

    def _can_use_aiohttp(self, req, proxy) -> bool:
        return (
            not pycurl
            and not proxy
            and isinstance(self.client, simple_httpclient.SimpleAsyncHTTPClient)
            and 'fetch' not in self.client.__dict__
            and str(req.url).startswith(('http://', 'https://'))
        )

    def _get_aio_session(self):
        aio = _aiohttp()
        loop = asyncio.get_running_loop()
        sess = _SHARED_AIO_SESSIONS.get(loop)
        if sess is None or sess.closed:
            sess = aio.ClientSession(
                connector=aio.TCPConnector(limit=512),
                auto_decompress=True,
                cookie_jar=aio.DummyCookieJar(),
            )
            _SHARED_AIO_SESSIONS[loop] = sess
        return sess

    async def _fetch_aiohttp(self, req: httpclient.HTTPRequest) -> httpclient.HTTPResponse:
        aio = _aiohttp()
        sess = self._get_aio_session()

        t0 = time.perf_counter()
        if (
            req.connect_timeout == config.connect_timeout
            and req.request_timeout == config.request_timeout
        ):
            timeout = _DEFAULT_AIO_TIMEOUT
        else:
            timeout = aio.ClientTimeout(connect=req.connect_timeout, total=req.request_timeout)
        ssl_opt = None if req.validate_cert else False
        try:
            async with sess.request(
                req.method,
                req.url,
                headers=dict(req.headers) if req.headers else None,
                data=req.body,
                allow_redirects=False,
                ssl=ssl_opt,
                timeout=timeout,
            ) as resp:
                limit = self.download_size_limit or 0
                clen = resp.content_length
                # Reject uncompressed responses whose declared length exceeds limit; always stream when limit > 0
                # so compressed responses (e.g. gzip bombs) or lying Content-Length headers are halted per-chunk.
                if limit and clen is not None and not resp.headers.get("Content-Encoding") and clen > limit:
                    raise httpclient.HTTPError(599, message="Response body exceeds download_size_limit")
                if not limit:
                    body = await resp.read()
                else:
                    chunks = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > limit:
                            raise httpclient.HTTPError(599, message="Response body exceeds download_size_limit")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                hdrs = HTTPHeaders(resp.raw_headers and ((k.decode('latin-1'), v.decode('latin-1')) for k, v in resp.raw_headers) or resp.headers.items())
                response = httpclient.HTTPResponse(
                    request=req,
                    code=resp.status,
                    headers=hdrs,
                    buffer=BytesIO(body),
                    reason=resp.reason,
                    request_time=time.perf_counter() - t0,
                )
                if resp.status >= 300:
                    err = httpclient.HTTPError(resp.status, message=resp.reason, response=response)
                    response.error = err
                    raise err
                return response
        except httpclient.HTTPError:
            raise
        except (aio.ClientPayloadError, zlib.error, asyncio.TimeoutError, OSError) as exc:
            raise httpclient.HTTPError(599, message=str(exc) or type(exc).__name__) from exc
        except Exception as exc:
            raise httpclient.HTTPError(599, message=str(exc) or type(exc).__name__) from exc

    async def _fetch_websocket(self, req: httpclient.HTTPRequest) -> httpclient.HTTPResponse:
        aio = _aiohttp()
        parsed = parse_url(req.url)
        host = (parsed or {}).get("host") or ""
        blocked = resolve_blocked_reason(host)
        if blocked:
            raise httpclient.HTTPError(403, message=blocked)
        sess = self._get_aio_session()
        t0 = time.perf_counter()
        ws_timeout = min(float(req.request_timeout or config.request_timeout), 10.0)
        try:
            async with sess.ws_connect(
                req.url,
                headers=dict(req.headers) if req.headers else None,
                timeout=aio.ClientWSTimeout(ws_close=ws_timeout),
            ) as ws:
                if req.body:
                    payload = req.body.decode("utf-8", "replace") if isinstance(req.body, (bytes, bytearray)) else str(req.body)
                    await ws.send_str(payload)
                first = await asyncio.wait_for(ws.receive(), timeout=ws_timeout)
                if first.type == aio.WSMsgType.TEXT:
                    body_bytes = first.data.encode("utf-8")[:65536]
                elif first.type == aio.WSMsgType.BINARY:
                    body_bytes = bytes(first.data)[:65536]
                else:
                    body_bytes = b""
            return httpclient.HTTPResponse(
                request=req,
                code=200,
                headers=HTTPHeaders({"Content-Type": "application/json"}),
                buffer=BytesIO(body_bytes),
                reason="OK",
                request_time=time.perf_counter() - t0,
            )
        except httpclient.HTTPError:
            raise
        except Exception as exc:
            raise httpclient.HTTPError(599, message=str(exc) or type(exc).__name__) from exc

    def _render_str(self, s: str, env: Dict, _cookies) -> str:
        if not s or ("{{" not in s and "{%" not in s and "{#" not in s):
            return s
        # Fast pure-Python interpolation for plain {{ident}} or {{ident | upper/lower/trim}}.
        if "{%" not in s and "{#" not in s:
            parts = s.split("{{")
            out = [parts[0]]
            jinja_globals = self.jinja_env.globals
            fast_ok = True
            for seg in parts[1:]:
                end = seg.find("}}")
                if end == -1:
                    fast_ok = False
                    break
                inner = seg[:end].strip()
                flt = None
                if "|" in inner:
                    pipe_parts = inner.split("|")
                    if len(pipe_parts) != 2:
                        fast_ok = False
                        break
                    ident = pipe_parts[0].strip()
                    flt = pipe_parts[1].strip()
                    if flt not in ("upper", "lower", "trim"):
                        fast_ok = False
                        break
                else:
                    ident = inner
                if (
                    not ident
                    or not ident.isidentifier()
                    or ident in _RESERVED_JINJA_NAMES
                    or ident in jinja_globals
                ):
                    fast_ok = False
                    break
                val = env.get(ident, _MISSING)
                rendered_val = "" if val is _MISSING else str(val)
                if flt == "upper":
                    rendered_val = rendered_val.upper()
                elif flt == "lower":
                    rendered_val = rendered_val.lower()
                elif flt == "trim":
                    rendered_val = rendered_val.strip()
                out.append(rendered_val)
                out.append(seg[end + 2 :])
            if fast_ok:
                return "".join(out)
        tpl_obj = self._tpl_cache.get(s)
        if tpl_obj is None:
            tpl_obj = self.jinja_env.from_string(s)
            if len(self._tpl_cache) >= 512:
                self._tpl_cache.pop(next(iter(self._tpl_cache)))
            self._tpl_cache[s] = tpl_obj
        return tpl_obj.render(_cookies=_cookies, **env)

    def render(self, request, env, session=None):
        if not session:
            _cookies = _EMPTY_COOKIES
        elif isinstance(session, cookie_utils.CookieSession):
            _cookies = session
        else:
            _cookies = cookie_utils.CookieSession()
            _cookies.from_json(session)

        request = dict(request)
        headers_in = request.get("headers") or []
        cookies_in = request.get("cookies") or []
        request["headers"] = [dict(h) for h in headers_in]
        request["cookies"] = [dict(c) for c in cookies_in]

        def _render(obj, key):
            val = obj.get(key)
            if not val:
                return
            try:
                obj[key] = self._render_str(val, env, _cookies)
                return True
            except Exception as e:
                log_error = f"The error occurred when rendering template {key}: {val} \\r\\n {repr(e)}"
                raise httpclient.HTTPError(500, log_error)

        _render(request, "method")
        _render(request, "url")
        for header in request["headers"]:
            _render(header, "name")
            if pycurl and header["name"] and header["name"][0] == ":":
                header["name"] = header["name"][1:]
            _render(header, "value")
            hval = header["value"]
            if hval and not hval.isascii():
                header["value"] = utils.quote_chinese(hval)
        for cookie in request["cookies"]:
            _render(cookie, "name")
            _render(cookie, "value")
            cval = cookie["value"]
            if cval and not cval.isascii():
                cookie["value"] = utils.quote_chinese(cval)
        _render(request, "data")
        if isinstance(request.get("graphql"), dict):
            gql = request["graphql"]
            def _render_gql(val):
                if isinstance(val, str):
                    return self._render_str(val, env, _cookies)
                if isinstance(val, dict):
                    return {k: _render_gql(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [_render_gql(v) for v in val]
                return val
            payload = {"query": _render_gql(gql.get("query") or "")}
            if "variables" in gql and gql["variables"] is not None:
                payload["variables"] = _render_gql(gql["variables"])
            if gql.get("operationName"):
                payload["operationName"] = _render_gql(gql["operationName"])
            request["method"] = "POST"
            request["data"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if not any(h.get("name", "").lower() == "content-type" for h in request["headers"]):
                request["headers"].append({"name": "Content-Type", "value": "application/json"})
        return request

    def build_request(
        self,
        obj,
        download_size_limit=config.download_size_limit,
        connect_timeout=config.connect_timeout,
        request_timeout=config.request_timeout,
        proxy=None,
        curl_encoding=True,
        curl_content_length=True,
        validate_cert=None,
    ):
        if proxy is None:
            proxy = {}
        env = obj["env"]
        rule = obj["rule"]
        request = self.render(obj["request"], env["variables"], env["session"])

        # [D #7] 解析证书校验开关: 显式入参 > 模板 request 级 > 全局默认。
        if validate_cert is None:
            validate_cert = request.get("validate_cert")
        if validate_cert is None:
            validate_cert = obj.get("request", {}).get("validate_cert")
        if validate_cert is None:
            validate_cert = DEFAULT_VALIDATE_CERT
        validate_cert = bool(validate_cert)

        method = request["method"]
        url = request["url"]
        if str(url).startswith("api://"):
            url = str(url).replace("api:/", local_host, 1)

        headers = dict((e["name"], e["value"]) for e in request["headers"])
        cookies = dict((e["name"], e["value"]) for e in request["cookies"])
        data = request.get("data")
        if method == "GET" and not str(url).startswith(("ws://", "wss://")):
            data = None
        elif method == "POST":
            data = request.get("data", "")

        def set_curl_callback(curl):
            def size_limit(download_size, downloaded, upload_size, uploaded):  # pylint: disable=unused-argument
                if download_size and download_size > download_size_limit:
                    return 1
                if downloaded > download_size_limit:
                    return 1
                return 0

            if pycurl:
                if not curl_encoding:
                    try:
                        curl.unsetopt(pycurl.ENCODING)
                    except Exception as e:
                        logger_fetcher.debug("unsetopt pycurl.ENCODING failed: %s", e)
                if not curl_content_length:
                    try:
                        if headers.get("content-length"):
                            headers.pop("content-length")
                            curl.setopt(
                                pycurl.HTTPHEADER,
                                [
                                    f"{native_str(k)}: {native_str(v)}"
                                    for k, v in HTTPHeaders(headers).get_all()
                                ],
                            )
                    except Exception as e:
                        logger_fetcher.debug(
                            "unsetopt pycurl.CONTENT_LENGTH failed: %s", e
                        )
                if config.dns_server:
                    curl.setopt(pycurl.DNS_SERVERS, config.dns_server)
                curl.setopt(pycurl.NOPROGRESS, 0)
                curl.setopt(pycurl.PROGRESSFUNCTION, size_limit)
                curl.setopt(pycurl.CONNECTTIMEOUT, int(connect_timeout))
                curl.setopt(pycurl.TIMEOUT, int(request_timeout))
                if proxy:
                    if proxy.get("scheme", "") == "socks5":
                        curl.setopt(pycurl.PROXYTYPE, pycurl.PROXYTYPE_SOCKS5)
                    elif proxy.get("scheme", "") == "socks5h":
                        curl.setopt(pycurl.PROXYTYPE, pycurl.PROXYTYPE_SOCKS5_HOSTNAME)
            return curl

        req = httpclient.HTTPRequest(
            url=url,
            method=method,
            headers=headers,
            body=data,
            follow_redirects=False,
            max_redirects=0,
            decompress_response=True,
            allow_nonstandard_methods=True,
            allow_ipv6=True,
            prepare_curl_callback=set_curl_callback,
            validate_cert=validate_cert,
            connect_timeout=connect_timeout,
            request_timeout=request_timeout,
        )

        if req.headers.get("cookie"):
            req.headers["Cookie"] = req.headers.pop("cookie")
        has_header_cookie = bool(req.headers.get("Cookie"))
        has_env_session = bool(env["session"])
        if not has_header_cookie and not has_env_session and not cookies:
            env["session"] = _EMPTY_COOKIES
        else:
            session = cookie_utils.CookieSession()
            if has_header_cookie:
                session.update(
                    dict(
                        x.strip().split("=", 1)
                        for x in req.headers["Cookie"].split(";")
                        if "=" in x
                    )
                )
            if isinstance(env["session"], cookie_utils.CookieSession):
                session.from_json(env["session"].to_json())
            elif has_env_session:
                session.from_json(env["session"])
            if cookies:
                session.update(cookies)
            cookie_header = session.get_cookie_header(req)
            if cookie_header:
                req.headers["Cookie"] = cookie_header
            env["session"] = session

        if proxy and pycurl:
            if not config.proxy_direct_mode:
                for key in proxy:
                    if key != "scheme":
                        setattr(req, f"proxy_{key}", proxy[key])
            elif config.proxy_direct_mode == "regexp":
                if not re.compile(config.proxy_direct).search(req.url):
                    for key in proxy:
                        if key != "scheme":
                            setattr(req, f"proxy_{key}", proxy[key])
            elif config.proxy_direct_mode == "url":
                if utils.urlmatch(req.url) not in config.proxy_direct.split("|"):
                    for key in proxy:
                        if key != "scheme":
                            setattr(req, f"proxy_{key}", proxy[key])

        return req, rule, env

    @staticmethod
    def response2har(response):
        request = response.request

        def build_headers(headers):
            result = []
            if headers and isinstance(headers, HTTPHeaders):
                for k, v in headers.get_all():
                    result.append(dict(name=k, value=v))
            return result

        def build_request(request):
            url = urlparse.urlparse(request.url)
            ret = dict(
                method=request.method,
                url=request.url,
                httpVersion="HTTP/1.1",
                headers=build_headers(request.headers),
                queryString=[
                    {"name": n, "value": v} for n, v in urlparse.parse_qsl(url.query)
                ],
                cookies=[
                    {"name": n, "value": v}
                    for n, v in urlparse.parse_qsl(request.headers.get("cookie", ""))
                ],
                headersSize=-1,
                bodySize=len(request.body) if request.body else 0,
            )
            if request.body:
                if isinstance(request.body, bytes):
                    request._body = request.body.decode()  # pylint: disable=protected-access
                ret["postData"] = dict(
                    mimeType=request.headers.get("content-type"),
                    text=request.body,
                )
                if (
                    ret["postData"]["mimeType"]
                    and "application/x-www-form-urlencoded"
                    in ret["postData"]["mimeType"]
                ):
                    ret["postData"]["params"] = [
                        {"name": n, "value": v}
                        for n, v in urlparse.parse_qsl(request.body)
                    ]
                    try:
                        _ = json.dumps(ret["postData"]["params"])
                    except UnicodeDecodeError as e:
                        logger_fetcher.error(
                            "params encoding error: %s",
                            e,
                            exc_info=config.traceback_print,
                        )
                        del ret["postData"]["params"]

            return ret

        def build_response(response):
            cookies = cookie_utils.CookieSession()
            cookies.extract_cookies_to_jar(response.request, response)

            encoding = utils.find_encoding(response.body, response.headers)
            if not response.headers.get("content-type"):
                response.headers["content-type"] = "text/plain"
            if "charset=" not in response.headers.get("content-type", ""):
                response.headers["content-type"] += "; charset=" + encoding

            return dict(
                status=response.code,
                statusText=response.reason,
                headers=build_headers(response.headers),
                cookies=cookies.to_json(),
                content=dict(
                    size=len(response.body),
                    mimeType=response.headers.get("content-type"),
                    text=base64.b64encode(response.body).decode("ascii"),
                    decoded=utils.decode(response.body, response.headers),
                ),
                redirectURL=response.headers.get("Location"),
                headersSize=-1,
                bodySize=-1,
            )

        entry = dict(
            startedDateTime=datetime.now().isoformat(),
            time=response.request_time,
            request=build_request(request),
            response=build_response(response),
            cache={},
            timings=response.time_info,
            connections="0",
            pageref="page_0",
        )
        if response.body and "image" in response.headers.get("content-type"):
            entry["response"]["content"]["decoded"] = base64.b64encode(
                response.body
            ).decode("ascii")
        return entry

    def run_rule(self, response, rule, env, *, assertion_result=None):
        success = True
        msg = ""

        content = [
            -1,
        ]

        def getdata(_from):
            if _from == "content":
                if content[0] == -1:
                    if response.headers and isinstance(response.headers, HTTPHeaders):
                        decoded = utils.decode(
                            response.body, headers=response.headers
                        )
                    else:
                        decoded = utils.decode(response.body)
                    # [P1 #35] 非法 charset 等导致 decode 返回 None 时回退,
                    # 避免后续 re.search(None) 抛 TypeError 被误判为请求失败。
                    if decoded is None:
                        try:
                            decoded = (response.body or b"").decode("latin-1", "replace")
                        except Exception:
                            decoded = ""
                    ctype = (response.headers.get("Content-Type") or "").lower()
                    if "text/event-stream" in ctype and "data:" in decoded:
                        events = [ln[5:].lstrip() for ln in decoded.splitlines() if ln.startswith("data:")]
                        if events:
                            decoded = decoded + "\n" + "\n".join(events)
                    content[0] = decoded
                if "content-type" in response.headers:
                    if "image" in response.headers.get("content-type"):
                        return base64.b64encode(response.body).decode("utf8")
                return content[0]
            elif _from == "status":
                return f"{response.code}"
            elif _from.startswith("header-"):
                _from = _from[7:]
                return response.headers.get(_from, "")
            elif _from == "header":
                try:
                    if hasattr(response, "headers") and isinstance(
                        response.headers, HTTPHeaders
                    ):
                        return "\n".join(
                            [
                                f"{key}: {value}"
                                for key, value in response.headers.get_all()
                            ]
                        )
                    return "\n".join(
                        [
                            f"{key}: {value}"
                            for key, value in response.headers._dict.items()
                        ]
                    )  # pylint: disable=protected-access
                except Exception as e:
                    logger_fetcher.error(
                        "Run rule failed: %s", str(e), exc_info=config.traceback_print
                    )
                try:
                    return json.dumps(response.headers._dict)  # pylint: disable=protected-access
                except Exception as e:
                    logger_fetcher.error(
                        "Run rule failed: %s", str(e), exc_info=config.traceback_print
                    )
            else:
                return ""
            # 兜底: 任何分支都不应返回 None, 否则 re.search 会抛 TypeError。
            return ""

        session = env["session"]
        if not session:
            _cookies = _EMPTY_COOKIES
        elif isinstance(session, cookie_utils.CookieSession):
            _cookies = session
        else:
            _cookies = cookie_utils.CookieSession()
            _cookies.from_json(session)

        def _match_one(r):
            raw = r.get("re")
            if not raw:
                return False
            rendered = self._render_str(raw, env["variables"], _cookies)
            if not rendered:
                return False
            data = getdata(r.get("from") or "content")
            if data is None:
                data = ""
            return bool(_compile_regex(rendered).search(data))

        def _eval_assert(r):
            # 成功断言用: 求值失败 -> 视为未命中(fail-closed: 无法确认成功即不算成功, 不误报)。
            try:
                return _match_one(r)
            except Exception as e:
                logger_fetcher.error(
                    "Run rule success-assert failed: %s", str(e),
                    exc_info=config.traceback_print,
                )
                return False

        def _eval_failed_assert(r):
            # 失败断言用: 求值失败 -> 视为"命中失败"(fail-closed: 无法确认"没失败"就当失败, 不放过
            # 登录页/错误页, Codex#3)。旧 master 里断言渲染报错会抛出使整步失败, 语义与此等价。
            try:
                return _match_one(r)
            except Exception as e:
                logger_fetcher.error(
                    "Run rule failed-assert eval error, treating as MATCH(fail): %s", str(e),
                    exc_info=config.traceback_print,
                )
                return True

        # [A] 成功断言判定:
        # - content 类断言之间维持 OR (任一命中即视为内容成功);
        # - status 类断言只能作前置条件, 不能独立构成成功;
        # - 二者同时存在时取 AND (status 命中后仍需 content 成功断言)。
        success_asserts = rule.get("success_asserts") or []
        content_asserts = [r for r in success_asserts if r.get("from") != "status"]
        status_asserts = [r for r in success_asserts if r.get("from") == "status"]

        content_ok = None
        if content_asserts:
            content_ok = any(_eval_assert(r) for r in content_asserts)
        status_ok = None
        if status_asserts:
            status_ok = any(_eval_assert(r) for r in status_asserts)

        if content_asserts and status_asserts:
            success_by_assert = bool(content_ok and status_ok)
        elif content_asserts:
            success_by_assert = bool(content_ok)
        elif status_asserts:
            success_by_assert = bool(status_ok)
        else:
            success_by_assert = None  # 未配置成功断言, 无明确成功证据

        if success_by_assert is True:
            success = True
            msg = ""
        elif success_by_assert is False:
            success = False
            if content_asserts and not content_ok:
                failed_item = content_asserts[0]
            elif status_asserts and not status_ok:
                failed_item = status_asserts[0]
            else:
                failed_item = success_asserts[0] if success_asserts else None
            if failed_item is not None:
                msg = f"Fail assert: {json.dumps(failed_item, ensure_ascii=False)} from success_asserts"
            else:
                msg = "Fail assert from success_asserts"

        # [A] 错误响应强制判失败: 当响应为传输错误或 status>=400, 且无明确成功断言
        # 命中时, 不得默认成功 (旧逻辑 success 初值 True 会误判)。
        # 注意: tornado 对 3xx 重定向也会设置 response.error, 此处用 code 区分,
        # 避免误杀依赖 302 的登录类模板。
        _code = response.code or 0
        response_failed = _code >= 400 or (
            response.error is not None and not (300 <= _code < 400)
        )
        if response_failed and success_by_assert is not True:
            success = False
            if not msg:
                msg = (
                    f"Response failed without matching success assert "
                    f"(code={response.code}, error={response.error or response.reason})"
                )

        failed_match = False
        for r in rule.get("failed_asserts") or "":
            if _eval_failed_assert(r):
                success = False
                failed_match = True
                # 消息带上渲染后的断言文本(而非原始 {{ }}), 便于 worker 的瞬时错误分类看到实际
                # 命中的内容(如 {{err}} -> "service unavailable"), 否则会漏判瞬时错误(Codex#4)。
                try:
                    shown = dict(r)
                    shown["re"] = self._render_str(r.get("re", ""), env["variables"], _cookies)
                except Exception:
                    shown = r
                msg = f"Fail assert: {json.dumps(shown, ensure_ascii=False)} from failed_asserts"
                break
        if assertion_result is not None:
            assertion_result.update(content=content_ok, status=status_ok, failed=failed_match)

        # [reliability] 弱判定可见化: 本步判"成功"却没有任何"内容成功断言"命中(仅凭 HTTP 状态,
        # 或整个 step 无成功断言) -> 过期会话/错误页极易被记为签到成功。默认仅告警(不改判定,
        # 保持向后兼容, 见 test_*_no_asserts_is_success / status_only_*); 打开 REQUIRE_SUCCESS_ASSERT
        # 后, 对这类"无正向证据的成功"判失败。
        if success and not content_asserts:
            logger_fetcher.warning(
                "run_rule: 步骤判成功但无内容成功断言(from=%s, code=%s), 过期会话/错误页可能被误判为成功; "
                "建议为该步补一条 content success_assert(如 '签到成功')。",
                "status-only" if status_asserts else "none",
                response.code,
            )
            if getattr(config, "require_success_assert", False):
                success = False
                if not msg:
                    msg = ("无内容成功断言命中(仅凭 HTTP 状态判定), REQUIRE_SUCCESS_ASSERT 已开启, "
                           "按严格模式判失败")

        if (
            not success
            and msg
            and (response.error or (response.reason and str(response.reason) != "OK"))
        ):
            msg += f", \\r\\nResponse Error : {response.error or response.reason}"

        for r in rule.get("extract_variables") or "":
            pattern = r["re"]
            flags = 0
            find_all = False

            re_m = _SLASH_RE.match(pattern) if pattern.startswith("/") else None
            if re_m:
                pattern = re_m.group(1)
                if "g" in re_m.group(2):
                    find_all = True  # 全局匹配
                if "i" in re_m.group(2):
                    flags |= re.I  # 使匹配对大小写不敏感
                if "m" in re_m.group(2):
                    flags |= re.M  # 多行匹配，影响 ^ 和 $
                if "s" in re_m.group(2):
                    flags |= re.S  # 使 . 匹配包括换行在内的所有字符
                if "u" in re_m.group(2):
                    flags |= (
                        re.U
                    )  # 根据Unicode字符集解析字符。这个标志影响 \w, \W, \b, \B.
                if "x" in re_m.group(2):
                    pass  # flags |= re.X # 该标志通过给予你更灵活的格式以便你将正则表达式写得更易于理解。暂不启用

            _from = r.get("from") or "content"
            if find_all:
                try:
                    env["variables"][r["name"]] = _compile_regex(pattern, flags).findall(
                        getdata(_from)
                    )
                except Exception as e:
                    # [no-swallow] 不把正则/提取异常当作变量值塞给下游请求(旧 =str(e) 会把
                    # "unterminated subpattern" 之类当 token 发出, 造成误导性下游失败/静默假成功);
                    # 记 warning 并留空缺失, 让"变量未提取到"在后续步骤自然暴露。
                    logger_fetcher.warning(
                        "extract_variables '%s' failed (find_all, pattern=%r): %s",
                        r.get("name"), pattern, e, exc_info=config.traceback_print,
                    )
            else:
                try:
                    m = _compile_regex(pattern, flags).search(getdata(_from))
                    if m:
                        if m.groups():
                            m = m.groups()[0]
                        else:
                            m = m.group(0)
                        env["variables"][r["name"]] = m
                except Exception as e:
                    logger_fetcher.warning(
                        "extract_variables '%s' failed (pattern=%r): %s",
                        r.get("name"), pattern, e, exc_info=config.traceback_print,
                    )
        return success, msg

    @staticmethod
    def tpl2har(tpl):
        def build_request(en):
            url = urlparse.urlparse(en["request"]["url"])
            request = dict(
                method=en["request"]["method"],
                url=en["request"]["url"],
                httpVersion="HTTP/1.1",
                headers=[
                    {"name": x["name"], "value": x["value"], "checked": True}
                    for x in en["request"].get("headers", [])
                ],
                queryString=[
                    {"name": n, "value": v} for n, v in urlparse.parse_qsl(url.query)
                ],
                cookies=[
                    {"name": x["name"], "value": x["value"], "checked": True}
                    for x in en["request"].get("cookies", [])
                ],
                headersSize=-1,
                bodySize=len(en["request"].get("data"))
                if en["request"].get("data")
                else 0,
            )
            if en["request"].get("data"):
                request["postData"] = dict(
                    mimeType=en["request"].get("mimeType"),
                    text=en["request"].get("data"),
                )
                if (
                    request["postData"]["mimeType"]
                    and "application/x-www-form-urlencoded"
                    in request["postData"]["mimeType"]
                ):
                    params = [
                        {"name": x[0], "value": x[1]}
                        for x in urlparse.parse_qsl(en["request"]["data"], True)
                    ]
                    request["postData"]["params"] = params
                    try:
                        _ = json.dumps(request["postData"]["params"])
                    except UnicodeDecodeError as e:
                        logger_fetcher.error(
                            "params encoding error: %s",
                            e,
                            exc_info=config.traceback_print,
                        )
                        del request["postData"]["params"]
            return request

        entries = []
        for en in tpl:
            entry = dict(
                checked=True,
                startedDateTime=datetime.now().isoformat(),
                time=1,
                request=build_request(en),
                response={},
                cache={},
                timings={},
                connections="0",
                pageref="page_0",
                success_asserts=en.get("rule", {}).get("success_asserts", []),
                failed_asserts=en.get("rule", {}).get("failed_asserts", []),
                extract_variables=en.get("rule", {}).get("extract_variables", []),
            )
            if en.get("rule", {}).get("signin_receipt") is True:
                entry["signin_receipt"] = True
            entries.append(entry)
        return dict(
            log=dict(
                creator=dict(name="binux", version="QD"),
                entries=entries,
                pages=[],
                version="1.2",
            )
        )

    async def build_response(
        self,
        obj,
        proxy=None,
        curl_encoding=config.curl_encoding,
        curl_content_length=config.curl_length,
        empty_retry=config.empty_retry,
    ):
        if proxy is None:
            proxy = {}
        try:
            req, rule, env = self.build_request(
                obj,
                download_size_limit=self.download_size_limit,
                proxy=proxy,
                curl_encoding=curl_encoding,
                curl_content_length=curl_content_length,
            )
            if str(req.url).startswith(("ws://", "wss://")):
                response = await self._fetch_websocket(req)
            elif self._can_use_aiohttp(req, proxy):
                response = await self._fetch_aiohttp(req)
            else:
                response = await self.client.fetch(req)
            logger_fetcher.debug(
                "%d %s %s %.2fms",
                response.code,
                response.request.method,
                response.request.url,
                1000.0 * response.request_time,
            )
        except httpclient.HTTPError as e:
            try:
                if config.allow_retry and pycurl:
                    if e.__dict__.get("errno", "") == 61:
                        logger_fetcher.warning(
                            "%s %s [Warning] %s -> Try to retry!",
                            req.method,
                            req.url,
                            e,
                        )
                        req, rule, env = self.build_request(
                            obj,
                            download_size_limit=self.download_size_limit,
                            proxy=proxy,
                            curl_encoding=False,
                            curl_content_length=curl_content_length,
                        )
                        e.response = await self.client.fetch(req)
                    elif (
                        e.code == 400
                        and e.message == "Bad Request"
                        and req
                        and req.headers.get("content-length")
                    ):
                        logger_fetcher.warning(
                            "%s %s [Warning] %s -> Try to retry!",
                            req.method,
                            req.url,
                            e,
                        )
                        req, rule, env = self.build_request(
                            obj,
                            download_size_limit=self.download_size_limit,
                            proxy=proxy,
                            curl_encoding=curl_encoding,
                            curl_content_length=False,
                        )
                        e.response = await self.client.fetch(req)
                    elif e.code not in NOT_RETRY_CODE or (
                        empty_retry and not e.response
                    ):
                        try:
                            logger_fetcher.warning(
                                "%s %s [Warning] %s -> Try to retry!",
                                req.method,
                                req.url,
                                e,
                            )
                            client = simple_httpclient.SimpleAsyncHTTPClient()
                            e.response = await client.fetch(req)
                        except Exception as e0:
                            # [P2 #37] e.response 是 HTTPResponse 对象, 不能直接 .replace,
                            # 否则 AttributeError 会被外层 finally 吞掉而丢失诊断日志; 先 str()。
                            logger_fetcher.error(
                                (e.message and str(e.message).replace("\\r\\n", "\r\n"))
                                or (
                                    e.response
                                    and str(e.response).replace("\\r\\n", "\r\n")
                                )
                                or e0,
                                exc_info=config.traceback_print,
                            )
                    else:
                        try:
                            logger_fetcher.warning(
                                "%s %s [Warning] %s", req.method, req.url, e
                            )
                        except Exception as e0:
                            # [P2 #37] e.response 是 HTTPResponse 对象, 不能直接 .replace,
                            # 否则 AttributeError 会被外层 finally 吞掉而丢失诊断日志; 先 str()。
                            logger_fetcher.error(
                                (e.message and str(e.message).replace("\\r\\n", "\r\n"))
                                or (
                                    e.response
                                    and str(e.response).replace("\\r\\n", "\r\n")
                                )
                                or e0,
                                exc_info=config.traceback_print,
                            )
                else:
                    logger_fetcher.warning("%s %s [Warning] %s", req.method, req.url, e)
            finally:
                if "req" not in locals().keys():
                    tmp = {"env": obj["env"], "rule": obj["rule"]}
                    tmp["request"] = {
                        "method": "GET",
                        "url": "api://util/unicode?content=",
                        "headers": [],
                        "cookies": [],
                    }
                    req, rule, env = self.build_request(tmp)
                    e.response = httpclient.HTTPResponse(
                        request=req,
                        code=e.code,
                        reason=e.message,
                        buffer=BytesIO(str(e).encode()),
                    )
                if not e.response:
                    if config.traceback_print:
                        traceback.print_exc()
                    e.response = httpclient.HTTPResponse(
                        request=req,
                        code=e.code,
                        reason=e.message,
                        buffer=BytesIO(str(e).encode()),
                    )
                return (
                    rule,
                    env,
                    e.response,
                )  # TODO # pylint: disable=return-in-finally,lost-exception
        return rule, env, response

    async def fetch(
        self,
        obj,
        proxy=None,
        curl_encoding=config.curl_encoding,
        curl_content_length=config.curl_length,
        empty_retry=config.empty_retry,
        *,
        assertion_result=None,
    ):
        """
        obj = {
          request: {
            method:
            url:
            headers: [{name: , value: }, ]
            cookies: [{name: , value: }, ]
            data:
          }
          rule: {
            success_asserts: [{re: , from: 'content'}, ]
            failed_asserts: [{re: , from: 'content'}, ]
            extract_variables: [{name: , re:, from: 'content'}, ]
          }
          env: {
            variables: {
              name: value
            }
            session: [
            ]
          }
        }
        """
        if proxy is None:
            proxy = {}

        rule, env, response = await self.build_response(
            obj, proxy, curl_encoding, curl_content_length, empty_retry
        )

        if env["session"] is _EMPTY_COOKIES and (
            "Set-Cookie" in response.headers or "Set-Cookie2" in response.headers
        ):
            env["session"] = cookie_utils.CookieSession()
        raw_set_cookies = (
            list(response.headers.get_list("Set-Cookie"))
            if hasattr(response.headers, "get_list")
            else []
        )
        effective_url = str(getattr(response, "effective_url", None) or response.request.url)
        if raw_set_cookies and isinstance(env, dict):
            existing = list(env.get("_last_set_cookies") or [])
            existing.extend((hdr, effective_url) for hdr in raw_set_cookies)
            deduped: Dict[Any, Any] = {}
            for idx, item in enumerate(existing):
                if isinstance(item, (tuple, list)) and len(item) == 2:
                    raw_hdr, hdr_url = item
                else:
                    raw_hdr, hdr_url = item, effective_url
                parsed = parse_set_cookie_header(raw_hdr, request_url=str(hdr_url or ""))
                ck_key: Any = (
                    (parsed["domain"].lstrip("."), parsed["path"], parsed["name"])
                    if parsed is not None
                    else ("_raw", idx)
                )
                deduped.pop(ck_key, None)
                deduped[ck_key] = item
            env["_last_set_cookies"] = list(deduped.values())[-256:]
        if env["session"] is not _EMPTY_COOKIES:
            env["session"].extract_cookies_to_jar(response.request, response)
            if raw_set_cookies:
                cleaned = merge_rfc6265_cookies(
                    env["session"].to_json() if hasattr(env["session"], "to_json") else env["session"],
                    set_cookie_headers=raw_set_cookies,
                    request_url=effective_url,
                )
                rebuilt = cookie_utils.CookieSession()
                rebuilt.from_json(cleaned)
                env["session"] = rebuilt
        if assertion_result is None:
            success, msg = self.run_rule(response, rule, env)
        else:
            success, msg = self.run_rule(response, rule, env, assertion_result=assertion_result)
        receipt = None
        if success and rule.get("signin_receipt") is True and not any(
            item.get("name") == "__log__" for item in rule.get("extract_variables") or []
        ):
            receipt = site_signin_receipt(response, obj["request"]["url"])
            if receipt["outcome"] == "failed":
                success = False
                msg = receipt["message"]
            elif receipt["outcome"] in ("signed_in", "already_signed") or not env["variables"].get("__log__"):
                env["variables"]["__log__"] = receipt_log(receipt)

        body_preview = ""
        try:
            body_preview = (response.body or b"")[:8192].decode("utf-8", "ignore")
        except Exception:
            pass
        signin_status = classify_signin_outcome(
            success,
            getattr(response, "code", None),
            msg or "",
            body_preview,
            receipt=receipt,
        )
        if not success and signin_status == SigninStatus.ALREADY_SIGNED and rule.get("allow_already_signed", False):
            success = True
            msg = "今日已签到（幂等通过）"
            env["variables"].setdefault("__log__", msg)

        return {
            "success": success,
            "status": signin_status,
            "response": response,
            "env": env,
            "msg": msg,
        }

    FOR_START = re.compile(
        r"{%\s*for\s+(\w+)\s+in\s+(\w+|list\([\s\S]*\)|range\([\s\S]*\))\s*%}"
    )
    IF_START = re.compile(r"{%\s*if\s+(.+)\s*%}")
    WHILE_START = re.compile(r"{%\s*while\s+(.+)\s*%}")
    ELSE_START = re.compile(r"{%\s*else\s*%}")
    PARSE_END = re.compile(r"{%\s*end(for|if|while)\s*%}")

    def parse(self, tpl):
        stmt_stack = []

        def __append(entry):
            if stmt_stack[-1]["type"] == "if":
                stmt_stack[-1][stmt_stack[-1]["parse"]].append(entry)
            elif stmt_stack[-1]["type"] == "for" or stmt_stack[-1]["type"] == "while":
                stmt_stack[-1]["body"].append(entry)

        for i, entry in enumerate(tpl):
            if "type" in entry:
                yield entry
            elif self.FOR_START.match(entry["request"]["url"]):
                m = self.FOR_START.match(entry["request"]["url"])
                stmt_stack.append(
                    {
                        "type": "for",
                        "target": m.group(1),
                        "from": m.group(2),
                        "body": [],
                        "idx": entry["idx"],
                    }
                )
            elif self.WHILE_START.match(entry["request"]["url"]):
                m = self.WHILE_START.match(entry["request"]["url"])
                stmt_stack.append(
                    {
                        "type": "while",
                        "condition": m.group(1),
                        "body": [],
                        "idx": entry["idx"],
                    }
                )
            elif self.IF_START.match(entry["request"]["url"]):
                m = self.IF_START.match(entry["request"]["url"])
                stmt_stack.append(
                    {
                        "type": "if",
                        "condition": m.group(1),
                        "parse": "true",
                        "true": [],
                        "false": [],
                        "idx": entry["idx"],
                    }
                )
            elif self.ELSE_START.match(entry["request"]["url"]):
                stmt_stack[-1]["parse"] = "false"
            elif self.PARSE_END.match(entry["request"]["url"]):
                m = self.PARSE_END.match(entry["request"]["url"])
                entry_type = stmt_stack and stmt_stack[-1]["type"]
                if entry_type == "for" or entry_type == "if" or entry_type == "while":
                    if m.group(1) != entry_type:
                        raise Exception(
                            f'Failed at {i + 1}/{len(tpl)} end tag \\r\\nError: End tag should be "end{stmt_stack[-1]["type"]}", but "end{m.group(1)}"'
                        )
                    entry = stmt_stack.pop()
                    if stmt_stack:
                        __append(entry)
                    else:
                        yield entry
            elif stmt_stack:
                __append(
                    {
                        "type": "request",
                        "entry": entry,
                    }
                )
            else:
                yield {
                    "type": "request",
                    "entry": entry,
                }

        while stmt_stack:
            yield stmt_stack.pop()

    async def do_fetch(
        self,
        tpl,
        env,
        proxies=config.proxies,
        request_limit=config.task_request_limit,
        tpl_length=0,
        *,
        observe_step=None,
        _refresh_attempted=False,
    ) -> Tuple[Dict, int]:
        """
        do a fetch of hole tpl
        """
        if proxies:
            proxy = random.choice(proxies)
        else:
            proxy = {}

        # 顶层调用(tpl_length 未初始化)才做"整模板零请求"防空跑判定; for/while/if 的递归调用
        # 会带着非 0 的 tpl_length 进来, 不参与该判定。空模板 tpl=[] 也应被判空跑(Codex#6),
        # 故不再要求 len(tpl)>0。
        top_level = tpl_length == 0
        start_limit = request_limit

        def _scope_key(cur_env: Dict) -> str:
            v = cur_env.get("variables") if isinstance(cur_env, dict) else {}
            if not isinstance(v, dict):
                return f"anon:{id(cur_env)}"
            uid = v.get("_userid") or "0"
            if v.get("_account_group"):
                return f"{uid}:{v['_account_group']}"
            if v.get("_task_id"):
                return f"{uid}:task:{v['_task_id']}"
            return f"anon:{id(cur_env)}"

        async def _run_lifecycle_recovery(cur_env: Dict, *, force: bool = False) -> Tuple[Dict, int]:
            nonlocal request_limit
            p_list = [proxy] if proxy else proxies

            async def _do_refresh(cand_env: Dict) -> Dict:
                nonlocal request_limit
                ref_env, request_limit = await self.do_fetch(
                    cand_env["refresh_flow"],
                    cand_env,
                    proxies=p_list,
                    request_limit=request_limit,
                    tpl_length=0,
                    _refresh_attempted=True,
                )
                return ref_env

            async def _do_relogin(cand_env: Dict) -> Dict:
                nonlocal request_limit
                rel_env, request_limit = await self.do_fetch(
                    cand_env["relogin_flow"],
                    cand_env,
                    proxies=p_list,
                    request_limit=request_limit,
                    tpl_length=0,
                    _refresh_attempted=True,
                )
                return rel_env

            updated_env, _ = await _GLOBAL_AUTH_COORDINATOR.refresh_or_relogin(
                _scope_key(cur_env),
                cur_env,
                run_refresh=_do_refresh if cur_env.get("refresh_flow") else None,
                run_relogin=_do_relogin if cur_env.get("relogin_flow") else None,
                skew_window=float((cur_env.get("variables") or {}).get("_skew_window", 300)),
                force=force,
            )
            return updated_env, request_limit

        if (
            top_level
            and not _refresh_attempted
            and isinstance(env, dict)
            and (env.get("refresh_flow") or env.get("relogin_flow"))
        ):
            vmap = env.get("variables") or {}
            sess_list = (
                env["session"].to_json()
                if hasattr(env.get("session"), "to_json")
                else (env.get("session") or [])
            )
            exp_ts = compute_session_expires_at(vmap, sess_list)
            skew = float(vmap.get("_skew_window", 300))
            if exp_ts is not None and time.time() >= exp_ts - skew:
                env, request_limit = await _run_lifecycle_recovery(env, force=True)

        if tpl_length == 0 and len(tpl) > 0:
            tpl_length = len(tpl)
            for i, entry in enumerate(tpl):
                entry["idx"] = i + 1

        for i, block in enumerate(self.parse(tpl)):
            if request_limit <= 0:
                raise Exception("request limit")
            elif block["type"] == "for":
                support_enum = False
                _from_var = block["from"]
                _from = env["variables"].get(_from_var, [])
                try:
                    if (
                        isinstance(_from_var, str)
                        and _from_var.startswith("list(")
                        or _from_var.startswith("range(")
                    ):
                        _from = safe_eval(_from_var, env["variables"])
                    if not isinstance(_from, Iterable):
                        raise Exception("for循环只支持可迭代类型及变量")
                    support_enum = True
                except Exception as e:
                    if config.debug:
                        logger_fetcher.exception(e)
                if support_enum:
                    env["variables"]["loop_length"] = str(len(_from))
                    env["variables"]["loop_depth"] = str(
                        int(env["variables"].get("loop_depth", "0")) + 1
                    )
                    env["variables"]["loop_depth0"] = str(
                        int(env["variables"].get("loop_depth0", "-1")) + 1
                    )
                    for idx, each in enumerate(_from):
                        env["variables"][block["target"]] = each
                        if idx == 0:
                            env["variables"]["loop_first"] = "True"
                            env["variables"]["loop_last"] = "False"
                        elif idx == len(_from) - 1:
                            env["variables"]["loop_first"] = "False"
                            env["variables"]["loop_last"] = "True"
                        else:
                            env["variables"]["loop_first"] = "False"
                            env["variables"]["loop_last"] = "False"
                        env["variables"]["loop_index"] = str(idx + 1)
                        env["variables"]["loop_index0"] = str(idx)
                        env["variables"]["loop_revindex"] = str(len(_from) - idx)
                        env["variables"]["loop_revindex0"] = str(len(_from) - idx - 1)
                        env, request_limit = await self.do_fetch(
                            block["body"],
                            env,
                            proxies=[proxy],
                            request_limit=request_limit,
                            tpl_length=tpl_length,
                            observe_step=observe_step,
                        )
                    env["variables"]["loop_depth"] = str(
                        int(env["variables"].get("loop_depth", "0")) - 1
                    )
                    env["variables"]["loop_depth0"] = str(
                        int(env["variables"].get("loop_depth0", "-1")) - 1
                    )
                else:
                    for each in _from:
                        env["variables"][block["target"]] = each
                        env, request_limit = await self.do_fetch(
                            block["body"],
                            env,
                            proxies=[proxy],
                            request_limit=request_limit,
                            tpl_length=tpl_length,
                            observe_step=observe_step,
                        )
            elif block["type"] == "while":
                start_time = time.perf_counter()
                env["variables"]["loop_depth"] = str(
                    int(env["variables"].get("loop_depth", "0")) + 1
                )
                env["variables"]["loop_depth0"] = str(
                    int(env["variables"].get("loop_depth0", "-1")) + 1
                )
                while_idx = 0
                while (
                    time.perf_counter() - start_time <= config.task_while_loop_timeout
                ):
                    env["variables"]["loop_index"] = str(while_idx + 1)
                    env["variables"]["loop_index0"] = str(while_idx)
                    try:
                        condition = safe_eval(block["condition"], env["variables"])
                    except NameError:
                        condition = False
                    except ValueError as e:
                        if len(str(e)) > 20 and str(e)[:20] == "<class 'NameError'>:":
                            condition = False
                        else:
                            str_e = str(e).replace("<class 'ValueError'>", "ValueError")
                            raise Exception(
                                f"Failed at {block['idx']}/{tpl_length} while condition, \\r\\nError: {str_e}, \\r\\nBlock condition: {block['condition']}"
                            ) from e
                    except Exception as e:
                        raise Exception(
                            f"Failed at {block['idx']}/{tpl_length} while condition, \\r\\nError: {e}, \\r\\nBlock condition: {block['condition']}"
                        ) from e
                    if condition:
                        env, request_limit = await self.do_fetch(
                            block["body"],
                            env,
                            proxies=[proxy],
                            request_limit=request_limit,
                            tpl_length=tpl_length,
                            observe_step=observe_step,
                        )
                    else:
                        if config.debug:
                            logger_fetcher.debug(
                                "while loop break, time: %ss",
                                time.perf_counter() - start_time,
                            )
                        break
                    while_idx += 1
                else:
                    raise Exception(
                        f"Failed at {block['idx']}/{tpl_length} while end, \\r\\nError: while loop timeout, time: {time.perf_counter() - start_time}s \\r\\nBlock condition: {block['condition']}"
                    )
                env["variables"]["loop_depth"] = str(
                    int(env["variables"].get("loop_depth", "0")) - 1
                )
                env["variables"]["loop_depth0"] = str(
                    int(env["variables"].get("loop_depth0", "-1")) - 1
                )
            elif block["type"] == "if":
                try:
                    condition = safe_eval(block["condition"], env["variables"])
                except NameError:
                    condition = False
                except ValueError as e:
                    if len(str(e)) > 20 and str(e)[:20] == "<class 'NameError'>:":
                        condition = False
                    else:
                        str_e = str(e).replace("<class 'ValueError'>", "ValueError")
                        raise Exception(
                            f"Failed at {block['idx']}/{tpl_length} if condition, \\r\\nError: {str_e}, \\r\\nBlock condition: {block['condition']}"
                        ) from e
                except Exception as e:
                    raise Exception(
                        f"Failed at {block['idx']}/{tpl_length} if condition, \\r\\nError: {e}, \\r\\nBlock condition: {block['condition']}"
                    ) from e
                if condition:
                    _, request_limit = await self.do_fetch(
                        block["true"],
                        env,
                        proxies=[proxy],
                        request_limit=request_limit,
                        tpl_length=tpl_length,
                        observe_step=observe_step,
                    )
                else:
                    _, request_limit = await self.do_fetch(
                        block["false"],
                        env,
                        proxies=[proxy],
                        request_limit=request_limit,
                        tpl_length=tpl_length,
                        observe_step=observe_step,
                    )
            elif block["type"] == "request":
                entry = block["entry"]
                assertions = {}
                observation = {"assertion_result": assertions} if observe_step else {}
                try:
                    request_limit -= 1

                    # 在每个请求前检查环境变量中的 _proxy 是否发生变化
                    # 如果 _proxy 变量存在且与当前 proxy 不同，则更新当前代理设置
                    current_proxy = env["variables"].get("_proxy", "")
                    if current_proxy:
                        parsed_proxy = parse_url(current_proxy)
                        # [D #38] _proxy 可由上游响应正则提取注入, 必须做
                        # scheme 白名单 + 内网/受限地址拦截, 防止把带 cookie 的
                        # 签到流量导向攻击者控制的代理。复用 security 的 SSRF 守卫。
                        blocked_reason = ""
                        if not parsed_proxy:
                            blocked_reason = "无法解析的代理地址"
                        else:
                            scheme = (parsed_proxy.get("scheme") or "").lower()
                            if scheme not in ALLOWED_PROXY_SCHEMES:
                                blocked_reason = f"不允许的代理 scheme: {scheme or '(空)'}"
                            else:
                                blocked_reason = resolve_blocked_reason(
                                    parsed_proxy.get("host") or ""
                                )
                        if parsed_proxy and not blocked_reason:
                            # 更新当前使用的代理设置
                            proxy = {
                                "scheme": parsed_proxy["scheme"],
                                "host": parsed_proxy["host"],
                                "port": parsed_proxy["port"],
                                "username": parsed_proxy["username"],
                                "password": parsed_proxy["password"],
                            }
                        else:
                            # _proxy 无效 / scheme 非法 / 指向受限地址, 拒绝使用并清除
                            logger_fetcher.warning(
                                "Rejected _proxy value: %s (%s), clearing proxy at %d/%d request.",
                                current_proxy,
                                blocked_reason or "invalid",
                                entry["idx"],
                                tpl_length,
                            )
                            env["variables"]["_proxy"] = ""
                            proxy = {}

                    result = await self.fetch(
                        dict(
                            request=entry["request"],
                            rule=entry["rule"],
                            env=env,
                        ),
                        proxy=proxy,
                        **observation,
                    )
                    env = result["env"]
                except Exception as e:
                    if observe_step:
                        known_vals = collect_trial_known_values(env.get("variables"))
                        err_raw = str(e) or type(e).__name__
                        observe_step(entry, None, False, {"error": sanitize_trial_error(err_raw, known_vals)})
                    if config.debug:
                        logger_fetcher.exception(e)
                    raise Exception(
                        f"Failed at {entry['idx']}/{tpl_length} request, \\r\\nError: {e}, \\r\\nRequest URL: {entry['request']['url']}"
                    ) from e
                if observe_step:
                    observe_step(entry, result["response"], result["success"], assertions)
                if not result["success"]:
                    status = result.get("status")
                    if (
                        status == SigninStatus.AUTH_EXPIRED
                        and not _refresh_attempted
                        and isinstance(env, dict)
                        and (env.get("refresh_flow") or env.get("relogin_flow"))
                    ):
                        ref_env, request_limit = await _run_lifecycle_recovery(env, force=True)
                        return await self.do_fetch(
                            tpl,
                            ref_env,
                            proxies=[proxy] if proxy else proxies,
                            request_limit=request_limit,
                            tpl_length=0,
                            observe_step=observe_step,
                            _refresh_attempted=True,
                        )
                    raise Exception(
                        f"Failed at {entry['idx']}/{tpl_length} request, \\r\\n{result['msg']}, \\r\\nRequest URL: {entry['request']['url']}"
                    )
        # 整个模板一次 HTTP 请求都没真正发出(request_limit 未被任何 request 块消耗) -> 空跑。
        # 典型: {% for x in items %} 的 items 为空/未提取到, 或所有 if 分支均未命中。此时不能
        # 默认判成功, 否则 worker 会写 last_success/推送"签到成功", 用户以为签到了其实没有。
        if (
            top_level
            and getattr(config, "fail_on_zero_request", True)
            and request_limit == start_limit
        ):
            raise Exception(
                "模板未发起任何 HTTP 请求(可能 for 循环变量为空/未提取到, 或 if 分支均未命中), "
                "判定失败以避免空跑误报签到成功"
            )
        return env, request_limit

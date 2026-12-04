"""Loop-local aiohttp connections and Tornado HTTP/WebSocket response handling."""

import asyncio
import logging
import time
import traceback
import zlib
from io import BytesIO
from weakref import WeakKeyDictionary

from tornado import httpclient, simple_httpclient
from tornado.httputil import HTTPHeaders

import config
from libs.parse_url import parse_url

logger_fetcher = logging.getLogger("QD.Http.Fetcher")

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


class HttpTransport:
    """Wire adapters used by Fetcher. Its runtime policy supplies the backend and host check."""

    def __init__(self, download_size_limit):
        if self._pycurl:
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
        self._aio_sessions = _SHARED_AIO_SESSIONS

    async def close(self) -> None:
        for sess in list(_SHARED_AIO_SESSIONS.values()):
            if not sess.closed:
                await sess.close()
        _SHARED_AIO_SESSIONS.clear()

    def _can_use_aiohttp(self, req, proxy) -> bool:
        return (
            not self._pycurl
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
        blocked = self._blocked_reason(host)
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
                if config.allow_retry and self._pycurl:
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
                    elif e.code not in self._no_retry_codes or (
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

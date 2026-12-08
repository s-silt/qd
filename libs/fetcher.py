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
from libs.ai.har_pipeline import _captured_auth_stage
from libs.log import Log
from libs.parse_url import parse_url
from libs.rolling_session import (
    _GLOBAL_AUTH_COORDINATOR,
    SingleflightAuthCoordinator,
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

from libs.fetcher_har import response2har, tpl2har
from libs.fetcher_rules import _SLASH_RE, _compile_regex, evaluate_rules
from libs.fetcher_templates import (
    RequestTemplates,
    _EMPTY_COOKIES,
    _MISSING,
    _RESERVED_JINJA_NAMES,
)
from libs.http_transport import HttpTransport, _SHARED_AIO_SESSIONS, _aiohttp
from libs import http_transport


class _AuthPolicyError(ValueError):
    """Safe to surface without a request URL or response body."""


class _ExpiredSession(_AuthPolicyError):
    """The remote service explicitly rejected the current credential."""


def __getattr__(name):
    # These historical module attributes are populated on first aiohttp use.
    if name in {"_AIOHTTP_MOD", "_DEFAULT_AIO_TIMEOUT"}:
        return getattr(http_transport, name)
    raise AttributeError(name)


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


class Fetcher(HttpTransport, RequestTemplates):
    """Build requests, execute a template and propagate each step's result."""

    response2har = staticmethod(response2har)
    tpl2har = staticmethod(tpl2har)

    @property
    def _pycurl(self):
        return pycurl

    @property
    def _no_retry_codes(self):
        return NOT_RETRY_CODE

    @staticmethod
    def _blocked_reason(host):
        return resolve_blocked_reason(host)

    def __init__(self, download_size_limit=config.download_size_limit):
        super().__init__(download_size_limit)
        self.jinja_env = Environment()
        self.jinja_env.globals = utils.jinja_globals
        self.jinja_env.globals.update(utils.jinja_inner_globals)
        self.jinja_env.filters.update(utils.jinja_globals)
        self._tpl_cache: Dict[str, Any] = {}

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
        if _captured_auth_stage(request) == 'relogin' and (
            env.get('allow_relogin') is not True or (env.get('_staged_auth') and not env.get('_running_relogin'))
        ):
            raise _AuthPolicyError('AUTH_EXPIRED: 此任务或当前阶段未授权重新登录，请更新会话。')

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
        local_api = str(url).startswith('api://')
        if local_api:
            url = str(url).replace("api:/", local_host, 1)

        headers = {('Cookie' if e['name'].lower() == 'cookie' else e['name']): e['value'] for e in request['headers']}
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

        raw_cookie = req.headers.pop('Cookie', '')
        explicit = dict(x.strip().split('=', 1) for x in raw_cookie.split(';') if '=' in x)
        explicit.update(cookies)
        if local_api:
            # The utility is not a continuation of any remote site's session.
            if explicit:
                req.headers['Cookie'] = '; '.join(f'{k}={v}' for k, v in explicit.items())
            if not isinstance(env['session'], cookie_utils.CookieSession):
                session = cookie_utils.CookieSession()
                session.from_json(env['session'])
                env['session'] = session
        elif not explicit and not env['session']:
            env["session"] = _EMPTY_COOKIES
        else:
            session = cookie_utils.CookieSession()
            if isinstance(env['session'], cookie_utils.CookieSession):
                session.update(env['session'])
            else:
                session.from_json(env['session'])
            dest = urlparse.urlsplit(url)
            port = dest.port if dest.port is not None else {'https': 443, 'http': 80}.get(dest.scheme)
            origin = repr((dest.scheme, dest.hostname, port))
            outgoing = cookie_utils.CookieSession()
            for cookie in session:
                # Domainless legacy records have no trustworthy destination. Raw
                # request cookies have an exact origin; server cookies keep RFC scope.
                if cookie.domain and cookie.get_nonstandard_attr('QD-Request-Origin', origin) == origin:
                    outgoing.set_cookie(cookie)
            for name, value in explicit.items():
                # Preserve a previously rotated root cookie on the same site.
                if not dest.hostname or outgoing.get(name, domain=dest.hostname, path='/') is not None:
                    continue
                attrs = dict(domain=dest.hostname, path='/', secure=dest.scheme in ('https', 'wss'),
                             rest={'QD-Request-Origin': origin})
                session.set(name, value, **attrs)
                outgoing.set(name, value, **attrs)
            cookie_header = outgoing.get_cookie_header(httpclient.HTTPRequest(url=url))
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

    def run_rule(self, response, rule, env, *, assertion_result=None):
        return evaluate_rules(response, rule, env, self._render_str, assertion_result=assertion_result)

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

        # Rules may extract credentials even from a rejected response. Publish their
        # changes only after the authentication verdict, before recovery or replay.
        prior_env = env
        env = dict(env, variables=dict(env['variables']))
        has_cookie_headers = 'Set-Cookie' in response.headers or 'Set-Cookie2' in response.headers
        if has_cookie_headers:
            env['session'] = cookie_utils.CookieSession()
            if prior_env['session'] is not _EMPTY_COOKIES:
                env['session'].update(prior_env['session'])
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
        if has_cookie_headers:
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

        body_text = utils.decode(response.body, response.headers) if response.body else ''
        signin_status = classify_signin_outcome(
            success,
            getattr(response, "code", None),
            msg or "",
            body_text,
            receipt=receipt,
            location=response.headers.get('Location', ''),
            request_url=str(response.request.url),
            effective_url=effective_url,
        )
        if signin_status in (SigninStatus.AUTH_EXPIRED, SigninStatus.CHALLENGE_BLOCKED):
            success = False
            msg = ('CHALLENGE_BLOCKED: 需要手动完成人机验证。' if signin_status == SigninStatus.CHALLENGE_BLOCKED
                   else 'AUTH_EXPIRED: 登录状态失效，请更新会话。')
            env = prior_env
        elif success and signin_status == SigninStatus.FAILED:
            success, msg = False, '服务端返回失败结果。'
            env = prior_env
        if not success and signin_status == SigninStatus.ALREADY_SIGNED and rule.get("allow_already_signed", False):
            success = True
            msg = "今日已签到（幂等通过）"
            env["variables"].setdefault("__log__", msg)

        if success:
            prior_env.update(env)
            env = prior_env

        return {
            "success": success,
            "status": signin_status,
            "response": response,
            "env": env,
            "msg": msg,
        }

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

        if top_level and not _refresh_attempted and any('auth_stage' in step for step in tpl):
            stages = {'signin': [], 'refresh': [], 'relogin': []}
            for step in tpl:
                stage = step.get('auth_stage', 'signin')
                if stage not in stages:
                    raise ValueError('不支持的认证阶段，请检查模板。')
                stages[stage].append(step)
            tpl = stages['signin']
            if not tpl:
                raise ValueError('缺少签到步骤，未发起认证请求。')
            env = dict(env, refresh_flow=stages['refresh'], relogin_flow=stages['relogin'], _staged_auth=True)

        can_relogin = env.get('allow_relogin') is True and bool(env.get('relogin_flow'))
        can_recover = bool(env.get('refresh_flow')) or can_relogin

        async def _run_lifecycle_recovery(cur_env: Dict, *, confirmed_expiry: bool = False) -> Tuple[Dict, int]:
            nonlocal request_limit
            p_list = [proxy] if proxy else proxies
            refresh_rejected = not cur_env.get('refresh_flow')

            def count_auth_step(*_):
                nonlocal request_limit
                request_limit -= 1

            async def _do_refresh(cand_env: Dict) -> Dict:
                nonlocal refresh_rejected
                try:
                    ref_env, _ = await self.do_fetch(
                        cand_env['refresh_flow'], cand_env, proxies=p_list,
                        request_limit=request_limit, observe_step=count_auth_step, _refresh_attempted=True,
                    )
                except _ExpiredSession:
                    refresh_rejected = True
                    raise
                return ref_env

            async def _do_relogin(cand_env: Dict) -> Dict:
                nonlocal request_limit
                if not refresh_rejected:
                    raise _AuthPolicyError('无法确认刷新凭据失效，请手动更新会话。')
                rel_env, request_limit = await self.do_fetch(
                    cand_env["relogin_flow"],
                    dict(cand_env, _running_relogin=True),
                    proxies=p_list,
                    request_limit=request_limit,
                    tpl_length=0,
                    _refresh_attempted=True,
                )
                return rel_env

            scope = cur_env.get('auth_scope')
            coordinator = _GLOBAL_AUTH_COORDINATOR if scope else SingleflightAuthCoordinator()
            try:
                updated_env, _ = await coordinator.refresh_or_relogin(
                    scope or 'ephemeral', cur_env,
                    run_refresh=_do_refresh if cur_env.get('refresh_flow') else None,
                    run_relogin=_do_relogin if can_relogin and confirmed_expiry else None,
                    skew_window=float((cur_env.get('variables') or {}).get('_skew_window', 300)),
                    force=True,
                )
            except Exception as exc:
                if classify_signin_outcome(False, None, str(exc)) == SigninStatus.CHALLENGE_BLOCKED:
                    raise _AuthPolicyError('CHALLENGE_BLOCKED: 需要手动完成人机验证。') from None
                if isinstance(exc, _ExpiredSession):
                    raise
                raise _AuthPolicyError('AUTH_EXPIRED: 会话恢复失败，请手动更新会话。') from None
            return updated_env, request_limit

        if (
            top_level
            and not _refresh_attempted
            and isinstance(env, dict)
            and env.get('refresh_flow')  # Imminent expiry alone must not initiate a login.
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
                try:
                    env, request_limit = await _run_lifecycle_recovery(env)
                    _refresh_attempted = True
                except _ExpiredSession:
                    # Refresh was rejected, but the current access session may still work.
                    # Only a subsequent rejection of the signin itself can authorize login.
                    env = dict(env, refresh_flow=[])
                    can_recover = can_relogin

        # Recovery traffic alone is not evidence that the signin branch ran.
        start_limit = request_limit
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
                            _refresh_attempted=_refresh_attempted,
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
                            _refresh_attempted=_refresh_attempted,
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
                            _refresh_attempted=_refresh_attempted,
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
                    env, request_limit = await self.do_fetch(
                        block["true"],
                        env,
                        proxies=[proxy],
                        request_limit=request_limit,
                        tpl_length=tpl_length,
                        observe_step=observe_step,
                        _refresh_attempted=_refresh_attempted,
                    )
                else:
                    env, request_limit = await self.do_fetch(
                        block["false"],
                        env,
                        proxies=[proxy],
                        request_limit=request_limit,
                        tpl_length=tpl_length,
                        observe_step=observe_step,
                        _refresh_attempted=_refresh_attempted,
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
                except _AuthPolicyError:
                    raise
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
                        and can_recover
                    ):
                        ref_env, request_limit = await _run_lifecycle_recovery(env, confirmed_expiry=True)
                        _refresh_attempted = True
                        env, request_limit = await self.do_fetch(
                            [entry], ref_env, proxies=[proxy] if proxy else proxies,
                            request_limit=request_limit, tpl_length=tpl_length,
                            observe_step=observe_step, _refresh_attempted=True,
                        )
                        continue
                    if status == SigninStatus.AUTH_EXPIRED:
                        raise _ExpiredSession(result['msg'])
                    if status == SigninStatus.CHALLENGE_BLOCKED:
                        raise _AuthPolicyError(result['msg'])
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

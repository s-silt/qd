#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2012-09-12 22:39:57
# form requests&tornado

import http.cookiejar as cookielib
import math
import time
from http.cookiejar import _warn_unhandled_exception  # type:ignore
from http.cookiejar import parse_ns_headers  # type:ignore
from http.cookiejar import split_header_words  # type:ignore

from requests.cookies import (MockRequest, MockResponse, RequestsCookieJar,
                              get_cookie_header)
from tornado import httpclient

import config
from libs.log import Log

logger_CookieJar = Log('QD.Http.CookieJar').getlogger()


def _debug(*args):
    if not config.debug:
        return None
    return logger_CookieJar.debug(*args, stacklevel=2)


setattr(cookielib, '_debug', _debug)


_SAMESITE_MAP = {'strict': 'Strict', 'lax': 'Lax', 'none': 'None', 'no_restriction': 'None'}
_SAMESITE_IGNORE = frozenset({'unspecified'})


def _as_bool(val, default=False):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() not in ('', '0', 'false', 'no', 'off')
    return bool(val)


def dump_cookie(cookie: cookielib.Cookie):
    result = {}
    for key in ('name', 'value', 'expires', 'secure', 'port', 'domain', 'path',
                'discard', 'comment', 'comment_url', 'rfc2109'):
        result[key] = getattr(cookie, key)
    rest = dict(cookie._rest) if isinstance(getattr(cookie, '_rest', None), dict) else {}  # type: ignore # pylint:disable=protected-access
    result['rest'] = rest
    if any(str(k).lower() == 'httponly' for k in rest):
        result['httpOnly'] = True
    for k, v in rest.items():
        if str(k).lower() == 'samesite' and isinstance(v, str) and v.strip():
            low = v.strip().lower()
            if low not in _SAMESITE_IGNORE:
                result['sameSite'] = _SAMESITE_MAP.get(low, v.strip())
            break
    return result


def _normalize_cookie_kwargs(cookie):
    """Normalize persisted/browser cookie dicts into requests.cookies.create_cookie kwargs."""
    if not isinstance(cookie, dict):
        return None
    name = str(cookie.get('name') or '').strip()
    if not name:
        return None
    raw_val = cookie.get('value')
    value = '' if raw_val is None else str(raw_val)

    rest = dict(cookie['rest']) if isinstance(cookie.get('rest'), dict) else {}
    http_only = cookie.get('httpOnly', cookie.get('httponly'))
    if http_only is True:
        if not any(str(k).lower() == 'httponly' for k in rest):
            rest['HttpOnly'] = None
    elif http_only is False:
        for k in [k for k in rest if str(k).lower() == 'httponly']:
            rest.pop(k, None)
    same_site = cookie.get('sameSite', cookie.get('samesite'))
    if isinstance(same_site, str) and same_site.strip():
        low_ss = same_site.strip().lower()
        for k in [k for k in rest if str(k).lower() == 'samesite']:
            rest.pop(k, None)
        if low_ss not in _SAMESITE_IGNORE:
            rest['SameSite'] = _SAMESITE_MAP.get(low_ss, same_site.strip())

    expires = None
    if not _as_bool(cookie.get('session'), False):
        raw_exp = cookie.get('expires', cookie.get('expirationDate'))
        if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) and math.isfinite(raw_exp):
            expires = int(raw_exp) if raw_exp >= 0 else None
        elif isinstance(raw_exp, str) and raw_exp.strip():
            try:
                parsed_exp = float(raw_exp.strip())
                if math.isfinite(parsed_exp) and parsed_exp >= 0:
                    expires = int(parsed_exp)
            except (ValueError, OverflowError):
                expires = None

    raw_version = cookie.get('version')
    return {
        'name': name,
        'value': value,
        'version': int(raw_version) if isinstance(raw_version, int) and not isinstance(raw_version, bool) else 0,
        'port': str(cookie['port']) if cookie.get('port') else None,
        'domain': str(cookie['domain']) if isinstance(cookie.get('domain'), str) else '',
        'path': str(cookie['path']) if isinstance(cookie.get('path'), str) and cookie.get('path') else '/',
        'secure': _as_bool(cookie.get('secure'), False),
        'expires': expires,
        'discard': _as_bool(cookie['discard'], expires is None) if 'discard' in cookie else (expires is None),
        'comment': str(cookie['comment']) if cookie.get('comment') is not None else None,
        'comment_url': str(cookie['comment_url']) if cookie.get('comment_url') is not None else None,
        'rfc2109': _as_bool(cookie.get('rfc2109'), False),
        'rest': rest,
    }


class CookieSession(RequestsCookieJar):
    def extract_cookies_to_jar(self,
                               request: httpclient.HTTPRequest,
                               response: httpclient.HTTPResponse):
        """Extract the cookies from the response into a CookieJar.

        :param jar: cookielib.CookieJar (not necessarily a RequestsCookieJar)
        :param request: our own requests.Request object
        :param response: tornado.httpclient.HTTPResponse object
        """
        # if not (hasattr(response, '_original_response') and
        #         response._original_response):
        #     return
        # the _original_response field is the wrapped httplib.HTTPResponse object,
        req = MockRequest(request)
        # pull out the HTTPMessage with the headers and put it in the mock:
        # res = MockResponse(response._original_response.msg)
        headers = response
        if not hasattr(headers, "keys"):
            headers = headers.headers
        headers.getheaders = headers.get_list
        res = MockResponse(headers)
        self.extract_cookies(res, req)

    def make_cookies(self, response, request):
        """Return sequence of Cookie objects extracted from response object."""
        # get cookie-attributes for RFC 2965 and Netscape protocols
        headers = response.info()
        rfc2965_hdrs = headers.get_list("Set-Cookie2")
        ns_hdrs = headers.get_list("Set-Cookie")
        self._policy._now = self._now = int(time.time())

        rfc2965 = self._policy.rfc2965
        netscape = self._policy.netscape

        if ((not rfc2965_hdrs and not ns_hdrs)
            or (not ns_hdrs and not rfc2965)
            or (not rfc2965_hdrs and not netscape)
                or (not netscape and not rfc2965)):
            return []  # no relevant cookie headers: quick exit

        try:
            cookies = self._cookies_from_attrs_set(
                split_header_words(rfc2965_hdrs), request)
        except Exception:
            _warn_unhandled_exception()
            cookies = []

        if ns_hdrs and netscape:
            try:
                # RFC 2109 and Netscape cookies
                ns_cookies = self._cookies_from_attrs_set(
                    parse_ns_headers(ns_hdrs), request)
            except Exception:
                _warn_unhandled_exception()
                ns_cookies = []
            self._process_rfc2109_cookies(ns_cookies)

            # Look for Netscape cookies (from Set-Cookie headers) that match
            # corresponding RFC 2965 cookies (from Set-Cookie2 headers).
            # For each match, keep the RFC 2965 cookie and ignore the Netscape
            # cookie (RFC 2965 section 9.1).  Actually, RFC 2109 cookies are
            # bundled in with the Netscape cookies for this purpose, which is
            # reasonable behaviour.
            if rfc2965:
                lookup = {}
                for cookie in cookies:
                    lookup[(cookie.domain, cookie.path, cookie.name)] = None

                def no_matching_rfc2965(ns_cookie, lookup=lookup):
                    key = ns_cookie.domain, ns_cookie.path, ns_cookie.name
                    return key not in lookup
                ns_cookies = filter(no_matching_rfc2965, ns_cookies)

            if ns_cookies:
                cookies.extend(ns_cookies)

        return cookies

    def from_json(self, data):
        if not data:
            return
        if isinstance(data, dict):
            for name, val in data.items():
                key = str(name or '').strip()
                if key:
                    self.set(key, '' if val is None else str(val))
            return
        for cookie in data:
            normalized = _normalize_cookie_kwargs(cookie)
            if normalized is not None:
                self.set(**normalized)

    def to_json(self):
        result = []
        for cookie in cookielib.CookieJar.__iter__(self):
            result.append(dump_cookie(cookie))
        return result

    def __getitem__(self, name):
        if isinstance(name, cookielib.Cookie):
            return name.value
        for cookie in cookielib.CookieJar.__iter__(self):
            if cookie.name == name:
                return cookie.value
        raise KeyError(name)

    def to_dict(self):
        result = {}
        for key in self.keys():
            result[key] = self.get(key)
        return result

    def get_cookie_header(self, req):
        return get_cookie_header(self, req)

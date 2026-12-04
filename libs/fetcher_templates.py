"""Render template requests and parse their nested control-flow blocks."""

import json
import re
from typing import Dict

from tornado import httpclient

from libs import cookie_utils, utils

_EMPTY_COOKIES = cookie_utils.CookieSession()
_MISSING = object()
_RESERVED_JINJA_NAMES = frozenset(
    {"_cookies", "loop", "true", "false", "none", "True", "False", "None", "self"}
)


def template_cookies(session):
    if not session:
        return _EMPTY_COOKIES
    if isinstance(session, cookie_utils.CookieSession):
        return session
    cookies = cookie_utils.CookieSession()
    cookies.from_json(session)
    return cookies


class RequestTemplates:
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
        _cookies = template_cookies(session)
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
            if self._pycurl and header["name"] and header["name"][0] == ":":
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

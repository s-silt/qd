"""Evaluate a QD request's success/failure assertions and variable extraction rules."""

import base64
import functools
import json
import logging
import re

from tornado.httputil import HTTPHeaders

import config
from libs import utils
from libs.fetcher_templates import template_cookies
from libs.signin_validation import json_object

logger_fetcher = logging.getLogger("QD.Http.Fetcher")
_SLASH_RE = re.compile(r"^/(.*?)/([gimsu]*)$")
_MAX_RULE_JSON_BYTES = 64 * 1024


@functools.lru_cache(maxsize=2048)
def _compile_regex(pattern: str, flags: int = 0):
    return re.compile(pattern, flags)


def evaluate_rules(response, rule, env, render_string, *, assertion_result=None):
    success = True
    msg = ""

    content = None
    json_doc = None
    json_checked = False

    def getdata(_from: str) -> str:
        nonlocal content, json_doc, json_checked
        if _from == "content":
            if content is None:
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
                content = decoded
            if "image" in (response.headers.get("content-type") or ""):
                return base64.b64encode(response.body).decode("utf8")
            return content
        elif _from.startswith("json:"):
            # Object members only; never search unrelated nested history or list entries.
            if not json_checked:
                json_checked = True
                mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                body = response.body
                if body and len(body) <= _MAX_RULE_JSON_BYTES and (mime == "application/json" or mime.endswith("+json")):
                    json_doc = json_object(body)
            value = json_doc
            for key in _from[5:].split("."):
                if not key or not isinstance(value, dict) or key not in value:
                    return ""
                value = value[key]
            # Preserve the distinction between null, an absent field, and the string "null".
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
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
                return json.dumps(getattr(response.headers, "_dict"))
            except Exception as e:
                logger_fetcher.error(
                    "Run rule failed: %s", str(e), exc_info=config.traceback_print
                )
        else:
            return ""
        # 兜底: 任何分支都不应返回 None, 否则 re.search 会抛 TypeError。
        return ""

    _cookies = template_cookies(env["session"])

    def _match_one(r):
        raw = r.get("re")
        if not raw:
            return False
        rendered = render_string(raw, env["variables"], _cookies)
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
    for r in rule.get("failed_asserts") or ():
        if _eval_failed_assert(r):
            success = False
            failed_match = True
            # 消息带上渲染后的断言文本(而非原始 {{ }}), 便于 worker 的瞬时错误分类看到实际
            # 命中的内容(如 {{err}} -> "service unavailable"), 否则会漏判瞬时错误(Codex#4)。
            try:
                shown = dict(r)
                shown["re"] = render_string(r.get("re", ""), env["variables"], _cookies)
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

    for r in rule.get("extract_variables") or ():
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

"""Read bounded HAR inputs and reconstruct requests with local credential placeholders."""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode

from libs.signin_validation import AUTH_FIELD, WorkbenchError, is_public_signin_query
from libs.signin_validation import json_object as _json_object

MAX_HAR_BYTES = 2 * 1024 * 1024
MAX_HAR_ENTRIES = 400
MAX_HEADERS = 64
MAX_QUERY_FIELDS = 24
MAX_BODY_FIELDS = 24
MAX_BODY_BYTES = 32 * 1024
_EXTRA_AUTH_PATH = re.compile(
    r"(?i)(?:^|[/_.-])(?:register|sign[-_]?up|forgot|reset|password|passwd|session|"
    r"token|callback|authorize|saml|oidc|mfa|2fa|totp|turnstile|recaptcha|hcaptcha|"
    r"geetest|cf-chl|cdn-cgi|challenge-platform)(?:$|[/_.-])"
)
_PARAM_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_BUSINESS_FIELDS = frozenset(
    {
        "activity_id",
        "attendance_date",
        "attendance_id",
        "campaign_id",
        "checkin_date",
        "event_id",
        "period_id",
        "round_id",
        "schedule_id",
    }
)
_BUSINESS_VALUE = r"[A-Za-z0-9_-]{1,40}"
_CSRF_HEADER_NAMES = {
    name.lower(): name
    for name in (
        "X-CSRF-Token",
        "X-XSRF-Token",
        "CSRF-Token",
        "XSRF-Token",
        "X-CSRFToken",
    )
}


def _sanitize_placeholder_name(prefix: str, key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", key).strip("_").lower() or "value"
    return f"{prefix}_{cleaned[:32]}"


def _parse_har_input(har: Any) -> List[Dict[str, Any]]:
    if isinstance(har, (bytes, bytearray)):
        if len(har) > MAX_HAR_BYTES:
            raise WorkbenchError("HAR 文件过大，请仅导出签到相关抓包")
        try:
            har = har.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise WorkbenchError("HAR 文件编码无效，请使用 UTF-8 JSON") from exc
    if isinstance(har, str):
        if len(har.encode("utf-8")) > MAX_HAR_BYTES:
            raise WorkbenchError("HAR 内容过大，请仅导出签到相关抓包")
        try:
            har = json.loads(har.removeprefix("\ufeff"))
        except (ValueError, RecursionError) as exc:
            raise WorkbenchError("HAR JSON 格式无效") from exc

    entries = har
    if isinstance(har, dict):
        log = har.get("log")
        entries = log.get("entries") if isinstance(log, dict) else None
        if not isinstance(entries, list):
            entries = har.get("entries")
        if not isinstance(entries, list):
            raise WorkbenchError("HAR 缺少 log.entries 列表")
    elif not isinstance(entries, list):
        raise WorkbenchError("HAR 数据结构无效")

    if not entries:
        raise WorkbenchError("HAR 中没有任何请求记录")
    if len(entries) > MAX_HAR_ENTRIES:
        raise WorkbenchError(f"HAR 请求条数超过上限（最多 {MAX_HAR_ENTRIES} 条），请裁剪后再试")
    if not all(isinstance(item, dict) for item in entries):
        raise WorkbenchError("HAR 条目格式无效")
    return entries


def request_text(post_data):
    """Recover form bodies from HAR exporters that only supply ordered params."""
    text = post_data.get("text")
    params = post_data.get("params")
    mime = str(post_data.get("mimeType") or "").partition(";")[0].strip().lower()
    if text is not None and not isinstance(text, str):
        raise ValueError("HAR 请求正文格式无效")
    if text or not params or mime != "application/x-www-form-urlencoded":
        return text or ""
    if not isinstance(params, list) or not all(
        isinstance(pair, dict) and isinstance(pair.get("name"), str) for pair in params
    ):
        raise ValueError("HAR 表单参数缺少名称")
    return urlencode([(pair["name"], pair["value"] if pair.get("value") is not None else "") for pair in params])


def response_text(content, limit):
    """Read embedded HAR text without interpreting binary resources as receipts."""
    text = content.get("text")
    if not isinstance(text, str):
        return ""
    encoding = content.get("encoding")
    if not encoding:
        return text
    if encoding != "base64" or len(text) > 2 * limit:
        return ""
    mime = str(content.get("mimeType") or "").partition(";")[0].strip().lower()
    if mime and not (mime.startswith("text/") or mime.endswith(("/json", "+json", "/xml", "+xml"))):
        return ""
    try:
        data = base64.b64decode("".join(text.split()), validate=True)
        return data.decode("utf-8-sig") if len(data) <= limit else ""
    except ValueError:
        return ""


def _add_business_slots(observed: Dict[Tuple[str, str], str], slot: str, pairs: Sequence[Tuple[str, Any]]) -> None:
    names = [_sanitize_placeholder_name(slot, key) for key, _ in pairs]
    for (key, value), name in zip(pairs, names):
        if (
            key in _BUSINESS_FIELDS
            and names.count(name) == 1
            and isinstance(value, str)
            and re.fullmatch(_BUSINESS_VALUE, value)
        ):
            observed[(slot, key)] = value


def _field_template(slot, pairs, observed):
    """Render field names and placeholders. Only unambiguous allowlisted business values can become bindings."""
    fields = []
    reserved = {_sanitize_placeholder_name(slot, key) for key, _ in pairs}
    used = set()
    for key, value in pairs:
        if (
            not _PARAM_KEY_RE.fullmatch(key)
            or AUTH_FIELD.search(key)
            or (slot != "query" and _EXTRA_AUTH_PATH.search(key))
        ):
            return None
        base = _sanitize_placeholder_name(slot, key)
        name = base
        suffix = 2
        while name in used or (name != base and name in reserved):
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        variable = "{{" + name
        if slot == "body":
            if value is not None and not isinstance(value, (str, int, float, bool)):
                return None
            fields.append(json.dumps(key) + ": " + variable + "|tojson}}")
        else:
            fields.append(key + "=" + variable + "|urlencode}}")
    _add_business_slots(observed, slot, pairs)
    return "{" + ", ".join(fields) + "}" if slot == "body" else "&".join(fields)


def _urlencoded_pairs(text, limit):
    try:
        return parse_qsl(text, keep_blank_values=True, max_num_fields=limit)
    except ValueError:
        return None


def _build_safe_query_url(
    origin: str, path: str, query_str: str, observed: Dict[Tuple[str, str], str]
) -> Optional[str]:
    pairs = _urlencoded_pairs(query_str, MAX_QUERY_FIELDS)
    if pairs is None:
        return None
    query = _field_template("query", pairs, observed)
    if query is None:
        return None
    return origin + path + ("?" + query if query else "")


def _build_safe_body(post_data: Any, observed: Dict[Tuple[str, str], str]) -> Tuple[Optional[str], Optional[str], bool]:
    invalid = (None, None, False)
    if not post_data:
        return None, None, True
    if not isinstance(post_data, dict):
        return invalid
    mime = str(post_data.get("mimeType") or "").partition(";")[0].strip().lower()
    text, params = post_data.get("text"), post_data.get("params")
    if isinstance(text, str) and len(text.encode("utf-8")) > MAX_BODY_BYTES:
        return invalid
    if (not text or not str(text).strip()) and not params:
        return None, None, True

    if mime == "application/json" or (isinstance(text, str) and text.lstrip().startswith("{")):
        obj = _json_object(text, max_keys=MAX_BODY_FIELDS) if isinstance(text, str) else None
        if obj is None:
            return invalid
        data = _field_template("body", list(obj.items()), observed)
        mime = "application/json"
    elif mime == "application/x-www-form-urlencoded" or isinstance(params, list):
        if isinstance(params, list) and params:
            if len(params) > MAX_BODY_FIELDS or not all(
                isinstance(item, dict) and isinstance(item.get("name"), str) for item in params
            ):
                return invalid
            pairs = [(item["name"], str(item.get("value") or "")) for item in params]
        else:
            pairs = _urlencoded_pairs(text, MAX_BODY_FIELDS) if isinstance(text, str) else None
        if pairs is None:
            return invalid
        data = _field_template("form", pairs, observed)
        mime = "application/x-www-form-urlencoded"
    else:
        return invalid
    return (data, mime, True) if data is not None else invalid


def _extract_header_placeholders(
    req: Dict[str, Any], mime_type: Optional[str]
) -> Tuple[List[Dict[str, str]], bool, bool, bool]:
    raw_headers, cookies = req.get("headers") or [], req.get("cookies") or []
    if not all(isinstance(items, list) and len(items) <= MAX_HEADERS for items in (raw_headers, cookies)):
        return [], False, False, False
    if not all(isinstance(header, dict) for header in raw_headers):
        return [], False, False, False
    names = [str(header.get("name") or "").strip().lower() for header in raw_headers]
    if any(marker in name for name in names for marker in ("captcha", "turnstile", "geetest")):
        return [], False, False, False
    has_cookie, has_auth = bool(cookies) or "cookie" in names, "authorization" in names
    csrf = next((_CSRF_HEADER_NAMES[name] for name in names if name in _CSRF_HEADER_NAMES), None)
    pairs = [
        ("Content-Type", mime_type),
        ("Cookie", "{{cookie}}" if has_cookie else None),
        ("Authorization", "{{authorization}}" if has_auth else None),
        (csrf, "{{csrf_token}}"),
    ]
    return [{"name": k, "value": v} for k, v in pairs if k and v], has_cookie, has_auth, True


def _draft_request(req, origin, path, parsed, method):
    observed = {}
    public_route = is_public_signin_query(parsed.path, parsed.query)
    url = (
        f"{origin}{path}?{parsed.query}"
        if public_route
        else _build_safe_query_url(origin, path, parsed.query, observed)
    )
    if url is None:
        return None
    body, mime, ok = _build_safe_body(req.get("postData"), observed)
    if not ok or (method == "GET" and body is not None):
        return None
    headers, has_cookie, has_auth, ok = _extract_header_placeholders(req, mime)
    if not ok:
        return None
    template = {"method": method, "url": url, "headers": headers, "cookies": []}
    if body is not None:
        template.update(data=body, mimeType=mime)
    return template, observed, public_route, has_cookie, has_auth

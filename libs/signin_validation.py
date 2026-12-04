"""Origin, route and script validation shared by HAR authoring, receipts and browser recordings."""

import json
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from libs import signin_pcbeta

MAX_STEPS = 6
_INVALID_URL_CHAR = re.compile(r"[\x00-\x20\x7f\\]")
AUTH_FIELD = re.compile(
    r"(?i)pass(?:word|wd)?|cookie|authorization|secret|credential|session|token|csrf|"
    r"otp|captcha|sms|(?:^|[_-])(?:pin|code|phone|mobile|email|account|username|key)(?:$|[_-])"
)
AUTH_PATH = re.compile(
    r"(?i)(?:^|[/_.-])(?:login|log[-_]?in|logout|sign[-_]in|auth|oauth\w*|sso|passport|"
    r"captcha|verify|verification|challenge|sms|otp|qrconnect)(?:$|[/_.-])"
)
_ROUTE_NAME = r"[a-zA-Z][a-zA-Z0-9_-]{0,39}"
_ROUTE_PREFIX = rf"/(?:{_ROUTE_NAME}/){{0,5}}"
_PUBLIC_PLUGIN_PATH = re.compile(_ROUTE_PREFIX + r"plugin\.php")
_PUBLIC_TASK_LANDING = re.compile(_ROUTE_PREFIX + r"home\.php")
_PUBLIC_PLUGIN_ID = re.compile(rf"{_ROUTE_NAME}(?::{_ROUTE_NAME})?")
_PUBLIC_ROUTE_KEY = frozenset({"id", "mod", "action", "do", "plugin", "page"})
_PUBLIC_SIGNIN_WORD = re.compile(
    r"(?:^|[_-])(?:check[-_]?in|attendance|qiandao|sign|qd|punch)(?:$|[_-])", re.I
)
_PUBLIC_SIGNIN_ROUTE = frozenset({"attendance", "check-in", "check_in", "checkin", "punch", "qiandao", "sign"})
_PUBLIC_ROUTING_VALUE = _PUBLIC_SIGNIN_ROUTE | {"action", "daily", "index", "qd"}
_PRIVATE_ROUTE_WORD = re.compile(
    r"(?:^|[:/_.-])(?:security|challenge|verification|authenticat\w*|authorize|register|reset|"
    r"passwd|password|session|token|secret|credential|cookie|captcha|csrf|turnstile|recaptcha|"
    r"hcaptcha|geetest)(?:$|[:/_.-])", re.I
)
SIGNIN_PATH = re.compile(r"(?i)check[-_]?in|attendance|qiandao|daily[-_]?sign|punch|签到|打卡")
SENSITIVE_VALUE = re.compile(
    r"(?i)bearer\s|sk-[\w-]{8,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b1[3-9]\d{9}\b|[\w+/=-]{36,}"
)
CHALLENGE = re.compile(
    r"(?:输入|获取|发送).{0,6}验证码|安全验证|滑动.{0,8}(滑块|验证)|请.{0,6}登录|登录.{0,5}(失效|过期)|"
    r"(?:请|等待).{0,8}(微信|扫码)|just a moment|verify you are human|security check|"
    r"captcha required|login required|unauthori[sz]ed|token expired",
    re.I,
)
CLOUDFLARE_VERIFICATION = re.compile(
    r"performing\s+security\s+verification.{0,600}verifies\s+you\s+are\s+not\s+a\s+bot",
    re.I | re.S,
)
_PATH_WORDS = frozenset(
    "api checkin check-in attendance daily signin sign qiandao punch status points reward user profile task 签到 打卡".split()
)


class WorkbenchError(Exception):
    pass


class VerificationNeeded(WorkbenchError):
    pass


class WorkbenchPermissionError(WorkbenchError):
    def __init__(self, status_code=403, message="没有权限"):
        super().__init__(message)
        self.status_code = status_code


def web_origin(url):
    if not isinstance(url, str) or len(url) > 4096 or _INVALID_URL_CHAR.search(url):
        raise ValueError("请输入完整的 HTTP(S) 网站地址")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("请输入完整的 HTTP(S) 网站地址")
    if parsed.port not in (None, 443 if parsed.scheme == "https" else 80):
        raise ValueError("在线浏览器使用网站的标准 HTTP(S) 端口")
    host = parsed.hostname.encode("idna").decode().rstrip(".")
    if not host or len(host) > 253 or "%" in host:
        raise ValueError("网址的主机名无效")
    return f"{parsed.scheme}://[{host}]" if ":" in host else f"{parsed.scheme}://{host}"


def page_label(url):
    try:
        return web_origin(url)
    except ValueError:
        return "新标签页"


def masked_path(path):
    # Only fixed vocabulary leaves the server. Opaque paths can contain credentials.
    parts = (part.lower() for part in path.split("/")[:12])
    return "/".join(part if not part or part in _PATH_WORDS else "{value}" for part in parts) or "/"


def capture_summary(url, method, resource, status):
    """Allowlisted metadata only, with dynamic paths and query values discarded."""
    parsed = urlsplit(url)
    path = unquote(parsed.path or "/")
    query = parse_qsl(parsed.query, max_num_fields=50)
    if AUTH_PATH.search(path) or any(AUTH_FIELD.search(key) for key, _ in query):
        return None
    method = method if method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD") else "OTHER"
    return dict(
        method=method,
        path=masked_path(path),
        type=resource,
        status=status,
        signin_hint=bool(SIGNIN_PATH.search(path)),
    )


def clean_chat(text):
    from libs.ai.redact import redact_secrets

    text = redact_secrets(text)
    text = re.sub(r"(?i)(?:https?://)[^\s<>]+", lambda m: page_label(m.group()), text)
    text = re.sub(
        r"(?i)(?:\b(?:cookie|authorization|password|passwd|otp)|验证码|密码)\s*[:：=]\s*[^\n]+",
        "[已脱敏]",
        text,
    )
    text = re.sub(r"\b\d{4,8}\b", "[已脱敏]", text)
    return SENSITIVE_VALUE.sub("[已脱敏]", text)


def credentials_in_chat(text):
    return bool(
        SENSITIVE_VALUE.search(text)
        or re.search(
            r"(?i)(?:cookie|authorization|password|passwd|otp|验证码|密码)\s*[:：=]\s*\S|\b\d{4,8}\b",
            text,
        )
    )


def validate_steps(origin, start_url, steps):
    """The replay script consists of observed clicks, never model-provided code."""
    error = _recording_url_error(origin, start_url)
    if error:
        raise WorkbenchError(error)
    if not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS:
        raise WorkbenchError("请录制 1 到 6 次签到相关点击")
    if not all(
        isinstance(step, dict)
        and isinstance(step.get("selector"), str)
        and 0 < len(step["selector"]) <= 420
        and isinstance(step.get("text"), str)
        and step.get("tag") in ("button", "a", "input", "div", "span", "label", "li")
        for step in steps
    ):
        raise WorkbenchError("签到操作中有无法回放的点击")


def validate_script(script):
    if not isinstance(script, dict) or not {"origin", "url", "steps"} <= script.keys():
        raise WorkbenchError("签到脚本格式无效")
    if "recipe" in script:
        if script != pcbeta_daily_script():
            raise WorkbenchError("远景论坛每日打卡脚本格式无效")
        return script
    validate_steps(script["origin"], script["url"], script["steps"])
    labels = script.get("labels")
    if labels is not None and (
        not isinstance(labels, list) or len(labels) != len(script["steps"])
        or not all(isinstance(label, str) and len(label) <= 80 for label in labels)
    ):
        raise WorkbenchError("签到脚本的步骤说明格式无效")
    return script


def pcbeta_daily_script():
    return {
        "recipe": signin_pcbeta.RECIPE,
        "origin": signin_pcbeta.ORIGIN,
        "url": signin_pcbeta.START_URL,
        "steps": [{"text": name} for name in signin_pcbeta.STEP_TEXTS],
        "labels": ["任务列表", "任务详情", "签到回执"],
    }


def _private_route(path):
    return AUTH_PATH.search(path) or _PRIVATE_ROUTE_WORD.search(path)


def is_public_signin_query(path, query):
    """Recognize supported public routing on forum sign-in and task landing pages."""
    if not query or len(query) > 256 or _private_route(path):
        return False
    if query == "mod=task" and _PUBLIC_TASK_LANDING.fullmatch(path):
        return True
    if not _PUBLIC_PLUGIN_PATH.fullmatch(path):
        return False
    seen = set()
    for part in query.split("&"):
        key, sep, raw = part.partition("=")
        if not sep or key in seen or key not in _PUBLIC_ROUTE_KEY:
            return False
        if key == "id":
            value = re.sub(r"%3[aA]", ":", raw)
            if not _PUBLIC_PLUGIN_ID.fullmatch(value) or _private_route(value.replace(":", "/")):
                return False
            module, _, route = value.lower().partition(":")
            if route and route not in _PUBLIC_ROUTING_VALUE:
                return False
            if not _PUBLIC_SIGNIN_WORD.search(module) and route not in _PUBLIC_SIGNIN_ROUTE:
                return False
            if AUTH_FIELD.search(module) or SENSITIVE_VALUE.search(module) or re.search(r"[a-z0-9]{21}|\d{4}", module):
                return False
        elif raw not in _PUBLIC_ROUTING_VALUE:
            return False
        seen.add(key)
    return "id" in seen


def _recording_url_error(origin, url):
    try:
        actual = web_origin(url)
    except ValueError:
        return "请在浏览器里打开有效的签到页面，再开始录制"
    same = origin == actual or (
        isinstance(origin, str) and origin.startswith("http://") and actual == "https://" + origin[7:]
    )
    if not same:
        return "请回到最初打开的网站，再从该站点的签到页面开始录制"
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    if _private_route(path):
        return "请在浏览器里完成登录和验证，再打开签到页面开始录制"
    if parsed.query and not is_public_signin_query(parsed.path, parsed.query):
        return "此页面带有工作台无法保存的网址参数。请从网站菜单打开普通签到页，再开始录制"
    return ""


def can_record(origin, url):
    return not _recording_url_error(origin, url)


def unique_object(pairs):
    """Reject ambiguous HAR and receipt objects rather than keeping the last duplicate."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def json_object(text, *, unique=True, max_keys=None):
    try:
        obj = json.loads(text, object_pairs_hook=unique_object if unique else None)
    except (ValueError, RecursionError):
        return None
    if isinstance(obj, dict) and (max_keys is None or len(obj) <= max_keys):
        return obj
    return None


def response_objects(obj):
    """Sign-in replies may carry evidence at the root or in the immediate data object."""
    data = obj.get("data")
    return (obj, data) if isinstance(data, dict) else (obj,)

"""Remove credential values before building a model prompt from an imported HAR."""

import functools
import json
import re
from urllib.parse import quote, quote_plus, unquote, unquote_plus, urlsplit, urlunsplit

FIELD = r"(?:[\w.-]*?(?:password|passwd|passcode|secret|token|csrf|cookie|session|captcha|authorization|api[_-]?key|username|email|phone|mobile|credential|otp|sms[_-]?code)[\w.-]*|user|account|login[_-]?name|account[_-]?name|pwd|auth|sid|code|pin)"
SENSITIVE = re.compile(rf"^{FIELD}$", re.I)
AUTH_ROUTE = re.compile(
    r"(?i)(?:^|[/_.-])(?:oauth\w*|sso|passport|login|log[-_]?in|captcha|challenge|sms|otp|qrconnect)(?:$|[/_.-])"
)
VALUE_PAIR = re.compile(
    rf"(?i)(?<![\w.-])(?P<prefix>[\"']?(?P<name>{FIELD})[\"']?\s*[:=]\s*)"
    r"""(?!\{\{[A-Za-z_][A-Za-z0-9_]*\}\})(?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,&;<>}\]"']+)"""
)
AUTH_VALUE = re.compile(r"(?i)\b(?:Bearer|Basic|Digest)\s+[^\s,;\"'<>]+")
COOKIE_HDR_VALUE = re.compile(
    r"(?im)(?:^|(?<=[\s;]))(?P<hdr>(?:set-cookie2?|cookie)\s*:\s*)(?P<rest>[^\r\n\"'{}<>]{1,2048}=[^\r\n\"'{}<>]{0,2048})"
)
PERSONAL_VALUE = re.compile(r"(?i)[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b1[3-9]\d{9}\b|\bsk-[\w-]{8,}")
OPAQUE_VALUE = re.compile(r"\b(?=[A-Za-z0-9_=-]*\d)(?=[A-Za-z0-9_=-]*[A-Za-z])[A-Za-z0-9_=-]{40,}\b")
HTML_INPUT = re.compile(r"(?i)<input\b[^>]{0,1200}>")
PRIVATE_INPUT = re.compile(r"(?i)password|hidden|autocomplete|token|csrf|captcha|email|phone")


def sensitive(name):
    return bool(SENSITIVE.fullmatch(name or ""))


def placeholder(name):
    safe_name = re.sub(r"\W+", "_", name.lower()).strip("_")
    return "{{" + safe_name + "}}"


_PLACEHOLDER_SPAN = re.compile(r"(\{\{[A-Za-z_][A-Za-z0-9_]*\}\})")


@functools.lru_cache(maxsize=256)
def _known_pattern(items: frozenset):
    non_empty = [r for r in sorted(items, key=len, reverse=True) if r]
    if not non_empty:
        return None
    return re.compile("|".join(re.escape(r) for r in non_empty))


def _scrub_json(node, known, collect=None, private=False):
    """Walk both named secret fields and HAR-style header {name, value} pairs."""
    if isinstance(node, list):
        return [_scrub_json(item, known, collect, private) for item in node]
    if isinstance(node, dict):
        result = {}
        header = node.get("name")
        for key, value in node.items():
            name = header if key == "value" and isinstance(header, str) else key
            secret = private or sensitive(name)
            if value is None or isinstance(value, bool) or (
                name.lower() == "code" and str(value).isdigit() and len(str(value)) < 4
            ):
                result[key] = value
            elif secret and collect is None:
                result[key] = value if isinstance(value, str) and _PLACEHOLDER_SPAN.fullmatch(value) else placeholder(name)
            else:
                result[key] = _scrub_json(value, known, collect, secret)
        return result
    if isinstance(node, str):
        if collect is None:
            return _redact_plain(node, known)
        if private:
            collect(node)
    return node


def redact_text(text, known=()):
    if text and text.lstrip().startswith(("{", "[")):
        try:
            node = json.loads(text)
            return json.dumps(_scrub_json(node, known), ensure_ascii=False)
        except (ValueError, TypeError):
            pass  # Text previews and form values may only resemble JSON.
        except RecursionError:
            return "[REDACTED]"
    return _redact_plain(text, known)


def _redact_plain(text, known):
    if not text:
        return text
    known_re = _known_pattern(frozenset(known)) if known else None

    def without_raw_values(value):
        return known_re.sub("[REDACTED]", value) if known_re is not None else value

    def replace_pair(match):
        val = match["value"]
        plain = val.strip("\"'")
        if val in ("true", "false", "null") or (
            match["name"].lower() == "code" and plain.isdigit() and len(plain) < 4
        ):
            return match[0]
        mark = placeholder(match["name"])
        if val.startswith(('"', "'")):
            mark = val[0] + mark + val[0]
        return match["prefix"] + mark

    def scrub_segment(seg: str) -> str:
        if len(seg) >= 11 or "@" in seg or "sk-" in seg:
            seg = PERSONAL_VALUE.sub("[REDACTED]", seg)
        if len(seg) >= 40:
            seg = OPAQUE_VALUE.sub("[REDACTED]", seg)
        return without_raw_values(seg)

    if " " in text and ("bearer" in text.lower() or "basic" in text.lower() or "digest" in text.lower()):
        text = AUTH_VALUE.sub(lambda m: m[0].split()[0] + " {{token}}", text)
    if ":" in text and "cookie" in text.lower():
        text = COOKIE_HDR_VALUE.sub(lambda m: m["hdr"] + "{{cookie}}", text)
    if "=" in text or ":" in text:
        text = VALUE_PAIR.sub(replace_pair, text)
    if "<input" in text or "<INPUT" in text or "<in" in text.lower() and "<input" in text.lower():
        text = HTML_INPUT.sub(
            lambda match: "<input [REDACTED]>" if PRIVATE_INPUT.search(match[0]) else match[0], text
        )
    if "{{" not in text:
        return scrub_segment(text)
    parts = _PLACEHOLDER_SPAN.split(text)
    for idx in range(0, len(parts), 2):
        if parts[idx]:
            parts[idx] = scrub_segment(parts[idx])
    return "".join(parts)


def redact_url(url, known):
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    known_fs = frozenset(known) if known else frozenset()
    query = []
    for item in parts.query.split("&") if parts.query else ():
        key, separator, value = item.partition("=")
        name = key if ("+" not in key and "%" not in key) else unquote_plus(key)
        clean_name = name if (name.isidentifier() and len(name) < 20 and not any(k in name for k in known_fs)) else redact_text(name, known_fs)
        decoded = value if ("+" not in value and "%" not in value) else unquote_plus(value)
        clean_value = placeholder(name) if sensitive(name) else redact_text(decoded, known_fs)
        query.append(
            (key if clean_name == name else clean_name)
            + separator
            + (value if clean_value == decoded else clean_value)
        )

    def safe_segment(segment):
        if not segment or (
            "%" not in segment and "@" not in segment and ":" not in segment and "=" not in segment
            and len(segment) < 40 and not any(k in segment for k in known_fs)
        ):
            return segment
        decoded = unquote(segment)
        clean = redact_text(decoded, known_fs)
        return segment if decoded == clean else clean

    path = "/".join(safe_segment(segment) for segment in parts.path.split("/"))
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], path, "&".join(query), ""))


def known_credentials(entries):
    credentials = set()

    def add(value):
        if isinstance(value, str) and 4 <= len(value) <= 1024 and len(credentials) < 200:
            credentials.update((value, quote(value, safe=""), quote_plus(value)))

    for entry in entries[:500]:
        if not isinstance(entry, dict):
            continue
        req = entry.get("request", {}) or {}
        if not isinstance(req, dict):
            continue
        for header in req.get("headers", []) or []:
            name = (header.get("name") or "").lower()
            value = header.get("value") or ""
            if name == "cookie":
                for part in value.split(";"):
                    add(part.partition("=")[2].strip())
            elif sensitive(name):
                add(value.split(None, 1)[-1] if value.strip() and name == "authorization" else value)
        for item in req.get("cookies", []) or []:
            add(item.get("value"))
        try:
            query = urlsplit(req.get("url", "")).query
        except ValueError:
            query = ""
        for pair in query.split("&"):
            key, _, value = pair.partition("=")
            if sensitive(unquote_plus(key)):
                add(unquote_plus(value))
        data = req.get("postData", {}) or {}
        for item in data.get("params", []) or []:
            if sensitive(item.get("name")):
                add(item.get("value"))
        body = data.get("text") or ""
        if body.lstrip().startswith(("{", "[")):
            try:
                _scrub_json(json.loads(body), (), collect=add)
                continue
            except (ValueError, RecursionError):
                pass
        for match in VALUE_PAIR.finditer(body):
            name = match["name"].lower()
            value = match["value"].strip("\"'")
            if name != "code" or not value.isdigit() or len(value) >= 4:
                add(unquote_plus(value))
    return sorted(credentials, key=len, reverse=True)

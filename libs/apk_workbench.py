"""Compliant control plane for App Studio (APK metadata inspection, SSRF egress guard, stream tagging & QD synthesis)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import ipaddress
import json
import math
from pathlib import Path
import os
import re
import secrets
import time
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, urlsplit

from libs._utils.kinematics import interpolate_drag_2d
from libs.ai.har_pipeline import split_auth_lifecycle_flows
from libs.ai.har_redaction import known_credentials, redact_text, redact_url
from libs.parse_url import parse_url
from libs.security import (
    _ip_is_blocked,
    _parse_ip_literal,
    resolve_blocked_reason,
    resolve_url_blocked_reason,
)

APK_MAX_BYTES = 64 * 1024 * 1024
APK_MAX_ENTRIES = 20000
APK_MAX_UNCOMPRESSED = 512 * 1024 * 1024
SESSION_TTL_SECONDS = 900

_STATIC_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".css", ".mp4", ".mp3", ".webm",
)
_STATIC_MIMES = ("image/", "font/", "video/", "audio/", "text/css")
_NOISE_HEADERS = frozenset({
    "host", "content-length", "accept-encoding", "connection",
    "keep-alive", "upgrade-insecure-requests", "pragma", "cache-control",
})
_CHECKIN_RE = re.compile(r"(?:check[-_]?in|qiandao|attendance|daily[-_]?sign|sign[-_]?in|reward|punch|claim|signin)", re.I)
_AUTH_RE = re.compile(r"(?:oauth|token|refresh|login|session|auth|passport)", re.I)
_DYNAMIC_KEYS = frozenset({
    "timestamp", "ts", "time", "nonce", "sign", "signature", "sig",
    "authorization", "x-auth-token", "access_token", "refresh_token",
})
_RESTRICTED_HOSTS = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal"})
_SUPPORTED_BUNDLE_EXTS = (".apk", ".apks", ".xapk")
_KNOWN_ABIS = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86")
_CAPTCHA_LABEL_RE = re.compile(
    r"(?:captcha|turnstile|geetest|hcaptcha|recaptcha|slider[-_]?verify|human[-_]?verify|人机验证|滑块验证|点选验证)",
    re.I,
)
_CHALLENGE_SCREEN_RE = re.compile(
    r"(?:captcha|turnstile|cloudflare|verify you are human|人机验证|安全验证|访问受限)",
    re.I,
)
_ALLOWED_UI_KEYS = frozenset({"BACK", "HOME", "APP_SWITCH"})
_ALLOWED_UI_TYPES = frozenset({"tap", "swipe", "keyevent", "text"})
APK_MACRO_MAX_STEPS = 50


def check_sandbox_egress(url: str, *, resolve_dns: bool = True) -> Optional[str]:
    """Return block reason string if sandbox egress URL targets any private, loopback, or metadata destination."""
    if not isinstance(url, str) or not url.strip():
        return "empty url"
    raw = url.strip()
    if "\\" in raw:
        return "backslash confusion in url"
    try:
        split = urlsplit(raw)
        _ = split.port
    except ValueError:
        return "malformed url"
    scheme = split.scheme.lower()
    if scheme not in ("http", "https"):
        return f"disallowed scheme: {scheme or '(empty)'}"
    if split.username or split.password or "@" in (split.netloc.split("/")[0]):
        return "embedded credentials in authority"
    parsed = parse_url(raw)
    host = (parsed or {}).get("host") or split.hostname or ""
    clean_host = host.strip().rstrip(".").strip("[]").lower()
    if not clean_host or clean_host in _RESTRICTED_HOSTS or clean_host.endswith((".local", ".internal", ".localhost")):
        return f"restricted host: {clean_host or '(empty)'}"
    ip = _parse_ip_literal(clean_host)
    if ip is not None:
        if _ip_is_blocked(ip, public_only=True):
            return f"restricted IP literal: {clean_host}"
        return None
    if resolve_dns:
        reason = resolve_url_blocked_reason(raw)
        if reason:
            return reason
        host_reason = resolve_blocked_reason(clean_host, public_only=True)
        if host_reason:
            return host_reason
    return None


def _scan_zip_entries(zf: zipfile.ZipFile, running_uncompressed: int) -> Tuple[int, bool, Set[str], int]:
    infos = zf.infolist()
    if len(infos) > APK_MAX_ENTRIES:
        raise ValueError("APK 内含条目过多，已拦截")
    has_manifest = False
    abis: Set[str] = set()
    for info in infos:
        norm = info.filename.replace("\\", "/")
        if ".." in norm.split("/"):
            raise ValueError("APK 存在非法路径穿越条目")
        running_uncompressed += max(0, info.file_size)
        if running_uncompressed > APK_MAX_UNCOMPRESSED:
            raise ValueError("APK 解压体积异常（疑为 Zip 炸弹）")
        if info.compress_size > 0 and (info.file_size / info.compress_size) > 120 and info.file_size > 1024 * 1024:
            raise ValueError("APK 压缩比异常（疑为 Zip 炸弹）")
        if norm == "AndroidManifest.xml":
            has_manifest = True
        parts = norm.split("/")
        if len(parts) >= 3 and parts[0] == "lib" and parts[1]:
            abis.add(parts[1])
    return running_uncompressed, has_manifest, abis, len(infos)


def _infer_split_abis(name: str, abis: Set[str]) -> None:
    low = name.lower().replace("_", "-")
    for abi in _KNOWN_ABIS:
        if abi in low:
            abis.add(abi)


def validate_apk_upload(data: bytes, filename: str = "app.apk", max_bytes: int = APK_MAX_BYTES) -> Dict[str, Any]:
    """Inspect .apk / Split .apks / .xapk central directory safely without disk extraction."""
    clean_name = (filename or "").strip()
    low_name = clean_name.lower()
    ext = next((e for e in _SUPPORTED_BUNDLE_EXTS if low_name.endswith(e)), "")
    if not ext:
        raise ValueError("仅支持 .apk / .apks / .xapk 安装包文件")
    if not data or len(data) < 30:
        raise ValueError("APK 文件为空或已损坏")
    if len(data) > max_bytes:
        raise ValueError(f"APK 文件超出大小限制 ({max_bytes // (1024 * 1024)} MB)")
    if not data.startswith(b"PK\x03\x04"):
        raise ValueError("APK 文件魔数校验失败（非有效 ZIP/APK 结构）")

    abis: Set[str] = set()
    split_count = 1
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            total_uncompressed, has_manifest, found_abis, entry_count = _scan_zip_entries(zf, 0)
            abis.update(found_abis)
            if ext in (".apks", ".xapk"):
                nested_infos = [i for i in zf.infolist() if i.filename.lower().endswith(".apk")]
                if not nested_infos:
                    raise ValueError("Split APK 归档中未包含有效 .apk 分包")
                split_count = len(nested_infos)
                for ninfo in nested_infos:
                    _infer_split_abis(ninfo.filename, abis)
                    nested_bytes = zf.read(ninfo.filename)
                    if not nested_bytes.startswith(b"PK\x03\x04"):
                        raise ValueError("嵌套分包非有效 APK 结构")
                    with zipfile.ZipFile(io.BytesIO(nested_bytes), "r") as nzf:
                        total_uncompressed, n_manifest, n_abis, n_count = _scan_zip_entries(nzf, total_uncompressed)
                        has_manifest = has_manifest or n_manifest
                        abis.update(n_abis)
                        entry_count += n_count
    except zipfile.BadZipFile as exc:
        raise ValueError("APK ZIP 结构解析失败") from exc

    if not has_manifest:
        raise ValueError("缺少 AndroidManifest.xml，非标准 APK")

    return {
        "filename": clean_name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
        "bundle_kind": ext.lstrip("."),
        "split_count": split_count,
        "abis": sorted(abis) or ["universal"],
        "size_bytes": len(data),
        "sha256_short": hashlib.sha256(data).hexdigest()[:12],
        "entry_count": entry_count,
    }


def _is_noise_entry(url: str, mime: str) -> bool:
    low_mime = (mime or "").split(";")[0].strip().lower()
    if any(low_mime.startswith(p) for p in _STATIC_MIMES):
        return True
    path = urlsplit(url).path.lower()
    return path.endswith(_STATIC_EXTS)


def _format_kind(mime: str, body: str) -> str:
    low = (mime or "").lower()
    if "graphql" in body.lower() or ('"query"' in body and '"variables"' in body):
        return "GraphQL"
    if "json" in low or body.lstrip().startswith(("{", "[")):
        return "JSON"
    if "x-www-form-urlencoded" in low or "form-data" in low:
        return "Form"
    return "Other"


def _detect_dynamic_keys(url: str, headers: Sequence[Dict[str, Any]], body: str) -> List[str]:
    found: List[str] = []
    seen = set()
    def _mark(k: str) -> None:
        kl = (k or "").strip().lower()
        if kl in _DYNAMIC_KEYS and kl not in seen:
            seen.add(kl)
            found.append(k.strip())

    for k, _ in parse_qsl(urlsplit(url).query):
        _mark(k)
    for h in headers:
        _mark(h.get("name", ""))
    if body and body.lstrip().startswith("{"):
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                for k in obj:
                    _mark(str(k))
        except ValueError:
            pass
    elif body and "=" in body:
        for k, _ in parse_qsl(body):
            _mark(k)
    return found


def classify_traffic_entry(
    raw: Dict[str, Any],
    idx: int,
    seen_cookies: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Normalize, redact, and AI-tag a captured traffic flow."""
    url = str(raw.get("url") or "")
    egress_blocked = check_sandbox_egress(url, resolve_dns=False)
    method = str(raw.get("method") or "GET").upper()
    mime = str(raw.get("mime") or raw.get("mimeType") or "application/json")
    headers = [
        {"name": str(h.get("name", "")), "value": str(h.get("value", ""))}
        for h in (raw.get("headers") or [])
        if isinstance(h, dict) and h.get("name")
    ]
    body = str(raw.get("body") or raw.get("postData", {}).get("text", "") or "")
    resp_body = str(raw.get("response_body") or raw.get("response", {}).get("content", {}).get("text", "") or "")
    status = raw.get("status", (raw.get("response") or {}).get("status"))
    duration = raw.get("duration_ms", raw.get("time"))
    duration_ms = -1.0 if duration is None else float(duration)
    status = None if status is None else int(status)

    known = known_credentials([{"request": {"headers": headers, "cookies": [], "postData": {"text": body}}}])
    safe_url = redact_url(url, known)
    safe_headers = [
        {
            "name": h["name"],
            "value": "[REDACTED]" if h["name"].lower() in ("authorization", "cookie", "set-cookie", "x-auth-token") else redact_text(h["value"], known),
        }
        for h in headers
    ]
    safe_body = redact_text(body, known)
    safe_resp = redact_text(resp_body, known)

    parsed_u = urlsplit(safe_url)
    signal_text = f"{parsed_u.path} {body[:512]} {resp_body[:512]}"
    is_noise = _is_noise_entry(url, mime) or bool(egress_blocked)

    ai_tag = ""
    ai_label = ""
    if not is_noise:
        if _CHECKIN_RE.search(signal_text):
            ai_tag = "checkin"
            ai_label = "疑似签到触发"
        elif _AUTH_RE.search(signal_text):
            ai_tag = "auth"
            ai_label = "凭证刷新"

    cookie_diff: List[Dict[str, str]] = []
    if seen_cookies is not None:
        for h in headers:
            if h["name"].lower() == "cookie":
                for pair in h["value"].split(";"):
                    if "=" in pair:
                        ck, cv = pair.strip().split("=", 1)
                        prev = seen_cookies.get(ck)
                        if prev is None:
                            cookie_diff.append({"name": ck, "state": "added"})
                        elif prev != cv:
                            cookie_diff.append({"name": ck, "state": "updated"})
                        seen_cookies[ck] = cv

    return {
        "id": str(raw.get("id") or f"flow_{idx}"),
        "seq": idx,
        "method": method,
        "url": url,
        "display_url": safe_url,
        "host": parsed_u.netloc or "",
        "path": parsed_u.path + (f"?{parsed_u.query}" if parsed_u.query else ""),
        "status": status,
        "duration_ms": round(duration_ms, 1),
        "kind": _format_kind(mime, body),
        "noise": is_noise,
        "blocked_reason": egress_blocked or "",
        "ai_tag": ai_tag,
        "ai_label": ai_label,
        "dynamic_keys": _detect_dynamic_keys(url, headers, body),
        "cookie_diff": cookie_diff,
        "headers": safe_headers,
        "raw_headers": headers,
        "body": safe_body,
        "raw_body": body,
        "response_body": safe_resp,
    }


def _parameterize_body(raw_body: str, has_auth_upstream: bool) -> str:
    if not raw_body or not raw_body.lstrip().startswith("{"):
        return raw_body
    try:
        obj = json.loads(raw_body)
    except ValueError:
        return raw_body
    if not isinstance(obj, dict):
        return raw_body
    out = dict(obj)
    for k in list(out.keys()):
        kl = k.lower()
        if kl in ("timestamp", "ts"):
            out[k] = "{{timestamp_ms()}}"
        elif kl == "nonce":
            out[k] = "{{nonce(16)}}"
        elif kl in ("access_token", "token") and has_auth_upstream:
            out[k] = "{{access_token}}"
    return json.dumps(out, ensure_ascii=False)


def synthesize_qd_template(entries: Sequence[Dict[str, Any]], site_name: str = "App 签到模板") -> Dict[str, Any]:
    """Synthesize ordered QD template rules + HAR entries from selected captured flows."""
    active = [e for e in entries if not e.get("blocked_reason")]
    if not active:
        raise ValueError("没有可用于合成的合法公网请求条目")

    ordered = sorted(active, key=lambda e: (0 if e.get("ai_tag") == "auth" else 1, e.get("seq", 0)))
    has_auth = any(e.get("ai_tag") == "auth" for e in ordered)
    tpl_rules: List[Dict[str, Any]] = []
    har_entries: List[Dict[str, Any]] = []
    steps_ui: List[Dict[str, Any]] = []

    first_host = ordered[0].get("host") or "example.com"
    site_url = f"https://{first_host}" if first_host else "https://example.com"

    for idx, item in enumerate(ordered, start=1):
        clean_headers = []
        for h in item.get("headers") or []:
            hn = h.get("name", "")
            hl = hn.lower()
            if hl in _NOISE_HEADERS or hl.startswith("sec-"):
                continue
            val = h.get("value", "")
            if hl == "authorization" and has_auth and item.get("ai_tag") != "auth":
                val = "Bearer {{access_token}}"
            clean_headers.append({"name": hn, "value": val, "checked": True})

        body_tpl = _parameterize_body(item.get("body") or "", has_auth and item.get("ai_tag") != "auth")
        extract_vars: List[Dict[str, str]] = []
        if item.get("ai_tag") == "auth":
            extract_vars.append({"name": "access_token", "re": '"access_token"\\s*:\\s*"([^"]+)"', "from": "content"})
            extract_vars.append({"name": "refresh_token", "re": '"refresh_token"\\s*:\\s*"([^"]+)"', "from": "content"})
        else:
            extract_vars.append({"name": "__log__", "re": '"(?:message|msg)"\\s*:\\s*"([^"]+)"', "from": "content"})

        rule = {
            "success_asserts": [{"re": "200", "from": "status"}],
            "failed_asserts": [],
            "extract_variables": extract_vars,
            "signin_receipt": True,
            "allow_already_signed": True,
        }
        req_obj = {
            "method": item["method"],
            "url": item["display_url"],
            "headers": [{"name": h["name"], "value": h["value"]} for h in clean_headers],
            "cookies": [],
            "data": body_tpl,
        }
        tpl_rules.append({"request": req_obj, "rule": rule})
        har_entries.append({
            "comment": item.get("ai_label") or f"步骤 {idx}: {item['path']}",
            "checked": True,
            "request": {
                "method": item["method"],
                "url": item["display_url"],
                "httpVersion": "HTTP/1.1",
                "headers": clean_headers,
                "cookies": [],
                "queryString": [{"name": k, "value": v} for k, v in parse_qsl(urlsplit(item["display_url"]).query)],
                "postData": {"mimeType": "application/json", "text": body_tpl} if body_tpl else {},
            },
            "response": {"content": {}, "headers": [], "cookies": []},
            **rule,
        })
        steps_ui.append({
            "step": idx,
            "tag": item.get("ai_tag") or "request",
            "label": item.get("ai_label") or ("前置步骤" if idx < len(ordered) else "签到请求"),
            "method": item["method"],
            "url": item["display_url"],
            "dynamic_vars": [
                v for v in (
                    "{{timestamp_ms()}}" if "timestamp_ms" in body_tpl else "",
                    "{{nonce(16)}}" if "nonce" in body_tpl else "",
                    "{{access_token}}" if "access_token" in json.dumps(req_obj) else "",
                ) if v
            ],
            "extracts": [v["name"] for v in extract_vars],
        })

    lifecycle = split_auth_lifecycle_flows(tpl_rules)
    stage_by_idx = {}
    for stage_name in ("relogin_flow", "refresh_flow", "signin_flow"):
        for st in lifecycle[stage_name]:
            stage_by_idx[id(st)] = stage_name
    for idx, st in enumerate(tpl_rules):
        if idx < len(steps_ui):
            steps_ui[idx]["stage"] = stage_by_idx.get(id(st), "signin_flow")

    effective_signin = lifecycle["signin_flow"] or tpl_rules
    return {
        "sitename": site_name,
        "siteurl": site_url,
        "tpl": effective_signin,
        "signin_flow": effective_signin,
        "refresh_flow": lifecycle["refresh_flow"],
        "relogin_flow": lifecycle["relogin_flow"],
        "lifecycle": {k: len(v) for k, v in lifecycle.items()},
        "har": {"log": {"version": "1.2", "creator": {"name": "QD App Studio", "version": "1.0"}, "entries": har_entries, "pages": []}},
        "steps_ui": steps_ui,
        "rolling_keys": ["access_token", "refresh_token"],
    }


class SandboxOfflineError(RuntimeError):
    code = "sandbox_offline"


def sandbox_status():
    """Read the sidecar's atomic device/proxy heartbeat, shared via QD's config mount."""
    path = Path(os.environ.get("QD_APK_SANDBOX_STATUS_FILE") or
                Path(__file__).resolve().parents[1] / "config/apk-sandbox/status.json")
    offline = {"state": "offline", "code": "sandbox_offline"}
    try:
        with path.open(encoding="utf-8") as stream:
            status = json.loads(stream.read(4096))
        stamp = float(status["checked_at"])
        if not math.isfinite(stamp) or not 0 <= time.time() - stamp <= 30:
            return {**offline, "reason": "沙箱设备状态已过期"}
        if status.get("android_booted") is True and status.get("proxy_ready") is True and status.get("egress_ready") is True:
            return {"state": "ready", "code": "runtime_ready", "checked_at": stamp,
                    "arm64_ready": status.get("arm64_ready") is True,
                    "abis": [abi for abi in status.get("abis", []) if isinstance(abi, str)]}
    except (OSError, ValueError, KeyError, TypeError):
        return {**offline, "reason": "未检测到有效的沙箱设备状态"}
    return {**offline, "reason": "Android、代理或出口隔离尚未就绪"}


def build_demo_app_flows() -> List[Dict[str, Any]]:
    """Return realistic compliant sample mobile API & GraphQL traffic for App Studio Demo mode."""
    return [
        {
            "method": "POST",
            "url": "https://api.mobile-demo.example.com/oauth2/token",
            "status": 200,
            "duration_ms": 38.4,
            "mime": "application/json",
            "headers": [
                {"name": "User-Agent", "value": "DailyCheckinApp/3.2.0 (Android 13)"},
                {"name": "Content-Type", "value": "application/json"},
                {"name": "X-Timestamp", "value": "1733040000123"},
            ],
            "body": json.dumps({"grant_type": "refresh_token", "refresh_token": "rt_demo_seed_001", "timestamp": 1733040000123}),
            "response_body": json.dumps({"access_token": "at_demo_fresh_998", "refresh_token": "rt_demo_next_002", "expires_in": 7200}),
        },
        {
            "method": "GET",
            "url": "https://cdn.mobile-demo.example.com/assets/banner.webp",
            "status": 200,
            "duration_ms": 11.2,
            "mime": "image/webp",
            "headers": [],
            "body": "",
            "response_body": "",
        },
        {
            "method": "POST",
            "url": "https://api.mobile-demo.example.com/v2/checkin/daily",
            "status": 200,
            "duration_ms": 64.8,
            "mime": "application/json",
            "headers": [
                {"name": "Authorization", "value": "Bearer at_demo_fresh_998"},
                {"name": "Content-Type", "value": "application/json"},
                {"name": "Cookie", "value": "sid=s_demo_101; locale=zh-CN"},
            ],
            "body": json.dumps({"action": "daily_reward", "timestamp": 1733040000456, "nonce": "a9f4c2b1e8d01234", "sign": "e3b0c44298fc1c149afbf4c8996fb924"}),
            "response_body": json.dumps({"code": 0, "message": "签到成功", "data": {"reward_points": 10, "consecutive_days": 7}}),
        },
    ]


def _norm_coord(raw: Any, field_name: str) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法坐标 {field_name}") from exc
    if not (0.0 <= val <= 1.0):
        raise ValueError(f"坐标 {field_name} 超出归一化范围 [0, 1]")
    return round(val, 4)


def validate_ui_action(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize a recorded Android sandbox touch/key/text step."""
    if not isinstance(raw, dict):
        raise ValueError("动作步骤格式错误")
    etype = str(raw.get("type") or raw.get("event_type") or "").strip().lower()
    if etype not in _ALLOWED_UI_TYPES:
        raise ValueError(f"不支持的 UI 动作类型: {etype or '(empty)'}")

    label = str(raw.get("label") or "")[:64]
    selector = str(raw.get("selector") or "")[:96]
    if _CAPTCHA_LABEL_RE.search(label) or _CAPTCHA_LABEL_RE.search(selector):
        raise ValueError("禁止录制或自动操作人机验证组件")

    out: Dict[str, Any] = {"type": etype, "ts": round(float(raw.get("ts") or time.time()), 3)}
    if label:
        out["label"] = label
    if selector:
        out["selector"] = selector

    if etype == "tap":
        out["nx"] = _norm_coord(raw.get("nx"), "nx")
        out["ny"] = _norm_coord(raw.get("ny"), "ny")
    elif etype == "swipe":
        out["nx"] = _norm_coord(raw.get("nx"), "nx")
        out["ny"] = _norm_coord(raw.get("ny"), "ny")
        out["nx2"] = _norm_coord(raw.get("nx2"), "nx2")
        out["ny2"] = _norm_coord(raw.get("ny2"), "ny2")
        dur = int(raw.get("duration_ms") or 280)
        if not (50 <= dur <= 5000):
            raise ValueError("滑动耗时须在 50..5000 ms 之间")
        out["duration_ms"] = dur
    elif etype == "keyevent":
        key = str(raw.get("key") or "").strip().upper()
        if key not in _ALLOWED_UI_KEYS:
            raise ValueError(f"不支持的系统按键: {key}")
        out["key"] = key
    elif etype == "text":
        text = str(raw.get("text") or "")
        if not text or len(text) > 128:
            raise ValueError("文本注入长度须在 1..128 字符之间")
        out["text"] = text
    return out


def expand_swipe_kinematics(
    step: Dict[str, Any],
    *,
    viewport_width: float = 360.0,
    viewport_height: float = 800.0,
    seed: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Expand a normalized Android swipe step into a Minimum-Jerk touch trajectory."""
    validated = validate_ui_action(step) if "nx2" not in step or step.get("type") != "swipe" else step
    if validated.get("type") != "swipe":
        raise ValueError("仅支持对 swipe 动作生成触控运动学轨迹")
    vw = max(1.0, float(viewport_width))
    vh = max(1.0, float(viewport_height))
    pts = interpolate_drag_2d(
        float(validated["nx"]) * vw,
        float(validated["ny"]) * vh,
        float(validated["nx2"]) * vw,
        float(validated["ny2"]) * vh,
        profile="touch",
        duration_ms=float(validated.get("duration_ms") or 280),
        seed=seed,
    )
    return [
        {
            "nx": round(min(1.0, max(0.0, float(pt["x"]) / vw)), 4),
            "ny": round(min(1.0, max(0.0, float(pt["y"]) / vh)), 4),
            "t": int(pt["t"]),
            "radius": float(pt["radius"]),
        }
        for pt in pts
    ]


def build_apk_ui_macro(
    steps: Sequence[Dict[str, Any]],
    site_name: str = "App UI 兜底任务",
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build an ephemeral on-demand UI replay macro document (apk_ui_macro)."""
    if not steps:
        raise ValueError("UI 动作序列为空，无法保存兜底宏")
    if len(steps) > APK_MACRO_MAX_STEPS:
        raise ValueError(f"UI 动作步数超出上限 ({APK_MACRO_MAX_STEPS})")
    validated = [validate_ui_action(s) for s in steps]
    info = meta or {}
    return {
        "kind": "apk_ui_macro",
        "version": 1,
        "sitename": str(site_name or "App UI 兜底任务")[:80],
        "bundle": str(info.get("filename") or "demo.apk"),
        "abis": list(info.get("abis") or ["universal"]),
        "teardown_policy": "ephemeral_destroy",
        "steps": validated,
    }


async def _maybe_await(res: Any) -> Any:
    if inspect.isawaitable(res):
        return await res
    return res


async def replay_apk_ui_macro(
    macro: Dict[str, Any],
    env: Optional[Dict[str, Any]],
    *,
    rpc_runner: Any = None,
    teardown: Any = None,
) -> Dict[str, Any]:
    """Execute apk_ui_macro against an ephemeral sandbox runner and always teardown on exit."""
    if not isinstance(macro, dict) or macro.get("kind") != "apk_ui_macro":
        raise ValueError("无效的 apk_ui_macro 文档")
    raw_steps = macro.get("steps") or []
    if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > APK_MACRO_MAX_STEPS:
        raise ValueError("apk_ui_macro 缺少合法动作序列")
    steps = [validate_ui_action(s) for s in raw_steps]
    enriched_steps = [
        {**s, "trajectory": expand_swipe_kinematics(s)}
        if s["type"] == "swipe" and "trajectory" not in s
        else s
        for s in steps
    ]
    exec_macro = {**macro, "steps": enriched_steps}

    out_env = dict(env or {})
    variables = dict(out_env.get("variables") or {})
    out_env["variables"] = variables

    async def _run_teardown() -> None:
        cb = teardown or getattr(rpc_runner, "teardown", None)
        if callable(cb):
            await _maybe_await(cb(macro, out_env))

    try:
        if rpc_runner is not None:
            fn = getattr(rpc_runner, "replay", rpc_runner)
            result = await _maybe_await(fn(exec_macro, out_env))
        else:
            rpc_url = os.getenv("QD_APK_SANDBOX_RPC", "").strip()
            if not rpc_url:
                raise SandboxOfflineError("sandbox_offline: 未配置 APK 沙箱回放端点")
            if os.getenv("QD_APK_SANDBOX_ALLOW_LOCAL", "") != "1":
                blocked = check_sandbox_egress(rpc_url, resolve_dns=False)
                if blocked:
                    raise RuntimeError(f"APK 沙箱 RPC URL 被 SSRF 守卫拒绝: {blocked}")
            import aiohttp
            try:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        rpc_url,
                        json={"action": "replay_ui_macro", "macro": exec_macro, "variables": variables},
                        timeout=aiohttp.ClientTimeout(total=45),
                    ) as resp:
                        if resp.status >= 400:
                            raise RuntimeError(f"APK 沙箱回放失败 HTTP {resp.status}")
                        result = await resp.json()
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as exc:
                raise SandboxOfflineError("sandbox_offline: 无法连接 APK 沙箱回放端点") from exc

        if not isinstance(result, dict) or not any(result.get(k) for k in ("screen_text", "screenshot_sha256")):
            raise RuntimeError("沙箱未提供回放回执")
        if result.get("ok") is False or int(result.get("status", 200)) >= 400:
            raise RuntimeError("沙箱报告回放失败")
        res_dict = result
        screen_sig = f"{res_dict.get('screen_text', '')}\n{res_dict.get('message', '')}"
        if _CHALLENGE_SCREEN_RE.search(screen_sig):
            raise RuntimeError("HTTP 403 CHALLENGE_BLOCKED: 沙箱画面出现人机验证，已中止自动回放")

        cleanup = "，沙箱已销毁释放" if callable(teardown or getattr(rpc_runner, "teardown", None)) else ""
        msg_tail = f"UI 触控兜底回放完成（共 {len(steps)} 步{cleanup}）"
        receipt = str(res_dict.get("screen_text") or "").strip()
        if res_dict.get("screenshot_sha256"):
            variables["__screenshot_sha256__"] = str(res_dict["screenshot_sha256"])
        variables["__log__"] = f"{msg_tail} | {receipt}" if receipt else msg_tail
        return out_env
    finally:
        await _run_teardown()


@dataclass
class AppStudioSession:
    id: str
    owner: int
    mode: str
    meta: Dict[str, Any] = field(default_factory=dict)
    recording: bool = True
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    entries: List[Dict[str, Any]] = field(default_factory=list)
    ui_actions: List[Dict[str, Any]] = field(default_factory=list)
    seen_cookies: Dict[str, str] = field(default_factory=dict)
    ws_clients: set = field(default_factory=set)

    def add_flow(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        self.last_active = time.time()
        item = classify_traffic_entry(raw, len(self.entries) + 1, self.seen_cookies)
        if not item.get("blocked_reason"):
            self.entries.append(item)
        return item

    def add_ui_action(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        self.last_active = time.time()
        step = validate_ui_action(raw)
        if len(self.ui_actions) >= APK_MACRO_MAX_STEPS:
            raise ValueError(f"UI 动作步数已达上限 ({APK_MACRO_MAX_STEPS})")
        self.ui_actions.append(step)
        return step


class AppStudioManager:
    def __init__(self, ttl: int = SESSION_TTL_SECONDS):
        self.ttl = ttl
        self.sessions: Dict[str, AppStudioSession] = {}

    def prune(self, ttl: Optional[float] = None) -> int:
        eff_ttl = self.ttl if ttl is None else float(ttl)
        cutoff = time.time() - eff_ttl
        stale = [sid for sid, s in self.sessions.items() if s.last_active < cutoff]
        for sid in stale:
            self.sessions.pop(sid, None)
        return len(stale)

    def create(self, owner: int, mode: str, meta: Optional[Dict[str, Any]] = None, initial_flows: Sequence[Dict[str, Any]] = ()) -> AppStudioSession:
        self.prune()
        sid = secrets.token_urlsafe(18)
        sess = AppStudioSession(id=sid, owner=owner, mode=mode, meta=meta or {})
        for raw in initial_flows:
            sess.add_flow(raw)
        self.sessions[sid] = sess
        return sess

    def get(self, sid: str, owner: int) -> Optional[AppStudioSession]:
        self.prune()
        sess = self.sessions.get(sid)
        if not sess or sess.owner != owner:
            return None
        sess.last_active = time.time()
        return sess

    def close(self, sid: str, owner: int) -> bool:
        sess = self.sessions.get(sid)
        if not sess or sess.owner != owner:
            return False
        self.sessions.pop(sid, None)
        return True

"""User-authorized HAR sign-in template authoring with credential-free AI selection."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

from libs.ai_client import AIClient, AIClientError, parse_ai_response
from libs.signin_har import (
    MAX_BODY_BYTES, MAX_BODY_FIELDS, MAX_HAR_BYTES, MAX_HAR_ENTRIES, MAX_HEADERS, MAX_QUERY_FIELDS,
    response_text,
    _BUSINESS_FIELDS, _BUSINESS_VALUE, _EXTRA_AUTH_PATH, _add_business_slots, _build_safe_body,
    _build_safe_query_url, _draft_request, _extract_header_placeholders, _parse_har_input, _sanitize_placeholder_name,
)
from libs.signin_validation import (
    AUTH_FIELD,
    AUTH_PATH,
    CHALLENGE,
    CLOUDFLARE_VERIFICATION,
    SENSITIVE_VALUE,
    SIGNIN_PATH,
    WorkbenchError,
    capture_summary,
    is_public_signin_query,
    json_object as _json_object,
    masked_path,
    response_objects,
    unique_object as _unique_object,
    web_origin,
)

MAX_CANDIDATES = 24
MAX_SELECTED_STEPS = 6
MAX_RESPONSE_BYTES = 128 * 1024
MAX_JSON_DEPTH = 5
MAX_JSON_KEYS = 64
MAX_OUTCOMES_PER_CANDIDATE = 6

_STATIC_EXT = (
    ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".map", ".pdf", ".zip",
)


_CHALLENGE_HEADER = re.compile(
    r"(?i)^(?:cf-mitigated|cf-chl-bypass|x-vercel-mitigated|x-waf-event)$"
)

_PROTECTION_BODY = re.compile(
    r"(?i)cf-browser-verification|cf_chl_opt|challenge-platform|turnstile|"
    r"g-recaptcha|h-captcha|geetest|attention required!?\s*\|\s*cloudflare|"
    r"<title>\s*(?:just a moment|attention required|安全验证|访问验证|人机验证)|"
    r"<input[^>]+type=[\"']?password\b"
)

_NEGATED_SUCCESS = re.compile(
    r"(?i)(?:尚未|还未|未|请先|点击|立即|去)(?:签到|打卡)|"
    r"not\s+(?:yet\s+)?checked\s*in|haven'?t\s+checked\s*in|"
    r"签到失败|打卡失败|check[-_\s]?in\s+failed"
)

_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~-\u4e00-\u9fff]{1,64}$")
_JSON_KEY = r'"[A-Za-z0-9_.-]{1,40}"'
_JSON_STRING = r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
_JSON_SCALAR = rf'(?:{_JSON_STRING}|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)'

_SIGNIN_STATE_KEYS = ("checked_in", "signed", "is_signed", "signed_in")
_SIGNIN_SPECIFIC_BOOL_KEYS = frozenset(_SIGNIN_STATE_KEYS)
# Insertion order is also the stable order of condition indices supplied to the model.
_BOOL_INT_SUCCESS_ALLOWLIST: Dict[str, Tuple[Any, ...]] = {
    "code": (0, 200),
    "status": (0, 1, 200, True),
    **dict.fromkeys(("ret", "retcode"), (0, 200)),
    **dict.fromkeys(("errcode", "errno"), (0,)),
    **dict.fromkeys(("ok", "success", *_SIGNIN_STATE_KEYS), (True, 1)),
}

_MESSAGE_KEYS = ("msg", "message", "errmsg", "info", "desc", "detail", "result", "status_text")

_KNOWN_SUCCESS_PHRASES: Tuple[str, ...] = (
    "今日已签到", "已经签到", "签到成功", "重复签到", "已签到", "今日已打卡", "打卡成功", "已打卡",
    "already checked in", "check-in successful", "checkin successful", "checked in",
)

_EXPLICIT_SIGNIN_SEGMENT = re.compile(
    r"(?i)(?:^|[/_.-])(?:check[-_]?in|attendance|qiandao|daily[-_]?sign|"
    r"signin|sign|punch|签到|打卡)(?:$|[/_.-])"
)
_FAILURE_PATTERN = (
    r"(?i)请(?:先|重新)登录|登录(?:已?失效|已?过期)|安全验证已失效|"
    r"performing\s+security\s+verification|verify you are human|login required|签到失败|打卡失败"
)

_SYSTEM_PROMPT = (
    "你是 QD 签到模板选择器。你只能根据给定的候选请求摘要，选择已观测到的候选 id "
    "以及预先计算的响应条件索引 condition_indices。\n"
    "严格禁止编写 URL、请求体、请求头、正则、脚本或任何未出现在候选列表中的字段。\n"
    "优先选择显式的签到 POST 或 GET 请求，保持录制顺序。"
    "business_dependencies 中的 source_id 是对应 target_id 的准备请求，"
    "由 QD 自动串接，无需为准备请求选择签到成功条件。\n"
    '只输出严格 JSON：{"steps": [{"id": 整数ID, "condition_indices": [整数索引]}]}'
)


@dataclass(frozen=True)
class PrecomputedCondition:
    index: int
    key: str
    value: Any
    regex: str
    signin_specific: bool = False


@dataclass
class _DraftCandidate:
    id: int
    order: int
    method: str
    path: str
    masked_path: str
    resource_type: str
    status: int
    signin_hint: bool
    has_signin_evidence: bool
    has_cookie: bool
    has_auth: bool
    request_template: Dict[str, Any]
    conditions: List[PrecomputedCondition] = field(default_factory=list)
    score: int = 0
    response_fields: Dict[str, str] = field(default_factory=dict, repr=False)
    input_fields: Dict[Tuple[str, str], str] = field(default_factory=dict, repr=False)

    def summary(self, path):
        return {"id": self.id, "method": self.method, "path": path, "status": self.status}


@dataclass(frozen=True)
class _BusinessBinding:
    source: int
    target: int
    slot: str
    key: str

    @property
    def variable(self) -> str:
        return f"qd_link_{self.source}_{self.key}"


@dataclass
class _ScanSummary:
    same_origin: int = 0
    ordinary_responses: int = 0
    supported_requests: int = 0
    missing_response: int = 0

    def failure_message(self, challenge_seen: int) -> str:
        if challenge_seen:
            return "抓包中检测到登录或安全验证页面。请先在浏览器完成验证，再录制签到。"
        if not self.same_origin:
            return "HAR 中没有与填写网址同源的请求。请填写实际签到页地址，重新导出该页面的签到记录。"
        if not self.ordinary_responses:
            return "HAR 中没有成功返回的同源签到请求。请登录后录制签到动作，等站点显示结果再导出。"
        if not self.supported_requests:
            return "同源请求的参数或格式暂不支持生成模板。可改用工作台的在线录制。"
        if self.missing_response:
            return "同源请求没有明确的签到特征，且部分响应缺少可读取的正文。请等签到结果出现后再导出脱敏 HAR，或改用在线录制。"
        return "找到同源请求，但未识别到签到动作或签到回执。请从点击签到开始录制，等站点显示结果后再导出。"


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_ordinary_path(raw_path: str) -> Optional[str]:
    if not isinstance(raw_path, str):
        return None
    path = unquote(raw_path)
    if not path.startswith("/") or len(path) > 240 or AUTH_PATH.search(path) or _EXTRA_AUTH_PATH.search(path):
        return None
    segments = path[1:].split("/")
    if len(segments) > 10:
        return None
    if not segments[-1]:
        segments.pop()  # Only the final slash may have an empty segment.
    if any(s in (".", "..") or not _PATH_SEGMENT_RE.fullmatch(s) or SENSITIVE_VALUE.search(s) for s in segments):
        return None
    return path


def _check_json_depth(obj: Any, depth: int = 0) -> bool:
    if depth > MAX_JSON_DEPTH:
        return False
    if isinstance(obj, (dict, list)):
        if len(obj) > MAX_JSON_KEYS:
            return False
        if isinstance(obj, dict) and not all(isinstance(k, str) and len(k) <= 64 for k in obj):
            return False
        values = obj.values() if isinstance(obj, dict) else obj
        return all(_check_json_depth(v, depth + 1) for v in values)
    return obj is None or isinstance(obj, (str, int, float, bool))


def _is_challenge_or_protection(
    status: int, resp_headers: Sequence[Tuple[str, str]], resp_text: str,
) -> bool:
    def matches(text):
        return any(pattern.search(text) for pattern in (CHALLENGE, CLOUDFLARE_VERIFICATION, _PROTECTION_BODY))

    if status in (401, 403, 429, 503) and matches(resp_text):
        return True
    for name, value in resp_headers:
        if _CHALLENGE_HEADER.match(name):
            return True
        if name.lower() == "server" and "cloudflare" in value.lower() and _PROTECTION_BODY.search(resp_text):
            return True
    return matches(resp_text[:4096])


def _match_known_phrase(text: str) -> Optional[str]:
    if not text or len(text) > 240 or _NEGATED_SUCCESS.search(text):
        return None
    lower = text.lower()
    return next((phrase for phrase in _KNOWN_SUCCESS_PHRASES if phrase in lower), None)


def _extract_precomputed_conditions(resp_text: str, mime_type: str) -> List[PrecomputedCondition]:
    if not resp_text or len(resp_text) > MAX_RESPONSE_BYTES:
        return []
    text = resp_text.strip()
    obj = None
    if text.startswith("{") and ("json" in mime_type.lower() or text.endswith("}")):
        obj = _json_object(text, unique=False)
    if obj is None or not _check_json_depth(obj):
        phrase = _match_known_phrase(text[:240])
        return [PrecomputedCondition(0, "text", phrase, "(?i)" + re.escape(phrase), True)] if phrase else []

    conditions = []
    seen = set()

    def add(key, value, pattern, signin_specific):
        if (key, value) not in seen and len(conditions) < MAX_OUTCOMES_PER_CANDIDATE:
            seen.add((key, value))
            conditions.append(PrecomputedCondition(len(conditions), key, value, pattern, signin_specific))

    for fields in response_objects(obj):
        for key, allowed in _BOOL_INT_SUCCESS_ALLOWLIST.items():
            value = fields.get(key)
            if any(type(value) is type(item) and value == item for item in allowed):
                pattern = rf'"{key}"\s*:\s*{re.escape(json.dumps(value))}(?=\s*[,}}])'
                add(key, value, pattern, key in _SIGNIN_SPECIFIC_BOOL_KEYS)
        for key in _MESSAGE_KEYS:
            value = fields.get(key)
            phrase = _match_known_phrase(value.strip()) if isinstance(value, str) else None
            if phrase:
                add(key, phrase, rf'(?i)"{key}"\s*:\s*"[^"]*{re.escape(phrase)}', True)
    return conditions


def _business_guard(key: str) -> str:
    # Match exactly one named field in a flat object, with the value in group 1.
    field = json.dumps(key)
    other = rf'(?!{field}\s*:){_JSON_KEY}\s*:\s*{_JSON_SCALAR}'
    return (
        rf'\A(?=[\s\S]{{1,{MAX_RESPONSE_BYTES}}}\Z)\s*\{{\s*(?:{other}\s*,\s*){{0,{MAX_JSON_KEYS - 1}}}'
        rf'{field}\s*:\s*"({_BUSINESS_VALUE})"\s*(?:,\s*{other}\s*){{0,{MAX_JSON_KEYS - 1}}}\}}\s*\Z'
    )


def _business_response(text: str, mime_type: str) -> Dict[str, str]:
    if not text or len(text) > MAX_RESPONSE_BYTES or "json" not in mime_type.lower():
        return {}
    obj = _json_object(text, max_keys=MAX_JSON_KEYS)
    if obj is None:
        return {}
    if any(AUTH_FIELD.search(key) or _EXTRA_AUTH_PATH.search(key) or _PROTECTION_BODY.search(key) for key in obj):
        return {}
    result = {}
    for key in sorted(_BUSINESS_FIELDS & obj.keys()):
        match = re.fullmatch(_business_guard(key), text)
        if match and match[1] == obj[key]:
            result[key] = match[1]
    return result


def _collect_candidates(
    entries: Sequence[Dict[str, Any]], origin: str, scan: Optional[_ScanSummary] = None
) -> Tuple[List[_DraftCandidate], int]:
    eligible: List[_DraftCandidate] = []
    challenge_seen = 0
    scan = scan if scan is not None else _ScanSummary()
    for order, entry in enumerate(entries):
        req, resp = entry.get("request"), entry.get("response")
        if not isinstance(req, dict) or not isinstance(resp, dict):
            continue

        url = req.get("url")
        method = str(req.get("method") or "").upper()
        try:
            if web_origin(url) != origin:
                continue
        except ValueError:
            continue
        scan.same_origin += 1
        if method not in ("GET", "POST"):
            continue

        parsed = urlsplit(url)
        if parsed.fragment:
            continue
        path = _validate_ordinary_path(parsed.path or "/")
        if path is None:
            continue

        content = resp.get("content") if isinstance(resp.get("content"), dict) else {}
        mime_type = str(content.get("mimeType") or "")
        if path.lower().endswith(_STATIC_EXT) and "json" not in mime_type.lower():
            continue

        status = resp.get("status")
        if not _is_strict_int(status):
            continue

        raw_resp_headers = resp.get("headers") if isinstance(resp.get("headers"), list) else []
        resp_headers: List[Tuple[str, str]] = [
            (str(h.get("name") or ""), str(h.get("value") or ""))
            for h in raw_resp_headers[:MAX_HEADERS]
            if isinstance(h, dict)
        ]
        resp_text = response_text(content, MAX_RESPONSE_BYTES)

        if _is_challenge_or_protection(status, resp_headers, resp_text):
            challenge_seen += 1
            continue

        if not 200 <= status < 300:
            continue
        scan.ordinary_responses += 1

        draft = _draft_request(req, origin, path, parsed, method)
        if draft is None:
            continue
        request_template, observed, public_route, has_cookie, has_auth = draft
        scan.supported_requests += 1
        if not resp_text.strip():
            scan.missing_response += 1

        conditions = _extract_precomputed_conditions(resp_text, mime_type)
        has_explicit_outcome = any(c.signin_specific for c in conditions)
        # A public query can identify the plugin page as well as the actual action.
        # Require a live sign-in response before treating that route as an action.
        signin_hint = bool(SIGNIN_PATH.search(path) or _EXPLICIT_SIGNIN_SEGMENT.search(path)
                           or (public_route and has_explicit_outcome))
        has_signin_evidence = signin_hint or has_explicit_outcome

        # Require recognizable sign-in evidence for mutation candidates.
        if method == "POST" and not has_signin_evidence:
            continue

        if signin_hint:
            score = 100 if method == "POST" else 70
        elif has_explicit_outcome:
            score = 85 if method == "POST" else 60
        else:
            score = 20 if conditions else 0

        resource_type = str(entry.get("_resourceType") or "xhr").lower()
        eligible.append(
            _DraftCandidate(
                id=0, order=order, method=method, path=path, masked_path=masked_path(path),
                resource_type=resource_type if resource_type in ("document", "fetch", "xhr") else "xhr",
                status=status, score=score, conditions=conditions,
                signin_hint=signin_hint, has_signin_evidence=has_signin_evidence,
                has_cookie=has_cookie, has_auth=has_auth, request_template=request_template,
                response_fields=_business_response(resp_text, mime_type) if method == "GET" and not has_signin_evidence else {},
                input_fields=observed,
            )
        )

    if len(eligible) > MAX_CANDIDATES:
        ranked = sorted(eligible, key=lambda c: c.score, reverse=True)
        omitted_fields = {item for c in ranked[MAX_CANDIDATES:] for item in c.response_fields.items()}
        eligible = sorted(ranked[:MAX_CANDIDATES], key=lambda c: c.order)
        for cand in eligible:
            cand.response_fields = {
                key: value for key, value in cand.response_fields.items() if (key, value) not in omitted_fields
            }

    for idx, cand in enumerate(eligible, start=1):
        cand.id = idx
    return eligible, challenge_seen


def _find_bindings(candidates: Sequence[_DraftCandidate]) -> List[_BusinessBinding]:
    bindings = []
    sources: Dict[Tuple[str, str], List[int]] = {}
    for cand in candidates:
        if cand.has_signin_evidence:
            for (slot, key), value in cand.input_fields.items():
                possible = sources.get((key, value), [])
                if len(possible) == 1:
                    bindings.append(_BusinessBinding(possible[0], cand.id, slot, key))
        # Sources with their own unknown inputs aren't safe to pull in automatically.
        if cand.response_fields and "{{" not in cand.request_template["url"]:
            for key, value in cand.response_fields.items():
                sources.setdefault((key, value), []).append(cand.id)
    return bindings


def _build_model_messages(
    candidates: Sequence[_DraftCandidate], bindings: Sequence[_BusinessBinding]
) -> List[Dict[str, str]]:
    payload = {
        "candidates": [
            {
                **cand.summary(cand.masked_path),
                "type": cand.resource_type,
                "signin_hint": cand.signin_hint,
                "outcomes": [
                    {"index": cond.index, "key": cond.key, "value": cond.value}
                    for cond in cand.conditions
                ],
            }
            for cand in candidates
        ],
        "business_dependencies": [
            {"source_id": item.source, "target_id": item.target, "field": item.key}
            for item in bindings
        ],
    }
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _validate_model_selection(
    raw_result: Any, by_id: Dict[int, _DraftCandidate]
) -> List[Tuple[_DraftCandidate, List[PrecomputedCondition]]]:
    if not isinstance(raw_result, dict):
        raise WorkbenchError("AI 返回结果格式无效")
    if raw_result.keys() != {"steps"}:
        raise WorkbenchError("AI 返回了未授权的顶层字段")

    raw_steps = raw_result["steps"]
    if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > MAX_SELECTED_STEPS:
        raise WorkbenchError("AI 未选择有效的签到步骤（需 1 到 6 步）")

    selections = {}
    for item in raw_steps:
        if not isinstance(item, dict):
            raise WorkbenchError("AI 步骤项格式无效")
        if item.keys() - {"id", "condition_indices"} or "id" not in item:
            raise WorkbenchError("AI 步骤项包含未授权字段")
        cid = item["id"]
        if not _is_strict_int(cid) or cid not in by_id:
            raise WorkbenchError("AI 选择了不存在的候选请求")
        if cid in selections:
            raise WorkbenchError(f"AI 重复选择了候选请求 ID: {cid}")

        cand = by_id[cid]
        raw_indices = item.get("condition_indices", [])
        if raw_indices is None:
            raw_indices = []
        if not isinstance(raw_indices, list) or len(raw_indices) > len(cand.conditions):
            raise WorkbenchError("AI 返回的响应断言索引列表无效")

        if (not all(_is_strict_int(i) and 0 <= i < len(cand.conditions) for i in raw_indices)
                or len(set(raw_indices)) != len(raw_indices)):
            raise WorkbenchError("AI 选择了无效的响应断言索引")
        selections[cid] = (cand, [cand.conditions[i] for i in raw_indices])
    if not any(cand.has_signin_evidence for cand, _ in selections.values()):
        raise WorkbenchError("所选请求缺少明确的签到特征，无法生成签到草稿")
    return sorted(selections.values(), key=lambda pair: pair[0].order)


def _rule_regex(pattern, source="content", **fields):
    return {"re": pattern, "from": source, **fields}


def _local_selection(candidates):
    # A status query often follows the action. Prefer a single captured POST.
    matches = [candidate for candidate in candidates if candidate.has_signin_evidence]
    actions = [candidate for candidate in matches if candidate.method == "POST"] or matches
    if len(actions) != 1:
        raise WorkbenchError("发现多个可能的签到请求，请仅保留一次签到操作后再分析")
    action = actions[0]
    # Generic HTTP/API success cannot confirm a check-in.
    return [(action, [condition for condition in action.conditions if condition.signin_specific])]


async def author_template(har: Any, site: str, client: Optional[AIClient] = None) -> Dict[str, Any]:
    """Generate a credential-free QD sign-in draft template from a user-authorized HAR."""
    try:
        origin = web_origin(site)
    except ValueError as exc:
        raise WorkbenchError(str(exc)) from exc

    entries = _parse_har_input(har)
    scan = _ScanSummary()
    candidates, challenge_seen = await asyncio.to_thread(_collect_candidates, entries, origin, scan)

    if not any(c.has_signin_evidence for c in candidates):
        raise WorkbenchError(scan.failure_message(challenge_seen))

    ai = client if client is not None else AIClient()
    bindings = _find_bindings(candidates)
    by_id = {cand.id: cand for cand in candidates}
    if ai.enabled:
        messages = _build_model_messages(candidates, bindings)
        try:
            raw_content = await ai.chat(messages, response_format={"type": "json_object"}, temperature=0.1)
            parsed_output = parse_ai_response(raw_content)
        except AIClientError as exc:
            raise WorkbenchError("模型未能返回有效的签到草稿，请重试") from exc
        selections = _validate_model_selection(parsed_output, by_id)
    else:
        selections = _local_selection(candidates)

    selected_ids = {cand.id for cand, _ in selections}
    applied_bindings = [binding for binding in bindings if binding.target in selected_ids]
    missing_sources = {binding.source for binding in applied_bindings} - selected_ids
    if len(selected_ids) + len(missing_sources) > MAX_SELECTED_STEPS:
        raise WorkbenchError("签到请求和依赖的准备步骤超过 6 步，请缩短录制范围后再分析")
    if missing_sources:
        selections.extend((by_id[source], []) for source in missing_sources)
        selections.sort(key=lambda pair: pair[0].order)
    step_number = {cand.id: idx for idx, (cand, _) in enumerate(selections, start=1)}
    steps: List[Dict[str, Any]] = []
    warnings: List[str] = []
    receipt_step = next(c.id for c, _ in reversed(selections) if c.has_signin_evidence)

    for idx, (cand, chosen_conditions) in enumerate(selections, start=1):
        request = dict(cand.request_template)
        success_asserts = [_rule_regex(cond.regex) for cond in chosen_conditions]
        extracted = {}
        for binding in applied_bindings:
            if cand.id == binding.source:
                extracted[binding.variable] = _business_guard(binding.key)
            if cand.id == binding.target:
                field_name = "url" if binding.slot == "query" else "data"
                old = "{{" + _sanitize_placeholder_name(binding.slot, binding.key) + "|"
                request[field_name] = request[field_name].replace(old, "{{" + binding.variable + "|")
        if extracted:
            guards = "".join(rf"(?={pattern})" for pattern in extracted.values())
            success_asserts = [_rule_regex(guards), _rule_regex(r"^2\d\d$", "status")]
        if not success_asserts:
            warnings.append(
                f"步骤 {idx}（{cand.method} {cand.path}）未匹配到受支持的成功断言字段，"
                "草稿未经验证，请在编辑器中手动补充成功断言"
            )
            if cand.has_signin_evidence:
                # Require a real assertion before the draft can succeed.
                success_asserts = [_rule_regex("(?!)")]
        rule = {
            "success_asserts": success_asserts,
            "failed_asserts": [_rule_regex(_FAILURE_PATTERN)],
            "extract_variables": [_rule_regex(pattern, name=name) for name, pattern in extracted.items()],
        }
        if cand.id == receipt_step:
            rule["signin_receipt"] = True
        steps.append({"comment": f"签到步骤 {idx}: {cand.method} {cand.path}", "request": request, "rule": rule})

    unverified_count = len(warnings)
    if not any(cand.has_signin_evidence and conditions for cand, conditions in selections):
        warnings.append("这份草稿缺少签到成功的响应证据。请在编辑器里补充成功条件后再试跑。")
    if not any(cand.has_cookie or cand.has_auth for cand, _ in selections):
        warnings.append("抓包中未包含 Cookie 或 Authorization 请求头，如需登录态请在编辑器中补充凭据变量")

    if challenge_seen:
        warnings.append(f"已自动跳过 {challenge_seen} 条验证或站点防护响应")

    guidance = "，请在编辑器中填入本地凭据后测试"
    if unverified_count:
        guidance = f"（含 {unverified_count} 个未验证步骤，请补充成功断言并配置本地凭据后测试）"

    return {
        "steps": steps,
        "warnings": warnings,
        "summary": f"已为 {origin} 生成 {len(steps)} 个签到草稿步骤{guidance}",
        "bindings": [
            {
                "source_step": step_number[binding.source],
                "target_step": step_number[binding.target],
                "field": binding.key,
                "location": binding.slot,
                "variable": binding.variable,
            }
            for binding in applied_bindings
        ],
        "candidates": [
            {**cand.summary(cand.path), "selected": cand.id in step_number}
            for cand in candidates
        ],
        "site": origin,
    }

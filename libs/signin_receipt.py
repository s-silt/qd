"""Bounded, credential-free evidence for a single template trial."""

import json
import math
import re
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, quote_plus, unquote, urlsplit

from libs.ai.har_redaction import redact_text
from libs.ai.redact import redact_secrets
from libs.rolling_session import SigninStatus, classify_signin_outcome
from libs.signin_validation import is_public_signin_query, json_object, response_objects, unique_object as _unique_object

_MAX_BODY = 64 * 1024
_HEAD_STEPS = 40
_TAIL_STEPS = 10
_SIGNIN_PATH = re.compile(
    r"(?:^|[/_.-])(?:check[-_]?in|attendance|qiandao|daily[-_]?sign|sign[-_]?in|sign|punch|签到|打卡)(?:$|[/_.-])",
    re.I,
)
_MESSAGES = {
    "signed_in": ("签到成功", "打卡成功", "check-in successful", "checkin successful"),
    "already_signed": ("今日已签到", "今天已签到", "已经签到", "重复签到", "已签到", "already checked in"),
    "failed": ("签到失败", "打卡失败", "check-in failed", "checkin failed"),
}
_SIGNIN_STATE = ("checked_in", "signed", "is_signed")
_DETAILS = (
    ("reward_points", "本次获得积分"), ("earned_points", "本次获得积分"),
    ("points", "积分"), ("total_points", "总积分"),
    ("consecutive_days", "连续签到天数"), ("streak", "连续签到天数"),
    ("signin_days", "累计签到天数"), ("checkin_days", "累计签到天数"),
    ("checkin_date", "签到日期"), ("attendance_date", "签到日期"),
)
_PLAIN_REPLY = re.compile(
    r"(?:签到成功|打卡成功|(?:今天|今日)?已签到|已经签到|重复签到|签到失败|打卡失败|"
    r"check-?in successful|already checked in|check-?in failed)[。！!.]?", re.I,
)
_LOG_ENTRY = re.compile(
    r"(本次获得积分|本次积分|总积分|当前积分|积分|连续签到天数|累计签到天数|签到日期)"
    r"[：:]\s*(-?\d{1,9}(?:\.\d{1,2})?|(?:19|20)\d{2}-\d{2}-\d{2})\s*(?:天|分)?"
)
_NUMBER = re.compile(r"-?\d{1,9}(?:\.\d{1,2})?")
_REWARD_REPLY = re.compile(
    r"(?:签到成功|打卡成功)[。！!，,、\s]+(?:本次)?(?:获得|奖励)\s*(\d{1,9})\s*(?:积分|分)[。！!.]?"
)
_TRIAL_ERROR_DROP_LINE = re.compile(r"^(?:Failed at \d+/\d+|Request URL\s*:)", re.I)
_TRIAL_ERROR_PREFIX = re.compile(r"^Error\s*:\s*", re.I)


def collect_trial_known_values(variables) -> list:
    """Gather user-supplied variable values and proxy credentials for trial error redaction."""
    if not isinstance(variables, dict):
        return []
    values = []
    for k, v in variables.items():
        ks = str(k)
        if ks in ("_proxy", "_binux_proxy") and isinstance(v, str) and v.strip():
            try:
                parsed = urlsplit(v.strip())
                if parsed.password:
                    values.append(parsed.password)
                    values.append(unquote(parsed.password))
                if parsed.username:
                    values.append(parsed.username)
                    values.append(unquote(parsed.username))
            except ValueError:
                pass
            continue
        if ks.startswith("_"):
            continue
        values.append(v)
    return values


def sanitize_trial_error(raw_error, known_values=()) -> str:
    """Extract a concise, credential-scrubbed error summary for editor trial diagnostics."""
    if not isinstance(raw_error, str) or not raw_error.strip():
        return ""
    text = raw_error.replace("\\r\\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    kept = []
    for line in text.splitlines():
        item = line.strip()
        if not item or _TRIAL_ERROR_DROP_LINE.match(item):
            continue
        item = _TRIAL_ERROR_PREFIX.sub("", item).strip().rstrip(",")
        if item:
            kept.append(item)
    if not kept:
        return ""
    cleaned = "; ".join(kept)
    expanded = []
    seen = set()
    for val in known_values or ():
        if not isinstance(val, (str, int, float)) or isinstance(val, bool):
            continue
        s = str(val).strip()
        if not (4 <= len(s) <= 1024):
            continue
        for variant in (
            s,
            quote(s, safe=""),
            quote_plus(s),
            json.dumps(s, ensure_ascii=False)[1:-1],
            repr(s)[1:-1],
        ):
            if len(variant) >= 4 and variant not in seen:
                seen.add(variant)
                expanded.append(variant)
    scrubbed = redact_secrets(redact_text(cleaned, known=tuple(expanded)))
    collapsed = re.sub(r"\s+", " ", scrubbed).strip()
    if len(collapsed) > 160:
        return collapsed[:157] + "..."
    return collapsed


def _no_receipt(message="站点响应里没有可确认的签到回执。"):
    return {"outcome": "unconfirmed", "message": message, "details": []}


def _task_site(url):
    if url.scheme != 'https':
        return None
    if url.netloc == 'm.mcloud.139.com' and url.path == '/ycloud/signin/page/infoV3' and url.query == 'client=out' and not url.fragment:
        return 'cmcc_mcloud_status'
    if url.netloc.lower() in ('glados.rocks', 'glados.rocks:443') and url.path == '/api/user/checkin':
        return 'glados'
    if url.netloc.lower() in ('api.v2.rainyun.com', 'api.v2.rainyun.com:443') and url.path == '/user/reward/tasks':
        return 'rainyun'
    return None


def _mcloud_status(obj):
    def flag(value):
        return value is True or type(value) is int and value == 1 or value == '1'

    code = obj.get('code')
    if code in (90001, '90001'):
        return {'outcome': 'failed', 'message': '云盘登录状态失效，请在官网重新登录。', 'details': []}
    result = obj.get('result')
    cal = result.get('cal') if isinstance(result, dict) else None
    if (type(code) is int and code == 0 or code == '0') and isinstance(cal, list) and all(isinstance(row, dict) for row in cal):
        today = [row for row in cal if flag(row.get('t'))]
        day = datetime.now(timezone(timedelta(hours=8))).day
        if len(today) == 1 and flag(today[0].get('currentMonth')):
            row = today[0]
            d = row.get('d')
            if (type(d) is int and d == day or isinstance(d, str) and d in (str(day), f'{day:02d}')):
                if flag(row.get('s')):
                    return {'outcome': 'already_signed', 'message': '云盘日历确认今日已签到；本任务未执行签到或领奖。', 'details': []}
                if row.get('s') is False or type(row.get('s')) is int and row['s'] == 0 or row.get('s') == '0':
                    return {'outcome': 'failed', 'message': '云盘日历显示今日尚未签到，请在官方 App 手工签到。', 'details': []}
    return {'outcome': 'failed', 'message': '未取得可确认今日签到状态的云盘日历回执。', 'details': []}


def _task_receipt(site, obj):
    if site == 'cmcc_mcloud_status':
        return _mcloud_status(obj)
    code = obj.get('code')
    message = obj.get('message')
    text = message.strip().lower() if isinstance(message, str) else ''
    if type(code) is int and obj.get('success') is not False:
        if site == 'rainyun':
            if code == 200:
                return {'outcome': 'signed_in', 'message': '雨云已确认签到请求成功。', 'details': []}
            if code == 30011 and re.fullmatch(r'(?:今天|今日|该任务今日)?(?:已(?:经)?签到(?:过)?|已(?:经)?完成(?:该任务)?)了?[。！!]?', text):
                return {'outcome': 'already_signed', 'message': '雨云返回今日已完成。', 'details': []}
        else:
            if code == 1 and (obj.get('repeated') is True or text.startswith(('already checked in', 'checkin repeats', "today's observation logged"))):
                return {'outcome': 'already_signed', 'message': 'GLaDOS 返回今日已签到。', 'details': []}
            points = obj.get('points')
            awarded = re.fullmatch(r'checkin! got \d+(?:\.\d+)? points?(?: \([^()]*\))?[.!]?', text)
            if code == 0 and obj.get('repeated') is not True and (awarded or
                    type(points) in (int, float) and 0 < points <= 10**9 and not re.search('fail|error|cloudflare', text)):
                return {'outcome': 'signed_in', 'message': 'GLaDOS 已确认签到成功。', 'details': []}
    return {'outcome': 'failed', 'message': '站点没有返回可确认的签到结果。', 'details': []}


def site_signin_receipt(response, url):
    raw_status = getattr(response, "code", None)
    status = raw_status if type(raw_status) is int and 100 <= raw_status < 599 else None
    actual_url = getattr(response, "effective_url", "") or url
    try:
        parsed = urlsplit(actual_url)
        declared = urlsplit(url)
    except ValueError:
        return _no_receipt()
    site = _task_site(declared)
    missing = _task_receipt(site, {}) if site else _no_receipt()
    if status is None or not response.body or len(response.body) > _MAX_BODY:
        return missing
    if (
        declared.scheme not in ("http", "https")
        or parsed.scheme not in ("http", "https")
        or parsed.hostname != declared.hostname
        or not (site and _task_site(parsed) == site or
            _SIGNIN_PATH.search(unquote(parsed.path))
            or is_public_signin_query(parsed.path, parsed.query)
        )
    ):
        return missing
    mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if mime != "application/json" and not mime.endswith("+json") and mime != "text/plain":
        return missing
    text = response.body.decode("utf-8-sig", "replace").strip()
    auth = classify_signin_outcome(True, status, body_text=text, location=response.headers.get('Location', ''),
                                   request_url=url, effective_url=actual_url)
    if auth == SigninStatus.AUTH_EXPIRED:
        return {'outcome': 'failed', 'message': '站点要求重新登录。', 'details': []}
    if auth == SigninStatus.CHALLENGE_BLOCKED:
        return {'outcome': 'failed', 'message': '站点要求完成人机验证。', 'details': []}
    if site:
        obj = json_object(text) if status == 200 and _task_site(parsed) == site and mime != 'text/plain' else None
        return _task_receipt(site, obj or {})
    if mime == "text/plain":
        if not (_PLAIN_REPLY.fullmatch(text) or _REWARD_REPLY.fullmatch(text)):
            return _no_receipt()
        containers = [{"message": text}]
    else:
        obj = json_object(text)
        if obj is None:
            return _no_receipt()
        containers = response_objects(obj)

    phrases = [
        value.strip().lower()
        for item in containers
        for key in ("message", "msg", "status_text")
        for value in [item.get(key)]
        if isinstance(value, str) and len(value) <= 80
    ]
    rewards = [match[1] for value in phrases if (match := _REWARD_REPLY.fullmatch(value))]
    phrases = [value.rstrip("。！!.") for value in phrases]
    state = [item[key] for item in containers for key in _SIGNIN_STATE if key in item]
    if any(value in _MESSAGES["failed"] for value in phrases):
        return {"outcome": "failed", "message": "站点返回「签到失败」。", "details": []}
    if not 200 <= status < 300 or any(value is False or type(value) is int and value == 0 for value in state):
        return _no_receipt()

    if any(value in _MESSAGES["already_signed"] for value in phrases):
        outcome, message = "already_signed", "站点返回「已签到」。"
    elif (
        (rewards or any(value in _MESSAGES["signed_in"] for value in phrases))
        and not any(item.get("success") is False for item in containers)
    ):
        outcome, message = "signed_in", "站点返回「签到成功」。"
    elif any(value is True or type(value) is int and value == 1 for value in state):
        outcome, message = "already_signed", "站点返回的签到状态为已签到。"
    else:
        return _no_receipt()

    details = {}
    for key, label in _DETAILS:
        for item in containers:
            value = item.get(key)
            if key.endswith("_date"):
                if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    continue
                try:
                    value = date.fromisoformat(value).isoformat()
                except ValueError:
                    continue
            elif type(value) in (int, float) and abs(value) <= 10**9 and math.isfinite(value):
                value = str(value)
            elif isinstance(value, str) and _NUMBER.fullmatch(value):
                pass
            else:
                continue
            details.setdefault(label, value)
    if outcome == "signed_in" and rewards and len(set(rewards)) == 1:
        details.setdefault("本次获得积分", rewards[0])
    return {
        "outcome": outcome, "message": message,
        "details": [{"label": label, "value": value} for label, value in details.items()],
    }


def receipt_log(receipt):
    lines = [receipt["message"]]
    lines.extend(f"{item['label']}：{item['value']}" for item in receipt["details"])
    return r"\r\n".join(lines)


class SigninTrial:
    def __init__(self):
        self.start = time.perf_counter()
        self.head = []
        self.tail = deque(maxlen=_TAIL_STEPS)
        self.count = 0
        self.receipt = _no_receipt()

    def observe(self, entry, response, success, assertions):
        raw_status = getattr(response, "code", None)
        requested_url = entry["request"]["url"]
        internal = requested_url.lstrip().startswith("api://")
        status = raw_status if not internal and type(raw_status) is int and 100 <= raw_status < 599 else None
        evidence = site_signin_receipt(response, requested_url) if response is not None else _no_receipt()
        if evidence["outcome"] != "unconfirmed":
            if self.receipt["outcome"] != "signed_in" or evidence["outcome"] == "failed":
                self.receipt = evidence
        if assertions.get("failed"):
            message = "命中失败条件。"
        elif assertions.get("status") is False:
            message = f"HTTP {status} 未通过状态判定。" if status is not None else "响应未通过配置的判定。"
        elif assertions.get("content") is False:
            message = "响应未通过配置的判定。"
        elif not success:
            err = assertions.get("error")
            if isinstance(err, str) and err:
                message = f"请求执行异常：{err}"
            elif status is not None and status >= 400:
                message = f"站点返回 HTTP {status}，未通过 QD 判定。"
            else:
                message = "请求未完成或没有通过 QD 判定。"
        elif assertions.get("content") is True:
            message = "命中模板设置的响应判定。"
        else:
            message = "QD 已继续执行，本步没有匹配到响应判定。"
        if evidence["outcome"] != "unconfirmed":
            message += evidence["message"]

        self.count += 1
        item = {
            "step": entry["idx"], "ordinal": self.count, "status": status, "internal": internal,
            "outcome": "passed" if success else "failed",
            "evidence": (
                "confirmed" if evidence["outcome"] in ("signed_in", "already_signed")
                else "rule" if assertions.get("content") is True else "none"
            ),
            "message": message, "details": evidence["details"],
        }
        (self.head if self.count <= _HEAD_STEPS else self.tail).append(item)

    def payload(self, success, failed_step, message, *, template_log=None):
        log_details = {}
        if isinstance(template_log, str) and len(template_log) <= 4096:
            for line in template_log.replace("\\r\\n", "\n").splitlines():
                value = line.strip()
                match = _LOG_ENTRY.fullmatch(value)
                if match:
                    label, recorded = match.groups()
                    log_details.setdefault(label, recorded)
                elif _PLAIN_REPLY.fullmatch(value):
                    log_details.setdefault("模板消息", value)
        return {
            "success": success, "failed_step": failed_step, "message": message,
            "steps": self.head + list(self.tail), "receipt": self.receipt,
            "omitted_steps": max(0, self.count - len(self.head) - len(self.tail)),
            "duration_ms": round((time.perf_counter() - self.start) * 1000),
            "template_log": [{"label": label, "value": value} for label, value in log_details.items()],
        }

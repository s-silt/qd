"""Stateful encrypted session jar, RFC 6265 cookie merge, JWT exp inspection, singleflight auth, and recovery tokens."""

from __future__ import annotations

import asyncio
import base64
import copy
import datetime
import email.utils
import hashlib
import hmac
import inspect
import ipaddress
import json
import re
import time
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

import config


class SigninStatus:
    SUCCESS = "SUCCESS"
    ALREADY_SIGNED = "ALREADY_SIGNED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    CHALLENGE_BLOCKED = "CHALLENGE_BLOCKED"
    FAILED = "FAILED"


ROLLING_TOKEN_KEYS = frozenset({
    "access_token",
    "refresh_token",
    "id_token",
    "csrf_token",
    "xsrf_token",
})

_ALREADY_SIGNED_MARKERS = (
    "今日已签到",
    "今天已签到",
    "已经签到",
    "重复签到",
    "已签到",
    "already checked in",
    "already signed in",
)
_AUTH_EXPIRED_MARKERS = (
    "token expired",
    "jwt expired",
    "登录已过期",
    "请先登录",
    "未登录",
    "invalid_grant",
    "unauthorized",
    "auth_expired", "session revoked", "session has been revoked", "session expired",
    "logged in on another device", "signed in on another device", "会话已撤销", "会话已失效",
    "登录状态已失效", "登录状态已过期", "异地顶号", "请重新登录", "api key 无效", "invalid api key",
    "密钥无效", "api key is invalid", "登录态已失效", "会话被撤销", "session_revoked",
    "session was revoked", "logged in elsewhere", "会话已被撤销", "登录凭证已失效",
)
_CHALLENGE_MARKERS = (
    "captcha",
    "cloudflare",
    "turnstile",
    "verify you are human",
    "人机验证",
    "安全验证",
    "访问受限",
)


def extract_jwt_exp(token: Any) -> Optional[float]:
    """Decode an unverified JWT payload's numeric `exp` claim if present."""
    if not isinstance(token, str):
        return None
    raw = token.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    parts = raw.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg.encode("ascii")).decode("utf-8"))
        if isinstance(payload, dict):
            exp = payload.get("exp")
            if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
                return float(exp)
    except Exception:
        return None
    return None


def compute_session_expires_at(variables: Mapping[str, Any], cookies: Sequence[Mapping[str, Any]]) -> Optional[float]:
    """Return earliest known positive expiration timestamp across tokens, cookies, or `_expires_at`."""
    candidates: List[float] = []
    if isinstance(variables, Mapping):
        for key in ("access_token", "id_token", "authorization", "Authorization"):
            exp = extract_jwt_exp(variables.get(key))
            if exp is not None:
                candidates.append(exp)
        explicit = variables.get("_expires_at")
        if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and explicit > 0:
            candidates.append(float(explicit))
    if isinstance(cookies, Sequence):
        for c in cookies:
            if not isinstance(c, Mapping):
                continue
            cexp = c.get("expires")
            if isinstance(cexp, (int, float)) and not isinstance(cexp, bool) and cexp > 0:
                candidates.append(float(cexp))
    return min(candidates) if candidates else None


def _is_ip_host(host: str) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _default_cookie_path(raw_path: str) -> str:
    if not raw_path or not raw_path.startswith("/") or raw_path == "/":
        return "/"
    if raw_path.count("/") <= 1:
        return "/"
    return raw_path.rsplit("/", 1)[0] or "/"


def parse_set_cookie_header(
    header_val: str,
    request_url: str = "",
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Parse one HTTP `Set-Cookie` header adhering to RFC 6265 domain/path/Max-Age/Expires rules."""
    if not isinstance(header_val, str) or "=" not in header_val:
        return None
    now_ts = time.time() if now is None else float(now)
    parts = [p.strip() for p in header_val.split(";")]
    nv = parts[0]
    if "=" not in nv:
        return None
    name, _, value = nv.partition("=")
    name = name.strip()
    if not name:
        return None
    value = value.strip()

    parsed_url = urlsplit(request_url or "")
    req_host = (parsed_url.hostname or "").lower()
    domain = req_host
    explicit_domain: Optional[str] = None
    path = _default_cookie_path(parsed_url.path or "/")
    expires: Optional[float] = None
    max_age = None
    http_only = False
    secure = False

    for attr in parts[1:]:
        if not attr:
            continue
        if "=" in attr:
            ak, _, av = attr.partition("=")
            akl = ak.strip().lower()
            avs = av.strip()
            if akl == "domain" and avs:
                explicit_domain = avs.lower().lstrip(".")
            elif akl == "path" and avs.startswith("/"):
                path = avs
            elif akl == "max-age":
                try:
                    max_age = int(avs)
                except ValueError:
                    pass
            elif akl == "expires":
                try:
                    dt = email.utils.parsedate_to_datetime(avs)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.timezone.utc)
                    expires = dt.timestamp()
                except Exception:
                    pass
        else:
            akl = attr.lower()
            if akl == "httponly":
                http_only = True
            elif akl == "secure":
                secure = True

    if explicit_domain is not None:
        if not explicit_domain:
            explicit_domain = None
        else:
            is_ip = _is_ip_host(explicit_domain)
            if req_host:
                if not (req_host == explicit_domain or req_host.endswith("." + explicit_domain)):
                    return None
                if ("." not in explicit_domain or is_ip) and req_host != explicit_domain:
                    return None
            elif "." not in explicit_domain and not is_ip:
                return None
            domain = ("." + explicit_domain) if ("." in explicit_domain and not is_ip) else explicit_domain

    if max_age is not None:
        # Max-Age wins, independent of its order relative to Expires.
        expires = now_ts + min(max_age, 253402300799) if max_age > 0 else 0.0
    if not value or (expires is not None and expires <= now_ts):
        return {"name": name, "value": "", "domain": domain, "path": path, "expires": 0.0, "delete": True}

    out: Dict[str, Any] = {"name": name, "value": value, "domain": domain, "path": path}
    if expires is not None:
        out["expires"] = expires
    if http_only:
        out["httpOnly"] = True
    if secure:
        out["secure"] = True
    return out


def _normalize_cookies(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, dict) and item.get("name")]
    if isinstance(raw, dict):
        return [{"name": str(k), "value": str(v)} for k, v in raw.items() if k]
    return []


def merge_rfc6265_cookies(
    prior_cookies: Any,
    set_cookie_headers: Sequence[str] = (),
    new_cookies: Any = None,
    *,
    request_url: str = "",
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Idempotently merge cookies while evicting expired or explicitly cleared entries."""
    now_ts = time.time() if now is None else float(now)
    jar: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    def _apply(item: Mapping[str, Any], *, from_prior: bool = False) -> None:
        name = str(item.get("name") or "").strip()
        if not name:
            return
        domain = str(item.get("domain") or "").lower()
        path = str(item.get("path") or "/") or "/"
        key = (domain, path, name)
        is_session = item.get("session") is True
        exp = None if is_session else item.get("expires", item.get("expirationDate"))
        val = item.get("value")
        is_exp_num = isinstance(exp, (int, float)) and not isinstance(exp, bool)
        is_expired = is_exp_num and 0 <= float(exp) <= now_ts
        if item.get("delete") or is_expired:
            jar.pop(key, None)
            bare_dom = domain.lstrip(".")
            if bare_dom:
                jar.pop((bare_dom, path, name), None)
                jar.pop(("." + bare_dom, path, name), None)
            return
        if val is None or (isinstance(val, str) and val == ""):
            if from_prior:
                jar.pop(key, None)
            return
        clean = dict(item)
        if is_session or (is_exp_num and float(exp) < 0):
            clean.pop("expires", None)
            clean.pop("expirationDate", None)
        clean["name"] = name
        if "domain" in clean:
            clean["domain"] = domain
        if "path" in clean:
            clean["path"] = path
        if domain.startswith("."):
            bare_dom = domain.lstrip(".")
            if bare_dom:
                jar.pop((bare_dom, path, name), None)
        elif from_prior and domain and ("." + domain, path, name) in jar:
            return
        jar[key] = clean

    for c in _normalize_cookies(prior_cookies):
        _apply(c, from_prior=True)
    for hdr in set_cookie_headers or ():
        if isinstance(hdr, (tuple, list)) and len(hdr) == 2:
            raw_hdr, hdr_url = hdr
            parsed = parse_set_cookie_header(raw_hdr, request_url=str(hdr_url or request_url), now=now_ts)
        else:
            parsed = parse_set_cookie_header(hdr, request_url=request_url, now=now_ts)
        if parsed is not None:
            _apply(parsed)
    for c in _normalize_cookies(new_cookies):
        _apply(c)
    return list(jar.values())


class RollingSessionJar:
    """Atomic merge policy for persisted task variables and RFC 6265 cookies."""

    ROLLING_KEYS = ROLLING_TOKEN_KEYS

    @classmethod
    def merge_atomic(
        cls,
        prior_vars: Any,
        prior_cookies: Any,
        new_vars: Any,
        new_cookies: Any,
        *,
        succeeded: bool,
        extra_keys: Iterable[str] = (),
        set_cookie_headers: Sequence[str] = (),
        request_url: str = "",
        now: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Atomically advance credentials only on clean execution; never clobber valid priors."""
        now_ts = time.time() if now is None else float(now)
        base_vars = copy.deepcopy(prior_vars) if isinstance(prior_vars, dict) else {}
        base_cookies = merge_rfc6265_cookies(prior_cookies, now=now_ts)
        if not succeeded:
            return base_vars, base_cookies

        old_rt = base_vars.get("refresh_token") if isinstance(base_vars.get("refresh_token"), str) else ""
        explicit_new_exp = isinstance(new_vars, dict) and "_expires_at" in new_vars
        tracked = cls.ROLLING_KEYS | frozenset(k for k in extra_keys if isinstance(k, str) and k)

        token_rotated = False
        if isinstance(new_vars, dict):
            for k, v in new_vars.items():
                if not isinstance(k, str):
                    continue
                if k in tracked:
                    if isinstance(v, str) and v.strip():
                        if k == "refresh_token" and old_rt and v != old_rt:
                            retired = list(base_vars.get("_retired_refresh_tokens") or [])
                            if old_rt not in retired:
                                retired.append(old_rt)
                            base_vars["_retired_refresh_tokens"] = retired[-16:]
                        if k in ("access_token", "id_token"):
                            token_rotated = True
                        base_vars[k] = v
                elif k not in base_vars or (v is not None and v != ""):
                    base_vars[k] = copy.deepcopy(v)

        merged_cookies = merge_rfc6265_cookies(
            base_cookies,
            set_cookie_headers=set_cookie_headers,
            new_cookies=new_cookies,
            request_url=request_url,
            now=now_ts,
        )
        if token_rotated and not explicit_new_exp:
            base_vars.pop("_expires_at", None)
        computed_exp = compute_session_expires_at(base_vars, merged_cookies)
        if computed_exp is not None:
            base_vars["_expires_at"] = computed_exp
        return base_vars, merged_cookies


def reconcile_cookie_variable(variables, jar, changes):
    """Apply trusted root-cookie rotations only to names already in the task's raw header."""
    header = variables.get('cookie')
    if not isinstance(header, str) or not header or not changes:
        return jar
    fields = dict(part.strip().split('=', 1) for part in header.split(';') if '=' in part)
    changed = set()
    for cookie in changes:
        name = cookie['name']
        if cookie.get('path') == '/' and name in fields:
            fields[name] = None if cookie.get('delete') else cookie['value']
            changed.add(name)
    if not changed:
        return jar
    variables['cookie'] = '; '.join(f'{k}={v}' for k, v in fields.items() if v is not None)
    return [c for c in jar if c.get('domain') or c['name'] not in changed]


class SingleflightAuthCoordinator:
    """Per-task / account_group singleflight lock preventing single-use refresh_token replay."""

    MAX_SCOPES = 512

    def __init__(self, max_scopes: int = MAX_SCOPES) -> None:
        self._max_scopes = max(16, int(max_scopes))
        self._locks: Dict[str, asyncio.Lock] = {}
        self._retired: Dict[str, Set[str]] = {}
        self._snapshots: Dict[str, Dict[str, Any]] = {}

    def _evict_if_full(self) -> None:
        if len(self._snapshots) >= self._max_scopes:
            for k in list(self._snapshots.keys()):
                if len(self._snapshots) < self._max_scopes:
                    break
                lk = self._locks.get(k)
                if lk is None or not lk.locked():
                    self._snapshots.pop(k, None)
                    self._retired.pop(k, None)
                    self._locks.pop(k, None)
        if len(self._locks) >= self._max_scopes:
            for k, lk in list(self._locks.items()):
                if len(self._locks) < self._max_scopes:
                    break
                if not lk.locked():
                    self._locks.pop(k, None)
                    self._retired.pop(k, None)

    def _lock_for(self, scope_key: str) -> asyncio.Lock:
        lock = self._locks.get(scope_key)
        if lock is None:
            self._evict_if_full()
            lock = asyncio.Lock()
            self._locks[scope_key] = lock
        return lock

    def is_retired(self, scope_key: str, token: str) -> bool:
        return bool(token and token in self._retired.get(scope_key, ()))

    def snapshot_for(self, scope_key: str) -> Optional[Dict[str, Any]]:
        snap = self._snapshots.get(scope_key)
        return copy.deepcopy(snap) if snap else None

    async def refresh_or_relogin(
        self,
        scope_key: str,
        current_env: Dict[str, Any],
        *,
        run_refresh: Any = None,
        run_relogin: Any = None,
        now: Optional[float] = None,
        skew_window: float = 300.0,
        force: bool = False,
    ) -> Tuple[Dict[str, Any], str]:
        lock = self._lock_for(scope_key)
        async with lock:
            now_ts = time.time() if now is None else float(now)
            vars_in = dict(current_env.get("variables") or {})
            caller_gen = int(vars_in.get("_auth_gen") or 0)
            caller_rt = vars_in.get("refresh_token") if isinstance(vars_in.get("refresh_token"), str) else ""

            snap = self._snapshots.get(scope_key)
            shared_origin = current_env.get('auth_share_origin')
            cookie_origin = current_env.get('auth_cookie_origin') or shared_origin
            if shared_origin and snap and hashlib.sha256(caller_rt.encode()).digest() not in snap['lineage']:
                snap = None
            if snap and int(snap.get("gen") or 0) > caller_gen:
                snap_vars = snap["vars"]
                snap_cookies = snap["cookies"]
                snap_exp = compute_session_expires_at(snap_vars, snap_cookies)
                if snap_exp is None or snap_exp > now_ts:
                    merged_vars, merged_cookies = RollingSessionJar.merge_atomic(
                        vars_in,
                        current_env.get("session"),
                        snap_vars,
                        snap_cookies,
                        succeeded=True,
                        now=now_ts,
                    )
                    merged_vars["_auth_gen"] = int(snap["gen"])
                    if cookie_origin:
                        merged_cookies = reconcile_cookie_variable(merged_vars, merged_cookies, snap_cookies)
                    out = dict(current_env)
                    out["variables"] = merged_vars
                    out["session"] = merged_cookies
                    return out, "reused_inflight"

            retired_set = self._retired.setdefault(scope_key, set())
            for rtok in vars_in.get("_retired_refresh_tokens") or ():
                if isinstance(rtok, str) and rtok:
                    retired_set.add(rtok)

            def _commit_snapshot(next_vars, next_cookies, consumed_rt, response_headers=()):
                new_rt = next_vars.get("refresh_token") if isinstance(next_vars.get("refresh_token"), str) else ""
                if consumed_rt and new_rt != consumed_rt:
                    retired_set.add(consumed_rt)
                next_gen = max(caller_gen, int((self._snapshots.get(scope_key) or {}).get("gen") or 0)) + 1
                next_vars["_auth_gen"] = next_gen
                cookies = []
                if cookie_origin:
                    for item in response_headers:
                        if not isinstance(item, (tuple, list)) or len(item) != 2:
                            continue
                        header, source = item
                        url = urlsplit(source)
                        if (url.scheme, url.hostname, url.port) != cookie_origin:
                            continue
                        cookie = parse_set_cookie_header(header, source, now_ts)
                        if cookie and cookie['domain'].lstrip('.') == url.hostname:
                            cookies.append(cookie)
                    next_cookies = reconcile_cookie_variable(next_vars, next_cookies, cookies)
                else:
                    cookies = copy.deepcopy(next_cookies)
                if shared_origin and not consumed_rt:
                    # A relogin used this task's login inputs, not the shared refresh token.
                    next_vars['_credential_epoch'] = str(time.time_ns())
                else:
                    lineage = ()
                    if shared_origin:
                        digests = (hashlib.sha256(token.encode()).digest() for token in (consumed_rt, new_rt) if token)
                        lineage = (snap or {}).get('lineage', ())[-14:] + tuple(digests)
                    self._snapshots[scope_key] = {
                        'gen': next_gen, 'lineage': lineage, 'cookies': cookies,
                        'vars': {key: copy.deepcopy(next_vars[key]) for key in RollingSessionJar.ROLLING_KEYS | {'_expires_at'} if key in next_vars},
                    }
                merged = dict(current_env)
                merged["variables"] = next_vars
                merged["session"] = next_cookies
                return merged

            last_exc: Optional[Exception] = None
            if run_refresh is not None and not (caller_rt and caller_rt in retired_set):
                candidate = copy.deepcopy(current_env)
                candidate.pop('_last_set_cookies', None)
                try:
                    res = run_refresh(candidate)
                    res_env = await res if inspect.isawaitable(res) else res
                    raw_sess = (
                        res_env["session"].to_json()
                        if hasattr(res_env.get("session"), "to_json")
                        else res_env.get("session")
                    )
                    m_vars, m_cookies = RollingSessionJar.merge_atomic(
                        vars_in,
                        current_env.get("session"),
                        res_env.get("variables"),
                        raw_sess,
                        succeeded=True,
                        set_cookie_headers=res_env.get("_last_set_cookies") or (),
                        now=now_ts,
                    )
                    if caller_rt and not m_vars.get("refresh_token"):
                        retired_set.add(caller_rt)
                    return _commit_snapshot(m_vars, m_cookies, caller_rt, res_env.get('_last_set_cookies') or ()), 'refreshed'
                except Exception as exc:
                    if caller_rt:
                        retired_set.add(caller_rt)
                    if classify_signin_outcome(False, None, str(exc)) == SigninStatus.CHALLENGE_BLOCKED:
                        raise
                    last_exc = exc
            elif caller_rt and caller_rt in retired_set:
                last_exc = RuntimeError("AUTH_EXPIRED: refresh_token already consumed")

            if run_relogin is not None:
                candidate = copy.deepcopy(current_env)
                candidate.pop('_last_set_cookies', None)
                res = run_relogin(candidate)
                res_env = await res if inspect.isawaitable(res) else res
                raw_sess = (
                    res_env["session"].to_json()
                    if hasattr(res_env.get("session"), "to_json")
                    else res_env.get("session")
                )
                m_vars, m_cookies = RollingSessionJar.merge_atomic(
                    vars_in,
                    current_env.get("session"),
                    res_env.get("variables"),
                    raw_sess,
                    succeeded=True,
                    set_cookie_headers=res_env.get("_last_set_cookies") or (),
                    now=now_ts,
                )
                return _commit_snapshot(m_vars, m_cookies, '', res_env.get('_last_set_cookies') or ()), 'relogged_in'

            if last_exc is not None:
                raise last_exc
            raise RuntimeError("AUTH_EXPIRED: no refresh_flow or relogin_flow available")


_GLOBAL_AUTH_COORDINATOR = SingleflightAuthCoordinator()


def _signing_key(secret: Optional[str] = None) -> bytes:
    raw = secret if secret is not None else (getattr(config, "cookie_secret", "") or getattr(config, "aes_key", "") or "qd")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return str(raw).encode("utf-8")


def create_signed_session_token(
    userid: int,
    task_id: Optional[int] = None,
    *,
    purpose: str = "recover",
    ttl: int = 3600,
    now: Optional[float] = None,
    secret: Optional[str] = None,
) -> str:
    now_ts = int(time.time() if now is None else now)
    payload = {"uid": int(userid), "tid": int(task_id) if task_id is not None else None, "purpose": str(purpose), "exp": now_ts + max(60, int(ttl))}
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_signing_key(secret), body.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{body}.{sig_b64}"


def verify_signed_session_token(
    token: str,
    *,
    expected_purpose: str,
    now: Optional[float] = None,
    secret: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(token, str) or "." not in token:
        return None
    body, _, sig_b64 = token.partition(".")
    if not body or not sig_b64:
        return None
    expected_sig = hmac.new(_signing_key(secret), body.encode("ascii"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig_b64, expected_b64):
        return None
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("purpose") != expected_purpose:
            return None
        now_ts = time.time() if now is None else float(now)
        if float(payload.get("exp") or 0) <= now_ts:
            return None
        return payload
    except Exception:
        return None


_LOGIN_PATH = re.compile(r"(?:^|/)(?:log[-_]?in|sign[-_]?in)(?:\.(?:php|html?|aspx?))?/?$", re.I)
_LOGIN_TITLE = re.compile(r"(?:^|\s[-|–—]\s)(?:用户登录|账号登录|帐号登录|登录|log\s?in|sign\s?in)(?:$|\s[-|–—]\s)", re.I)
_DEVICE_REPLACED = re.compile(r"(?:账号|帐号|账户|当前用户|您|你)(?:已经|已|正|正在)?(?:被|于|在)?(?:异地|别处|其他|其它|另一).{0,7}(?:登[录陆]|上线)|"
                              r"^(?:已在|已被|在)?(?:异地|其他设备|其它设备|另一台设备)(?:上|已)?登[录陆](?:$|[，,。！!])")


def _login_route(url):
    try:
        parts = urlsplit(url)
        return bool(_LOGIN_PATH.search(parts.path) or _LOGIN_PATH.search(parts.fragment.split('?', 1)[0]))
    except ValueError:
        return False


class _LoginPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ''
        self.in_title = self.login_form = self.password = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'title':
            self.in_title = True
        elif tag == 'form':
            self.login_form = (_login_route(attrs.get('action') or '') or
                               'login' in (attrs.get('id') or attrs.get('name') or '').lower())
        elif tag == 'input' and self.login_form and (attrs.get('type') or '').lower() == 'password':
            self.password = True

    def handle_endtag(self, tag):
        if tag == 'title':
            self.in_title = False
        elif tag == 'form':
            self.login_form = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data


_CHALLENGE_REPLY = re.compile(r'challenge_blocked|verify (?:that )?you are (?:a )?human|cloudflare (?:turnstile|verification failed)|'
                              r'captcha (?:required|failed)|^(?:turnstile|人机验证|安全验证)$|'
                              r'(?:需要|请完成).{0,4}人机验证|人机验证(?:未通过|失败)', re.I)


def _response_notices(text, graphql):
    if text.startswith('{'):
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return {}, ()
        data = obj.get('data')
        parts = [obj, data, obj.get('error')]
        if graphql:
            # Only mutation outcome fields, never profile, article, history, or arbitrary nested strings.
            if isinstance(data, dict):
                parts.extend(data.get(k) for k in ('claim', 'dailyClaim', 'checkin', 'checkIn', 'dailyCheckin'))
            errors = obj.get('errors')
            if isinstance(errors, list):
                for error in errors:
                    if isinstance(error, dict):
                        parts.append(error)
                        ext = error.get('extensions')
                        if isinstance(ext, dict):
                            parts.append({'code': ext.get('code')})
        notices = tuple(value for part in parts if isinstance(part, dict)
                        for key in ('message', 'msg', 'error', 'detail', 'reason', 'status_text', 'error_description', 'errorMessage', 'code')
                        if isinstance(value := part.get(key), str) and len(value) <= 512)
        return obj, notices
    return {}, (text,) if len(text) <= 512 and not text.startswith('<') else ()


def _auth_response(status, text, notices, obj, location, request_url, effective_url):
    if status == 401:
        return True
    login_step = _login_route(request_url)
    if not login_step and ((status is not None and 300 <= status < 400 and _login_route(location))
                           or (effective_url != request_url and _login_route(effective_url))):
        return True
    if request_url == 'https://glados.rocks/api/user/checkin' and obj.get('code') == -2:
        return True
    if text.startswith('<'):
        if login_step:
            return False
        page = _LoginPage()
        try:
            page.feed(text[:65536])
        except (ValueError, AssertionError):
            return False
        return bool(_LOGIN_TITLE.search(page.title.strip()) or (not page.title.strip() and page.password))
    return any(len(v) <= 256 and (_DEVICE_REPLACED.search(v) or any(m in v.lower() for m in _AUTH_EXPIRED_MARKERS))
               for v in notices)


def classify_signin_outcome(
    success: bool,
    status_code: Optional[int],
    message: str = "",
    body_text: str = "",
    receipt: Optional[Dict[str, Any]] = None,
    *, location: str = '', request_url: str = '', effective_url: str = '',
) -> str:
    """Normalize signin execution into SUCCESS / ALREADY_SIGNED / AUTH_EXPIRED / CHALLENGE_BLOCKED / FAILED."""
    text = (body_text or '').lstrip('\ufeff \t\r\n')
    diagnostic = '' if (message or '').startswith('Fail assert:') else message or ''
    graphql = request_url.partition('?')[0].rstrip('/').lower().endswith('/graphql')
    obj, notices = _response_notices(text or diagnostic, graphql)
    challenge_html = text.startswith('<') and re.search(
        r'<(?:title|body|html|h[12]|p)[^>]*>\s*(?:verify (?:that )?you are (?:a )?human|cloudflare turnstile|just a moment\.{0,3})\s*[.!]?\s*<|'
        r'/cdn-cgi/challenge-platform/[^\s\"\']*/orchestrate/', text[:65536], re.I)
    if challenge_html or any(_CHALLENGE_REPLY.search(v) for v in notices):
        return SigninStatus.CHALLENGE_BLOCKED
    if graphql and any(v.upper() == 'UNAUTHENTICATED' for v in notices):
        return SigninStatus.AUTH_EXPIRED
    if _auth_response(status_code, text, notices, obj, location, request_url, effective_url):
        return SigninStatus.AUTH_EXPIRED
    if graphql and obj.get('errors'):
        return SigninStatus.FAILED
    if receipt and receipt.get('outcome') == 'failed':
        return SigninStatus.FAILED
    if receipt and receipt.get("outcome") == "already_signed":
        return SigninStatus.ALREADY_SIGNED
    if receipt and receipt.get('outcome') == 'signed_in' and success:
        return SigninStatus.SUCCESS
    if not success and request_url in ('https://glados.rocks/api/user/checkin', 'https://api.v2.rainyun.com/user/reward/tasks'):
        return SigninStatus.FAILED
    combined = (text or diagnostic).lower()
    if any(m in v.lower() for v in notices for m in _ALREADY_SIGNED_MARKERS) and (success or (status_code is not None and 200 <= status_code < 300)):
        return SigninStatus.ALREADY_SIGNED
    if success:
        return SigninStatus.SUCCESS
    if any(m in combined for m in _CHALLENGE_MARKERS):
        return SigninStatus.CHALLENGE_BLOCKED
    return SigninStatus.FAILED

"""Formal Hypothesis RuleBasedStateMachine verification of RollingSessionJar & SigninStatus."""

from __future__ import annotations

import asyncio
import copy

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from libs.rolling_session import (
    ROLLING_TOKEN_KEYS,
    RollingSessionJar,
    SigninStatus,
    classify_signin_outcome,
    create_signed_session_token,
    verify_signed_session_token,
    SingleflightAuthCoordinator,
    merge_rfc6265_cookies,
)

_TOKEN_KEY_ST = st.sampled_from(sorted(ROLLING_TOKEN_KEYS))
_NONEMPTY_VAL_ST = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=24,
)
_EMPTY_VAL_ST = st.sampled_from(["", "   ", "\t\n", None])
_COOKIE_NAME_ST = st.sampled_from(["sid", "csrf", "refresh_ck", "uid"])


class RollingSessionMachine(RuleBasedStateMachine):
    """Stateful model proving failed/empty updates never lose or corrupt prior credentials."""

    def __init__(self) -> None:
        super().__init__()
        self.vars = {"access_token": "init_at", "refresh_token": "init_rt"}
        self.cookies = [{"name": "sid", "value": "init_sid", "domain": "", "path": "/"}]
        self.oracle_vars = copy.deepcopy(self.vars)
        self.oracle_cookies = {("", "/", "sid"): "init_sid"}

    @rule(key=_TOKEN_KEY_ST, val=_NONEMPTY_VAL_ST)
    def advance_token_on_success(self, key: str, val: str) -> None:
        new_vars, new_cookies = RollingSessionJar.merge_atomic(
            self.vars,
            self.cookies,
            {key: val},
            [],
            succeeded=True,
        )
        self.vars = new_vars
        self.cookies = new_cookies
        self.oracle_vars[key] = val

    @rule(key=_TOKEN_KEY_ST, empty=_EMPTY_VAL_ST)
    def ignore_blank_token_on_success(self, key: str, empty) -> None:
        prior = copy.deepcopy(self.vars)
        new_vars, new_cookies = RollingSessionJar.merge_atomic(
            self.vars,
            self.cookies,
            {key: empty},
            [{"name": "sid", "value": ""}],
            succeeded=True,
        )
        self.vars = new_vars
        self.cookies = new_cookies
        assert self.vars == prior

    @rule(name=_COOKIE_NAME_ST, val=_NONEMPTY_VAL_ST)
    def rotate_cookie_on_success(self, name: str, val: str) -> None:
        new_vars, new_cookies = RollingSessionJar.merge_atomic(
            self.vars,
            self.cookies,
            {},
            [{"name": name, "value": val, "domain": ".example.com", "path": "/"}],
            succeeded=True,
        )
        self.vars = new_vars
        self.cookies = new_cookies
        self.oracle_cookies[(".example.com", "/", name)] = val

    @rule(
        key=_TOKEN_KEY_ST,
        garbage=st.one_of(st.none(), _NONEMPTY_VAL_ST, st.just("")),
        cname=_COOKIE_NAME_ST,
        cval=_NONEMPTY_VAL_ST,
    )
    def reject_updates_on_failure(self, key: str, garbage, cname: str, cval: str) -> None:
        snap_vars = copy.deepcopy(self.vars)
        snap_cookies = copy.deepcopy(self.cookies)
        new_vars, new_cookies = RollingSessionJar.merge_atomic(
            self.vars,
            self.cookies,
            {key: garbage, "access_token": "corrupted"},
            [{"name": cname, "value": cval}],
            succeeded=False,
        )
        assert new_vars == snap_vars
        assert new_cookies == snap_cookies
        self.vars = new_vars
        self.cookies = new_cookies

    @invariant()
    def credentials_match_oracle(self) -> None:
        for k, v in self.oracle_vars.items():
            assert self.vars.get(k) == v
        cookie_map = {(c.get("domain", ""), c.get("path", "/"), c["name"]): c["value"] for c in self.cookies}
        assert cookie_map == self.oracle_cookies


RollingSessionMachine.TestCase.settings = settings(
    max_examples=150,
    stateful_step_count=35,
    deadline=None,
)
TestRollingSessionStateMachine = RollingSessionMachine.TestCase


@given(
    status_code=st.sampled_from([403, 429, 503]),
    marker=st.sampled_from(["Cloudflare", "Turnstile", "Verify you are human", "人机验证"]),
)
@settings(max_examples=40, deadline=None)
def test_prop_challenge_markers_never_classify_as_success(status_code: int, marker: str) -> None:
    st_val = classify_signin_outcome(False, status_code, "", f"<html>{marker}</html>")
    assert st_val == SigninStatus.CHALLENGE_BLOCKED


def test_malformed_merge_inputs_fail_safe() -> None:
    out_vars, out_cookies = RollingSessionJar.merge_atomic(
        None,
        {"sid": "legacy"},
        None,
        None,
        succeeded=True,
    )
    assert out_vars == {}
    assert out_cookies == [{"name": "sid", "value": "legacy"}]

    out_vars2, out_cookies2 = RollingSessionJar.merge_atomic(
        {"access_token": "keep_me"},
        [{"name": "sid", "value": "keep_sid"}],
        {"access_token": "wiped"},
        [],
        succeeded=False,
    )
    assert out_vars2 == {"access_token": "keep_me"}
    assert out_cookies2 == [{"name": "sid", "value": "keep_sid"}]


def test_signed_session_token_roundtrip_and_boundaries() -> None:
    tok = create_signed_session_token(42, 7, purpose="recover", ttl=60, now=1000.0)
    claims = verify_signed_session_token(tok, expected_purpose="recover", now=1059.0)
    assert claims is not None
    assert claims["uid"] == 42 and claims["tid"] == 7

    assert verify_signed_session_token(tok, expected_purpose="recover", now=1061.0) is None
    assert verify_signed_session_token(tok, expected_purpose="ext_sync", now=1010.0) is None
    assert verify_signed_session_token(tok + "tamper", expected_purpose="recover", now=1010.0) is None
    assert verify_signed_session_token("malformed", expected_purpose="recover", now=1010.0) is None
    assert verify_signed_session_token("", expected_purpose="recover", now=1010.0) is None


def test_singleflight_coordinator_and_rfc6265_edge_cases() -> None:
    import asyncio

    # RFC 6265 Set-Cookie expiration, Max-Age=0 deletion, and domain matching
    merged = merge_rfc6265_cookies(
        [{"name": "sid", "value": "old", "domain": ".example.com", "path": "/"}],
        set_cookie_headers=[
            "sid=; Max-Age=0; Path=/; Domain=.example.com",
            "tok=fresh_1; Path=/; Domain=.example.com; Max-Age=3600",
        ],
        request_url="https://api.example.com/checkin",
        now=1000.0,
    )
    by_name = {c["name"]: c for c in merged}
    assert "sid" not in by_name
    assert by_name["tok"]["value"] == "fresh_1"
    assert by_name["tok"]["expires"] == 4600

    # SingleflightAuthCoordinator: first refresh rotates rt1 -> rt2, concurrent gen=0 reuses snapshot cleanly
    coord = SingleflightAuthCoordinator(max_scopes=16)

    async def _run():
        env0 = {"variables": {"refresh_token": "rt1", "_auth_gen": 0}, "session": []}
        calls = {"refresh": 0, "relogin": 0}

        async def _refresh(cur):
            calls["refresh"] += 1
            return {"variables": {"access_token": "at2", "refresh_token": "rt2", "expires_in": 1800}, "session": []}

        out1, mode1 = await coord.refresh_or_relogin("t:1", env0, run_refresh=_refresh, now=2000.0)
        assert mode1 == "refreshed" and out1["variables"]["access_token"] == "at2"
        out2, mode2 = await coord.refresh_or_relogin("t:1", env0, run_refresh=_refresh, now=2005.0)
        assert mode2 == "reused_inflight" and out2["variables"]["access_token"] == "at2"
        assert calls["refresh"] == 1 and coord.is_retired("t:1", "rt1")

        # Retired token forces fallback to relogin_flow
        env_stale = {"variables": {"refresh_token": "rt1", "_auth_gen": 99}, "session": []}

        async def _relogin(cur):
            calls["relogin"] += 1
            return {"variables": {"access_token": "at3", "refresh_token": "rt3"}, "session": []}

        out3, mode3 = await coord.refresh_or_relogin("t:1", env_stale, run_refresh=_refresh, run_relogin=_relogin, now=2010.0)
        assert mode3 == "relogged_in" and out3["variables"]["access_token"] == "at3" and calls["relogin"] == 1

    asyncio.run(_run())


def test_formal_rolling_session_merge_boundaries_and_signed_tokens() -> None:
    """Close mutation blind-spots on merge_atomic, snapshot expiry, challenge abort, tokens, and classifier."""
    import asyncio
    import pytest

    # 1. merge_atomic: extra_keys, retired refresh tokens, blank non-tracked preservation, stale _expires_at cleanup
    merged_vars, merged_cookies = RollingSessionJar.merge_atomic(
        {"access_token": "at_old", "refresh_token": "rt_old", "csrf_token": "csrf_old", "note": "keep", "_expires_at": 9999.0},
        [{"name": "sid", "value": "v0", "domain": "", "path": "/"}],
        {"access_token": "at_new", "refresh_token": "rt_new", "csrf_token": "csrf_new", "note": "", "empty_extra": "  "},
        [],
        succeeded=True,
        extra_keys=("csrf_token", "empty_extra"),
        set_cookie_headers=["sid=v1; Path=/"],
        request_url="https://example.com/",
        now=1000.0,
    )
    assert merged_vars["csrf_token"] == "csrf_new"
    assert "empty_extra" not in merged_vars
    assert merged_vars["note"] == "keep"
    assert "rt_old" in merged_vars.get("_retired_refresh_tokens", [])
    assert "_expires_at" not in merged_vars
    assert any(c["name"] == "sid" and c["value"] == "v1" for c in merged_cookies)

    # Blank extra_key value must preserve prior value instead of erasing it
    merged_vars2, _ = RollingSessionJar.merge_atomic(
        {"csrf_token": "csrf_old", "refresh_token": "rt_same"},
        [],
        {"csrf_token": "   ", "refresh_token": "rt_same"},
        [],
        succeeded=True,
        extra_keys=("csrf_token",),
    )
    assert merged_vars2["csrf_token"] == "csrf_old"
    assert not merged_vars2.get("_retired_refresh_tokens")

    # Empty string extra_keys are ignored from tracked keys (not treated as tracked rolling tokens)
    merged_empty_k, _ = RollingSessionJar.merge_atomic(
        {"": "old"},
        [],
        {"": "   "},
        [],
        succeeded=True,
        extra_keys=("",),
    )
    assert merged_empty_k[""] == "   "

    # Non-rotated refresh_token (omitted in new_vars) must NOT retire prior refresh_token
    merged_no_rt_rot, _ = RollingSessionJar.merge_atomic(
        {"refresh_token": "rt_keep", "access_token": "at1"},
        [],
        {"access_token": "at2"},
        [],
        succeeded=True,
    )
    assert "_retired_refresh_tokens" not in merged_no_rt_rot

    # Non-token update must preserve prior _expires_at timestamp
    merged_keep_exp, _ = RollingSessionJar.merge_atomic(
        {"_expires_at": 9999.0, "note": "a"},
        [],
        {"note": "b"},
        [],
        succeeded=True,
    )
    assert merged_keep_exp["_expires_at"] == 9999.0

    # 2. Signed token edge cases and exact exp == now expiry boundary
    tok = create_signed_session_token(7, 42, purpose="recover", ttl=60, now=1000.0, secret="s3cr3t")
    assert verify_signed_session_token(tok, expected_purpose="recover", now=1059.0, secret="s3cr3t") is not None
    assert verify_signed_session_token(tok, expected_purpose="recover", now=1060.0, secret="s3cr3t") is None
    assert verify_signed_session_token(tok, expected_purpose="other", now=1010.0, secret="s3cr3t") is None
    assert verify_signed_session_token(tok, expected_purpose="recover", now=1010.0, secret="wrong") is None
    for malformed in ("", "abc.", ".sig", "nodot", "a.b.c", "!!!.sig"):
        assert verify_signed_session_token(malformed, expected_purpose="recover", now=1010.0, secret="s3cr3t") is None

    # 3. classify_signin_outcome HTTP status & marker boundaries
    assert classify_signin_outcome(True, 200, "今日已签到") == SigninStatus.ALREADY_SIGNED
    assert classify_signin_outcome(True, 200, "", body_text="今日已签到") == SigninStatus.ALREADY_SIGNED
    assert classify_signin_outcome(True, None, "今日已签到") == SigninStatus.ALREADY_SIGNED
    assert classify_signin_outcome(False, 200, "今日已签到") == SigninStatus.ALREADY_SIGNED
    assert classify_signin_outcome(False, 500, "今日已签到") == SigninStatus.FAILED
    assert classify_signin_outcome(False, 200, "token expired") == SigninStatus.AUTH_EXPIRED
    assert classify_signin_outcome(False, 401, "Session missing") == SigninStatus.AUTH_EXPIRED
    assert classify_signin_outcome(False, 403, "Forbidden resource") == SigninStatus.FAILED
    assert classify_signin_outcome(False, 403, "Verify you are human") == SigninStatus.CHALLENGE_BLOCKED

    # 4. SingleflightAuthCoordinator exact expiry, retired token in current_env, cookies & challenge abort
    async def _run_coord() -> None:
        coord = SingleflightAuthCoordinator()
        refresh_calls = 0
        relogin_calls = 0

        async def _refresh_with_ttl(_cur):
            nonlocal refresh_calls
            refresh_calls += 1
            return {
                "variables": {"access_token": f"at_{refresh_calls}", "refresh_token": f"rt_{refresh_calls}", "_expires_at": 2060.0},
                "session": [],
                "_last_set_cookies": [f"ck=r{refresh_calls}; Path=/"],
            }

        out1, m1 = await coord.refresh_or_relogin("t:exp", {"variables": {"refresh_token": "rt_0"}, "session": []}, run_refresh=_refresh_with_ttl, now=2000.0)
        assert m1 == "refreshed" and any(c["value"] == "r1" for c in out1["session"])
        # Snapshot expires at 2060.0 -> with skew_window=0, 2059 reuses snapshot while 2060 must NOT reuse
        out_hit, m_hit = await coord.refresh_or_relogin("t:exp", {"variables": {"refresh_token": "rt_0"}, "session": []}, run_refresh=_refresh_with_ttl, now=2059.0, skew_window=0.0)
        assert m_hit == "reused_inflight" and out_hit["variables"]["access_token"] == "at_1"
        assert refresh_calls == 1

        out_miss, m_miss = await coord.refresh_or_relogin("t:exp", {"variables": {"refresh_token": "rt_1", "_auth_gen": 0}, "session": []}, run_refresh=_refresh_with_ttl, now=2060.0, skew_window=0.0)
        assert m_miss == "refreshed" and refresh_calls == 2 and out_miss["variables"]["access_token"] == "at_2"

        # _retired_refresh_tokens embedded in current_env must trigger relogin on fresh coordinator + carry cookies
        fresh_coord = SingleflightAuthCoordinator()

        async def _relogin_ok(_cur):
            nonlocal relogin_calls
            relogin_calls += 1
            return {
                "variables": {"access_token": "at_rel", "refresh_token": "rt_rel"},
                "session": [],
                "_last_set_cookies": ["ck=relog; Path=/"],
            }

        out_ret, m_ret = await fresh_coord.refresh_or_relogin(
            "t:retired",
            {"variables": {"refresh_token": "rt_bad", "_retired_refresh_tokens": ["", "rt_bad"], "_auth_gen": 999}, "session": []},
            run_refresh=_refresh_with_ttl,
            run_relogin=_relogin_ok,
            now=3000.0,
        )
        assert m_ret == "relogged_in" and relogin_calls == 1
        assert "" not in fresh_coord._retired["t:retired"]
        assert any(c["value"] == "relog" for c in out_ret["session"])

        # Challenge error inside run_refresh must abort immediately without calling run_relogin
        relogin_before = relogin_calls

        async def _refresh_challenge(_cur):
            raise RuntimeError("403 Verify you are human")

        with pytest.raises(RuntimeError, match="Verify you are human"):
            await SingleflightAuthCoordinator().refresh_or_relogin(
                "t:chal",
                {"variables": {"refresh_token": "rt_chal"}, "session": []},
                run_refresh=_refresh_challenge,
                run_relogin=_relogin_ok,
                now=4000.0,
            )
        assert relogin_calls == relogin_before

    asyncio.run(_run_coord())


async def test_contended_refresh_consumes_one_generation_once():
    coord = SingleflightAuthCoordinator()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def refresh(env):
        calls.append(env["variables"]["refresh_token"])
        entered.set()
        await release.wait()
        return {"variables": {"refresh_token": "new-generation"}, "session": []}

    async def attempt():
        return await coord.refresh_or_relogin(
            "same-account", {"variables": {"refresh_token": "old-generation"}},
            run_refresh=refresh, force=True, now=2000,
        )

    first = asyncio.create_task(attempt())
    await asyncio.wait_for(entered.wait(), timeout=3)
    followers = [asyncio.create_task(attempt()) for _ in range(4)]
    # call_soon runs after all four tasks have attempted to enter the critical section.
    asyncio.get_running_loop().call_soon(release.set)
    results = await asyncio.wait_for(asyncio.gather(first, *followers), timeout=3)
    assert len(calls) == 1, f"simultaneous refresh callbacks: {len(calls)}"
    assert [mode for _, mode in results].count("reused_inflight") == len(followers)
    assert all(item["variables"]["_auth_gen"] == 1 for item, _ in results)

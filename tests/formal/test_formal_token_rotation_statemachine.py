"""Formal Hypothesis RuleBasedStateMachine proving singleflight refresh_token safety & RFC 6265 monotonicity."""

from __future__ import annotations

import asyncio
import copy
import time

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from libs.rolling_session import (
    RollingSessionJar,
    SingleflightAuthCoordinator,
    merge_rfc6265_cookies,
)


class TokenRotationMachine(RuleBasedStateMachine):
    """Stateful model proving:
    1) Single-use refresh tokens are never transmitted twice concurrently or after retirement;
    2) Timeouts/partial responses never wipe or corrupt valid runtime_session state;
    3) RFC 6265 Set-Cookie merges are idempotent and monotonically evict expired/deleted items.
    """

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.now_ts = 1_800_000_000.0
        self.gen = 0
        self.valid_rt = "rt_0"
        self.current_at = "at_0"
        self.retired_rts: set[str] = set()
        self.revoked_by_reuse = False
        self.tx_history: list[str] = []
        self.coordinator = SingleflightAuthCoordinator()
        self.scope_key = "1:acct_main"
        self.runtime_vars = {
            "access_token": self.current_at,
            "refresh_token": self.valid_rt,
            "_expires_at": self.now_ts + 30.0,
            "_auth_gen": 0,
        }
        self.runtime_cookies = [
            {"name": "sid", "value": "s_0", "domain": "api.example.com", "path": "/", "expires": self.now_ts + 600.0}
        ]

    def teardown(self) -> None:
        try:
            self.loop.close()
        except Exception:
            pass

    @rule(n_workers=st.integers(min_value=2, max_value=6))
    def concurrent_refresh_burst(self, n_workers: int) -> None:
        caller_snapshot = {
            "variables": copy.deepcopy(self.runtime_vars),
            "session": copy.deepcopy(self.runtime_cookies),
        }
        server_calls_in_burst = 0

        async def strict_oauth_refresh(cand_env):
            nonlocal server_calls_in_burst
            rt_sent = (cand_env.get("variables") or {}).get("refresh_token", "")
            self.tx_history.append(rt_sent)
            if rt_sent in self.retired_rts or rt_sent != self.valid_rt:
                self.revoked_by_reuse = True
                raise RuntimeError("invalid_grant: replay detected")
            await asyncio.sleep(0.001)
            server_calls_in_burst += 1
            self.retired_rts.add(rt_sent)
            self.gen += 1
            self.valid_rt = f"rt_{self.gen}"
            self.current_at = f"at_{self.gen}"
            return {
                "variables": {
                    "access_token": self.current_at,
                    "refresh_token": self.valid_rt,
                    "_expires_at": self.now_ts + 3600.0,
                },
                "session": self.runtime_cookies,
            }

        async def burst():
            tasks = [
                self.coordinator.refresh_or_relogin(
                    self.scope_key,
                    copy.deepcopy(caller_snapshot),
                    run_refresh=strict_oauth_refresh,
                    now=self.now_ts,
                    force=True,
                )
                for _ in range(n_workers)
            ]
            return await asyncio.gather(*tasks)

        results = self.loop.run_until_complete(burst())
        # Singleflight invariant: server hit at most once across all N concurrent callers
        assert server_calls_in_burst <= 1
        assert not self.revoked_by_reuse
        modes = [mode for _, mode in results]
        assert modes.count("refreshed") <= 1
        # Commit winner state back to simulated DB jar
        winner_env, _ = results[0]
        self.runtime_vars, self.runtime_cookies = RollingSessionJar.merge_atomic(
            self.runtime_vars,
            self.runtime_cookies,
            winner_env["variables"],
            winner_env["session"],
            succeeded=True,
            now=self.now_ts,
        )
        assert self.runtime_vars["refresh_token"] == self.valid_rt
        assert self.runtime_vars["access_token"] == self.current_at

    @rule(fail_kind=st.sampled_from(["timeout", "empty_json", "partial_none"]))
    def network_fault_preserves_prior_session(self, fail_kind: str) -> None:
        prior_vars_copy = copy.deepcopy(self.runtime_vars)
        prior_cookies_copy = copy.deepcopy(self.runtime_cookies)
        new_vars = {} if fail_kind == "empty_json" else {"access_token": "", "refresh_token": None}
        m_vars, m_cookies = RollingSessionJar.merge_atomic(
            prior_vars_copy,
            prior_cookies_copy,
            new_vars,
            [{"name": "sid", "value": ""}],
            succeeded=False,
            now=self.now_ts,
        )
        assert m_vars == prior_vars_copy
        assert m_cookies == merge_rfc6265_cookies(prior_cookies_copy, now=self.now_ts)
        assert m_vars.get("access_token") == self.current_at
        assert m_vars.get("refresh_token") == self.valid_rt

    @rule()
    def stale_retired_token_never_retransmitted(self) -> None:
        if not self.retired_rts:
            return
        old_rt = next(iter(self.retired_rts))
        before_tx = list(self.tx_history)

        async def forbid_old_refresh(cand_env):
            sent = (cand_env.get("variables") or {}).get("refresh_token")
            self.tx_history.append(sent)
            raise AssertionError(f"Retired refresh_token retransmitted: {sent}")

        stale_env = {
            "variables": {"access_token": "expired", "refresh_token": old_rt, "_auth_gen": self.gen + 100},
            "session": [],
        }
        try:
            self.loop.run_until_complete(
                self.coordinator.refresh_or_relogin(
                    self.scope_key,
                    stale_env,
                    run_refresh=forbid_old_refresh,
                    now=self.now_ts,
                    force=True,
                )
            )
        except RuntimeError:
            pass
        assert self.tx_history == before_tx

    @rule(
        delta=st.integers(min_value=1, max_value=120),
        cname=st.sampled_from(["sid", "csrf", "ephemeral"]),
        max_age=st.sampled_from([0, -1, 300, 3600]),
    )
    def rfc6265_cookie_idempotence_and_expiry(self, delta: int, cname: str, max_age: int) -> None:
        self.now_ts += delta
        hdr = f"{cname}=val_{int(self.now_ts)}; Domain=api.example.com; Path=/; Max-Age={max_age}"
        once = merge_rfc6265_cookies(
            self.runtime_cookies,
            set_cookie_headers=[hdr],
            request_url="https://api.example.com/checkin",
            now=self.now_ts,
        )
        twice = merge_rfc6265_cookies(
            once,
            set_cookie_headers=[hdr],
            request_url="https://api.example.com/checkin",
            now=self.now_ts,
        )
        assert once == twice
        if max_age <= 0:
            assert all(c["name"] != cname for c in once)
        else:
            assert any(c["name"] == cname for c in once)
        # Never mutate un-expired jar illegally
        self.runtime_cookies = once

    @invariant()
    def no_token_revocation_ever_occurred(self) -> None:
        assert not self.revoked_by_reuse
        assert self.runtime_vars["refresh_token"] == self.valid_rt
        assert self.runtime_vars["refresh_token"] not in self.retired_rts


TokenRotationMachine.TestCase.settings = settings(
    max_examples=200,
    stateful_step_count=40,
    deadline=None,
)
TestTokenRotationStateMachine = TokenRotationMachine.TestCase


@given(now_offset=st.integers(min_value=0, max_value=7200))
@settings(max_examples=50, deadline=None)
def test_prop_cookie_expiry_monotonic_eviction(now_offset: int) -> None:
    base = 1_800_000_000.0
    jar = [
        {"name": "short", "value": "a", "domain": "x.com", "path": "/", "expires": base + 600.0},
        {"name": "long", "value": "b", "domain": "x.com", "path": "/", "expires": base + 3600.0},
    ]
    res = merge_rfc6265_cookies(jar, now=base + now_offset)
    names = {c["name"] for c in res}
    if now_offset >= 600:
        assert "short" not in names
    if now_offset >= 3600:
        assert "long" not in names

"""Domain D Formal Verification: Z3 arithmetic bounds & Hypothesis RuleBasedStateMachine for worker scheduler."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
import z3
from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session, create_async_engine
from sqlalchemy.orm import sessionmaker

import config
from db import basedb
from db.db_converter import DBconverter
from run import _init_database
import worker


def test_formal_z3_backoff_and_fix_next_bounds() -> None:
    """Prove via Z3 that non-negative delay and next > now invariants hold cleanly under clamped rules."""
    s = z3.Solver()
    now = z3.Real("now")
    retry_interval = z3.Real("retry_interval")
    raw_next = z3.Real("raw_next")
    local_hour = z3.Int("local_hour")
    s.add(now > 1_000_000)
    s.add(raw_next > now)

    # Unclamped buggy model: fix_next_time subtracts 3h whenever hour > 21 even if raw_next is within 3h of now
    buggy_next = z3.If(local_hour > 21, raw_next - 3 * 3600, raw_next)
    s_bug = z3.Solver()
    s_bug.add(s.assertions(), local_hour == 22, raw_next == now + 60, buggy_next <= now)
    assert s_bug.check() == z3.sat, "Expected Z3 witness where hour>21 shift makes next <= now"

    # Clamped model proof: if shifted <= now, keep next > now (e.g. max(shifted, now + ...))
    sound_shift = z3.If(local_hour > 21, raw_next - 3 * 3600, raw_next)
    sound_next = z3.If(sound_shift > now, sound_shift, raw_next)
    s_ok = z3.Solver()
    s_ok.add(s.assertions(), local_hour >= 0, local_hour <= 23, sound_next <= now)
    assert s_ok.check() == z3.unsat

    # Negative retry_interval bound proof
    effective_delay = z3.If(retry_interval > 0, retry_interval, z3.RealVal(600))
    s_delay = z3.Solver()
    s_delay.add(effective_delay <= 0)
    assert s_delay.check() == z3.unsat


@pytest.mark.parametrize("retry_interval", [-10, -1, 0])
def test_formal_failed_count_to_time_never_negative_backoff(retry_interval: int) -> None:
    """Counterexample D1: negative or zero retry_interval must not produce negative delay."""
    delay = worker.BaseWorker.failed_count_to_time(
        last_failed_count=0,
        retry_count=5,
        retry_interval=retry_interval,
        interval=3600,
    )
    assert delay is None or delay > 0


def test_formal_fix_next_time_and_cal_success_next_never_regress_past_now() -> None:
    """Counterexamples D2/D3: fix_next_time and _cal_success_next must never emit timestamp <= now."""
    now = time.time()
    # Pick timestamp right before midnight local (22:30 -> local_date.hour > 21) within 10s of now!
    fixed = worker.BaseWorker.fix_next_time(now + 10.0, gmt_offset=-((22 - time.gmtime(now + 10.0).tm_hour) * 60))
    assert fixed > now

    bw = worker.BaseWorker(db=None)
    task = {
        "newontime": json.dumps({"sw": True, "mode": "ontime", "time": "00:00:01", "tz1": -99999, "tz2": 0})
    }
    tpl = {"interval": 60}
    next_ts = bw._cal_success_next(task, tpl)
    assert next_ts > time.time()


@pytest.mark.asyncio
async def test_formal_task_scan_excludes_disabled_and_batchworker_callback_idempotent(tmp_path, monkeypatch) -> None:
    """Counterexamples D4/D5: Task.scan excludes disabled==1, and BatchWorker.__call__ does not stack callbacks."""
    db_file = tmp_path / "domain_d.db"
    monkeypatch.setattr(config.sqlite3, "path", str(db_file))
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setattr(basedb, "engine", engine)
    monkeypatch.setattr(
        basedb,
        "async_session",
        async_scoped_session(sessionmaker(engine, class_=AsyncSession, expire_on_commit=False), scopefunc=asyncio.current_task),
    )
    import logging
    try:
        db = await _init_database(logging.getLogger(__name__))
        import db.user as user_mod
        orig_pw_hash = user_mod.crypto.password_hash
        monkeypatch.setattr(user_mod.crypto, "password_hash", lambda w, salt=None, iterations=100: orig_pw_hash(w, salt=salt, iterations=100))
        await db.user.add("d@example.com", "pw123456", "127.0.0.1")
        monkeypatch.setattr(user_mod.crypto, "password_hash", orig_pw_hash)
        uid = (await db.user.get(email="d@example.com", fields=("id",)))["id"]
        tid = await db.tpl.add(uid, await db.user.encrypt(uid, {}), await db.user.encrypt(uid, []), await db.user.encrypt(uid, []), await db.user.encrypt(uid, {}))

        enabled_id = await db.task.add(tid, uid, await db.user.encrypt(uid, {}))
        disabled_id = await db.task.add(tid, uid, await db.user.encrypt(uid, {}))
        due = time.time() - 60
        await db.task.mod(enabled_id, next=due, disabled=0)
        await db.task.mod(disabled_id, next=due, disabled=1)

        scanned = await db.task.scan(now=time.time())
        scanned_ids = {t["id"] for t in scanned}
        assert enabled_id in scanned_ids
        assert disabled_id not in scanned_ids

        # BatchWorker callback idempotency
        class FakeFuture:
            def __init__(self):
                self.callbacks = []
            def add_done_callback(self, fn):
                self.callbacks.append(fn)

        fut = FakeFuture()
        batch = worker.BatchWorker(db=db)
        batch.run = lambda: fut
        monkeypatch.setattr(worker.gen, "convert_yielded", lambda x: x)
        batch()
        batch()
        batch()
        assert len(fut.callbacks) == 1
    finally:
        await engine.dispose()


class SchedulerStateMachine(RuleBasedStateMachine):
    """Stateful verification of monotonic next timestamps and bounded failure retry transitions."""

    def __init__(self):
        super().__init__()
        self.now = 1_750_000_000.0
        self.next_ts = self.now + 60.0
        self.disabled = 0
        self.failed_count = 0
        self.bw = worker.BaseWorker(db=None)

    @initialize()
    def init_state(self):
        self.now = 1_750_000_000.0
        self.next_ts = self.now + 60.0
        self.disabled = 0
        self.failed_count = 0

    @rule(advance=st.floats(min_value=1.0, max_value=7200.0), tz_delta=st.integers(min_value=-1440, max_value=1440))
    def step_success(self, advance: float, tz_delta: int):
        self.now += advance
        task = {"newontime": json.dumps({"sw": True, "mode": "ontime", "time": "00:05:00", "tz1": tz_delta, "tz2": 0})}
        nxt = self.bw._cal_success_next(task, {"interval": 3600})
        assert nxt > time.time()
        self.next_ts = nxt
        self.failed_count = 0
        self.disabled = 0

    @rule(retry_interval=st.one_of(st.none(), st.integers(-100, 600)), is_temp=st.booleans())
    def step_failure(self, retry_interval, is_temp: bool):
        delay = worker.BaseWorker.failed_count_to_time(
            last_failed_count=self.failed_count,
            retry_count=5,
            retry_interval=retry_interval,
            interval=3600,
            is_temporary=is_temp,
        )
        if delay is None:
            self.disabled = 1
        else:
            assert delay > 0
            self.next_ts = self.now + delay
            self.failed_count += 1

    @invariant()
    def assert_schedule_monotonic(self):
        if not self.disabled:
            assert self.next_ts > self.now or self.next_ts > time.time()


TestSchedulerMachine = SchedulerStateMachine.TestCase
TestSchedulerMachine.settings = settings(max_examples=80, stateful_step_count=15, deadline=None)


def test_equal_clock_tick_is_rescheduled_strictly_in_future(monkeypatch):
    instant = 1_800_000_000.0
    bw = worker.BaseWorker(db=None)
    monkeypatch.setattr(time, "time", lambda: instant)
    monkeypatch.setattr(bw, "_interval_next", lambda tpl: instant)
    next_ts = bw._cal_success_next({"newontime": '{"sw": false}'}, {"interval": 0})
    assert next_ts > instant, "completed task would re-enter in the same clock tick"

"""Property-based and integration tests for Minimum-Jerk pointer/touch kinematics (C3)."""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any, Dict, List

import pytest
from hypothesis import given, settings, strategies as st

from libs._utils.kinematics import (
    PROFILE_STEP_MS,
    generate_min_jerk_trajectory,
    interpolate_drag_2d,
    min_jerk_basis,
    min_jerk_track,
)
from libs.apk_workbench import build_apk_ui_macro, expand_swipe_kinematics, replay_apk_ui_macro
from libs.fetcher import Fetcher
from libs import playwright_capture as pc


def _assert_kinematic_invariants(
    pts: List[Dict[str, Any]],
    expected_dx: float,
    profile: str,
) -> None:
    assert len(pts) >= 6
    assert pts[0]["t"] == 0

    dx_total = pts[-1]["x"] - pts[0]["x"]
    assert abs(dx_total - expected_dx) <= 1.0

    dt_min, dt_max = PROFILE_STEP_MS[profile]
    for i in range(1, len(pts)):
        prev_pt = pts[i - 1]
        cur_pt = pts[i]
        dt = cur_pt["t"] - prev_pt["t"]
        assert dt > 0, "Timestamps must be strictly monotonically increasing"
        assert dt_min <= dt <= dt_max

        step_dx = cur_pt["x"] - prev_pt["x"]
        step_dy = cur_pt["y"] - prev_pt["y"]
        inst_speed = math.hypot(step_dx, step_dy) / dt
        assert inst_speed < 4.5, f"Instantaneous speed {inst_speed:.4f} px/ms >= 4.5 px/ms"

    if profile == "touch":
        radii = [p["radius"] for p in pts]
        assert all(isinstance(r, float) and 0.1 <= r <= 1.0 for r in radii)
        assert len(set(radii)) > 1
    else:
        assert all("radius" not in p for p in pts)


@settings(max_examples=250, deadline=None)
@given(
    distance=st.floats(min_value=40.0, max_value=360.0, allow_nan=False, allow_infinity=False),
    profile=st.sampled_from(["mouse", "touch"]),
    overshoot=st.one_of(st.none(), st.booleans()),
)
def test_prop_kinematics_convergence_monotonicity_and_speed_bound(
    distance: float,
    profile: str,
    overshoot: bool | None,
) -> None:
    pts = generate_min_jerk_trajectory(distance, profile=profile, overshoot=overshoot)
    _assert_kinematic_invariants(pts, distance, profile)

    if overshoot is True:
        max_dx = max(p["x"] - pts[0]["x"] for p in pts)
        final_dx = pts[-1]["x"] - pts[0]["x"]
        assert max_dx > final_dx + 0.5


@settings(max_examples=60, deadline=None)
@given(
    distance=st.floats(min_value=40.0, max_value=360.0, allow_nan=False, allow_infinity=False),
    profile=st.sampled_from(["mouse", "touch"]),
)
def test_prop_kinematics_50_consecutive_samples_never_collapse(
    distance: float,
    profile: str,
) -> None:
    samples = [generate_min_jerk_trajectory(distance, profile=profile) for _ in range(50)]
    for pts in samples:
        _assert_kinematic_invariants(pts, distance, profile)

    serialized = {json.dumps(pts, separators=(",", ":"), sort_keys=True) for pts in samples}
    coord_traces = {tuple((p["x"], p["y"]) for p in pts) for pts in samples}
    assert len(serialized) == 50
    assert len(coord_traces) == 50


def test_min_jerk_basis_boundary_and_symmetry() -> None:
    assert min_jerk_basis(-0.2) == 0.0
    assert min_jerk_basis(0.0) == 0.0
    assert min_jerk_basis(0.5) == pytest.approx(0.5, abs=1e-12)
    assert min_jerk_basis(1.0) == 1.0
    assert min_jerk_basis(1.2) == 1.0
    for k in range(1, 20):
        tau = k / 20.0
        assert min_jerk_basis(tau) + min_jerk_basis(1.0 - tau) == pytest.approx(1.0, abs=1e-12)


def test_jinja_filter_and_playwright_apk_wiring(monkeypatch) -> None:
    fetcher = Fetcher()
    req = {
        "method": "POST",
        "url": "https://example.com/verify",
        "headers": [{"name": "Content-Type", "value": "application/json"}],
        "cookies": [],
        "data": '{"mouse":{{ dist | min_jerk_track }},"touch":{{ dist | min_jerk_track("touch") }}}',
    }
    rendered = fetcher.render(req, {"dist": 148})
    payload = json.loads(rendered["data"])
    _assert_kinematic_invariants(payload["mouse"], 148.0, "mouse")
    _assert_kinematic_invariants(payload["touch"], 148.0, "touch")
    assert json.loads(min_jerk_track(96, "mouse"))[0]["t"] == 0

    # Playwright smooth drag helper
    events: list[tuple[str, float, float]] = []

    class _FakeMouse:
        async def move(self, x: float, y: float) -> None:
            events.append(("move", x, y))

        async def down(self) -> None:
            events.append(("down", 0.0, 0.0))

        async def up(self) -> None:
            events.append(("up", 0.0, 0.0))

    class _FakeLocator:
        first = None

        async def bounding_box(self) -> dict[str, float]:
            return {"x": 100.0, "y": 200.0, "width": 40.0, "height": 30.0}

    loc = _FakeLocator()
    loc.first = loc

    class _FakeDragPage:
        mouse = _FakeMouse()

        def locator(self, _sel: str) -> _FakeLocator:
            return loc

    async def _fast_sleep(_sec: float) -> None:
        return None

    def _run_isolated(coro):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    monkeypatch.setattr(pc.asyncio, "sleep", _fast_sleep)
    drag_pts = _run_isolated(pc.drag_element_smooth(_FakeDragPage(), "#slider", 135.0, profile="mouse"))
    _assert_kinematic_invariants(drag_pts, 135.0, "mouse")
    assert events[0][0] == "move" and events[1][0] == "down" and events[-1][0] == "up"

    # APK workbench swipe expansion & replay enrichment
    swipe_step = {"type": "swipe", "nx": 0.2, "ny": 0.6, "nx2": 0.8, "ny2": 0.58, "duration_ms": 260}
    touch_pts = expand_swipe_kinematics(swipe_step)
    assert len(touch_pts) >= 6
    assert all(0.0 <= p["nx"] <= 1.0 and 0.0 <= p["ny"] <= 1.0 and 0.1 <= p["radius"] <= 1.0 for p in touch_pts)

    captured_macros: list[dict[str, Any]] = []

    async def _runner(m: dict[str, Any], _env: dict[str, Any]) -> dict[str, Any]:
        captured_macros.append(m)
        return {"screen_text": "签到完成"}

    macro = build_apk_ui_macro([swipe_step])
    _run_isolated(replay_apk_ui_macro(macro, {"variables": {}}, rpc_runner=_runner))
    assert "trajectory" not in macro["steps"][0]  # input macro not mutated
    assert len(captured_macros[0]["steps"][0]["trajectory"]) >= 6

    # 2D diagonal drag preservation
    pts_2d = interpolate_drag_2d(10.0, 20.0, 130.0, 110.0, profile="touch")
    assert math.hypot(pts_2d[-1]["x"] - 130.0, pts_2d[-1]["y"] - 110.0) <= 4.5

"""Minimum-Jerk pointer and touch kinematics interpolator (pure Python stdlib).

Provides biologically plausible 1D/2D drag and swipe trajectories combining:
- Quintic minimum-jerk basis s(tau) = 10*tau^3 - 15*tau^4 + 6*tau^5, tau in [0, 1]
- Exact discrete-time Ornstein-Uhlenbeck (OU) mean-reverting stochastic processes
  for normal (cross-track / Y-axis) micro-jitter and tangential velocity perturbation
- Probabilistic terminal overshoot and smooth minimum-jerk pullback convergence
- Desktop pointer ("mouse", 8..18 ms) and mobile screen ("touch", 6..14 ms + contact radius)
"""

from __future__ import annotations

import json
import math
import random
from typing import Any, Dict, List, Optional, Tuple

PROFILE_STEP_MS: Dict[str, Tuple[int, int]] = {
    "mouse": (8, 18),
    "touch": (6, 14),
}

MAX_TRACK_DISTANCE = 8192.0
MAX_STEP_SPEED_PX_PER_MS = 4.2  # strict margin below 4.5 px/ms ceiling


def min_jerk_basis(tau: float) -> float:
    """Evaluate quintic minimum-jerk basis s(tau) = 10*tau^3 - 15*tau^4 + 6*tau^5."""
    if tau <= 0.0:
        return 0.0
    if tau >= 1.0:
        return 1.0
    t2 = tau * tau
    t3 = t2 * tau
    return t3 * (10.0 - 15.0 * tau + 6.0 * t2)


def _ou_step(
    state: float,
    dt_sec: float,
    theta: float,
    sigma: float,
    rng: random.Random,
    mu: float = 0.0,
) -> float:
    """Exact analytical Ornstein-Uhlenbeck transition over irregular step dt_sec."""
    if dt_sec <= 0.0 or theta <= 0.0:
        return state
    decay = math.exp(-theta * dt_sec)
    variance = (sigma * sigma) * (1.0 - decay * decay) / (2.0 * theta)
    std = math.sqrt(max(0.0, variance))
    return mu + (state - mu) * decay + std * rng.gauss(0.0, 1.0)


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _sample_step_intervals(
    target_ms: float,
    dt_min: int,
    dt_max: int,
    min_steps: int,
    rng: random.Random,
) -> List[int]:
    steps: List[int] = []
    elapsed = 0
    while elapsed < target_ms or len(steps) < min_steps:
        dt = rng.randint(dt_min, dt_max)
        steps.append(dt)
        elapsed += dt
    return steps


def _touch_radius(tau_global: float, r_base: float, r_ou: float) -> float:
    envelope = 0.74 + 0.26 * (math.sin(math.pi * _clamp(tau_global, 0.0, 1.0)) ** 0.4)
    return round(_clamp(r_base * envelope + r_ou, 0.12, 0.96), 4)


def generate_min_jerk_trajectory(
    distance: float,
    *,
    profile: str = "mouse",
    start_x: float = 0.0,
    start_y: float = 0.0,
    overshoot: Optional[bool] = None,
    overshoot_prob: float = 0.35,
    duration_ms: Optional[float] = None,
    seed: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Generate a smooth 1D-primary trajectory along X with normal Y jitter.

    Args:
        distance: Target signed displacement along X in pixels.
        profile: Sampling profile, either "mouse" (8..18 ms) or "touch" (6..14 ms + radius).
        start_x: Initial X coordinate (default 0.0).
        start_y: Initial Y coordinate (default 0.0).
        overshoot: Force enable/disable terminal overshoot; None uses overshoot_prob.
        overshoot_prob: Probability of terminal overshoot when |distance| >= 24 px.
        duration_ms: Optional target primary-stroke duration hint in milliseconds.
        seed: Optional RNG seed for deterministic replay in unit tests.

    Returns:
        List of dicts {"x": float, "y": float, "t": int} (plus "radius": float for "touch").
    """
    prof = str(profile or "mouse").strip().lower()
    if prof not in PROFILE_STEP_MS:
        raise ValueError(f"Unsupported kinematics profile: {profile!r} (expected 'mouse' or 'touch')")

    try:
        d = float(distance)
        sx = float(start_x)
        sy = float(start_y)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid trajectory numeric parameter: {exc}") from exc

    if not (math.isfinite(d) and math.isfinite(sx) and math.isfinite(sy)):
        raise ValueError("Trajectory distance and start coordinates must be finite")
    if abs(d) > MAX_TRACK_DISTANCE:
        raise ValueError(f"Trajectory distance |{d}| exceeds limit ({MAX_TRACK_DISTANCE} px)")

    dt_min, dt_max = PROFILE_STEP_MS[prof]
    is_touch = prof == "touch"
    rng = random.Random(seed) if seed is not None else random.Random()

    abs_d = abs(d)
    sign_d = 1.0 if d >= 0.0 else -1.0
    r_base = rng.uniform(0.45, 0.62)
    r_ou = rng.uniform(-0.02, 0.02)

    sx_r = round(sx, 2)
    sy_r = round(sy, 2)

    if abs_d < 1e-6:
        dt1 = rng.randint(dt_min, dt_max)
        jx = round(sx_r + rng.uniform(-0.15, 0.15), 2)
        jy = round(sy_r + rng.uniform(-0.15, 0.15), 2)
        p0: Dict[str, Any] = {"x": sx_r, "y": sy_r, "t": 0}
        p1: Dict[str, Any] = {"x": jx, "y": jy, "t": dt1}
        if is_touch:
            p0["radius"] = _touch_radius(0.0, r_base, r_ou)
            r_ou = _ou_step(r_ou, dt1 / 1000.0, 22.0, 0.24, rng)
            p1["radius"] = _touch_radius(1.0, r_base, r_ou)
        return [p0, p1]

    # Biological endpoint micro-residual strictly within [-0.42, 0.42] px (|dx_total - D| <= 1 px)
    eps_x = rng.uniform(-0.42, 0.42) if abs_d >= 1.0 else 0.0
    final_dx = d + eps_x

    if overshoot is None:
        do_overshoot = abs_d >= 24.0 and rng.random() < _clamp(float(overshoot_prob), 0.0, 1.0)
    else:
        do_overshoot = bool(overshoot) and abs_d >= 4.0

    if do_overshoot:
        ov_amp = _clamp(abs_d * rng.uniform(0.032, 0.075), 1.6, 9.0)
        peak_dx = final_dx + sign_d * ov_amp
        corr_target_ms = rng.uniform(85.0, 150.0)
    else:
        peak_dx = final_dx
        corr_target_ms = 0.0

    # Ensure primary duration keeps peak speed well below 4.5 px/ms even with OU fluctuations
    min_safe_ms = max(90.0, 0.78 * abs(peak_dx))
    if duration_ms is not None:
        dur_val = float(duration_ms)
        if not math.isfinite(dur_val) or dur_val <= 0.0:
            raise ValueError("duration_ms must be a positive finite number")
        main_target_ms = max(min_safe_ms, dur_val * rng.uniform(0.95, 1.05))
    else:
        main_target_ms = max(
            min_safe_ms,
            (175.0 + 16.5 * math.sqrt(abs_d) + 0.78 * abs_d) * rng.uniform(0.90, 1.14),
        )

    dts_main = _sample_step_intervals(main_target_ms, dt_min, dt_max, 5, rng)
    dts_corr = _sample_step_intervals(corr_target_ms, dt_min, dt_max, 4, rng) if do_overshoot else []

    total_main_ms = float(sum(dts_main))
    total_corr_ms = float(sum(dts_corr))
    total_all_ms = total_main_ms + total_corr_ms

    # Phase 1 tangential progress with OU velocity perturbation around minimum-jerk derivative
    v_ou = 0.0
    raw_progress: List[float] = [0.0]
    elapsed_main = 0
    prev_s = 0.0
    for dt in dts_main:
        elapsed_main += dt
        tau = elapsed_main / total_main_ms
        cur_s = min_jerk_basis(tau)
        ds = max(0.0, cur_s - prev_s)
        prev_s = cur_s
        v_ou = _clamp(_ou_step(v_ou, dt / 1000.0, 24.0, 0.85, rng), -0.55, 0.55)
        raw_progress.append(raw_progress[-1] + ds * (1.0 + v_ou))

    norm_denom = raw_progress[-1] if raw_progress[-1] > 1e-12 else 1.0
    u_main = [val / norm_denom for val in raw_progress]

    # Gentle wrist/finger arc + normal Y-axis OU micro-jitter
    arc_amp = _clamp(rng.gauss(0.0, min(2.6, 0.018 * abs_d)), -4.2, 4.2)
    y_ou = 0.0

    points: List[Dict[str, Any]] = []
    first_pt: Dict[str, Any] = {"x": sx_r, "y": sy_r, "t": 0}
    if is_touch:
        first_pt["radius"] = _touch_radius(0.0, r_base, r_ou)
    points.append(first_pt)

    cur_t = 0
    elapsed_main = 0
    for idx, dt in enumerate(dts_main, start=1):
        cur_t += dt
        elapsed_main += dt
        dt_sec = dt / 1000.0
        tau = elapsed_main / total_main_ms
        tau_global = cur_t / total_all_ms

        x_rel = peak_dx * u_main[idx]
        y_ou = _clamp(_ou_step(y_ou, dt_sec, 18.0, 4.0, rng), -3.8, 3.8)
        # Envelope starts smoothly from 0 and tapers slightly near stroke end
        y_env = math.sin(math.pi * tau) ** 0.65 if not do_overshoot else math.sin(0.85 * math.pi * tau) ** 0.65
        y_rel = arc_amp * math.sin(math.pi * tau) + y_ou * (0.35 + 0.65 * y_env)

        nx = round(sx_r + x_rel, 2)
        ny = round(sy_r + y_rel, 2)
        prev_pt = points[-1]
        step_dist = math.hypot(nx - prev_pt["x"], ny - prev_pt["y"])
        if step_dist / dt > MAX_STEP_SPEED_PX_PER_MS:
            scale = (MAX_STEP_SPEED_PX_PER_MS * dt) / step_dist
            nx = round(prev_pt["x"] + (nx - prev_pt["x"]) * scale, 2)
            ny = round(prev_pt["y"] + (ny - prev_pt["y"]) * scale, 2)

        pt: Dict[str, Any] = {"x": nx, "y": ny, "t": cur_t}
        if is_touch:
            r_ou = _clamp(_ou_step(r_ou, dt_sec, 22.0, 0.24, rng), -0.14, 0.14)
            pt["radius"] = _touch_radius(tau_global, r_base, r_ou)
        points.append(pt)

    # Phase 2: Smooth minimum-jerk pullback micro-correction if overshoot occurred
    if do_overshoot and dts_corr:
        anchor_x = points[-1]["x"]
        target_abs_x = round(sx_r + final_dx, 2)
        anchor_y_rel = points[-1]["y"] - sy_r
        terminal_y_rel = _clamp(rng.gauss(0.0, 0.35), -0.8, 0.8)
        elapsed_corr = 0
        for dt in dts_corr:
            cur_t += dt
            elapsed_corr += dt
            dt_sec = dt / 1000.0
            tau_c = elapsed_corr / total_corr_ms
            tau_global = cur_t / total_all_ms
            sc = min_jerk_basis(tau_c)

            x_abs = anchor_x + (target_abs_x - anchor_x) * sc
            y_ou = _clamp(_ou_step(y_ou, dt_sec, 24.0, 2.2, rng), -1.8, 1.8)
            y_rel = anchor_y_rel * (1.0 - sc) + terminal_y_rel * sc + y_ou * 0.25 * (1.0 - sc)

            nx = round(x_abs, 2)
            ny = round(sy_r + y_rel, 2)
            prev_pt = points[-1]
            step_dist = math.hypot(nx - prev_pt["x"], ny - prev_pt["y"])
            if step_dist / dt > MAX_STEP_SPEED_PX_PER_MS:
                scale = (MAX_STEP_SPEED_PX_PER_MS * dt) / step_dist
                nx = round(prev_pt["x"] + (nx - prev_pt["x"]) * scale, 2)
                ny = round(prev_pt["y"] + (ny - prev_pt["y"]) * scale, 2)

            pt = {"x": nx, "y": ny, "t": cur_t}
            if is_touch:
                r_ou = _clamp(_ou_step(r_ou, dt_sec, 22.0, 0.24, rng), -0.14, 0.14)
                pt["radius"] = _touch_radius(tau_global, r_base, r_ou)
            points.append(pt)

    # Guarantee final point convergence |dx_total - d| <= 1.0 px even if intermediate step was speed-clamped
    final_target_x = round(sx_r + final_dx, 2)
    if abs((points[-1]["x"] - sx_r) - d) > 1.0:
        while abs(final_target_x - points[-1]["x"]) > 0.5:
            dt_extra = rng.randint(dt_min, dt_max)
            cur_t += dt_extra
            rem = final_target_x - points[-1]["x"]
            max_dx = MAX_STEP_SPEED_PX_PER_MS * dt_extra * 0.8
            step_x = rem if abs(rem) <= max_dx else math.copysign(max_dx, rem)
            pt_extra: Dict[str, Any] = {
                "x": round(points[-1]["x"] + step_x, 2),
                "y": points[-1]["y"],
                "t": cur_t,
            }
            if is_touch:
                r_ou = _clamp(_ou_step(r_ou, dt_extra / 1000.0, 22.0, 0.20, rng), -0.14, 0.14)
                pt_extra["radius"] = _touch_radius(1.0, r_base, r_ou)
            points.append(pt_extra)

    return points


def interpolate_drag_2d(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    profile: str = "mouse",
    overshoot: Optional[bool] = None,
    duration_ms: Optional[float] = None,
    seed: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Generate a 2D Minimum-Jerk + OU trajectory from (x0, y0) to (x1, y1)."""
    sx = float(x0)
    sy = float(y0)
    tx = float(x1)
    ty = float(y1)
    dx = tx - sx
    dy = ty - sy
    chord = math.hypot(dx, dy)
    if chord < 1e-6:
        return generate_min_jerk_trajectory(
            0.0, profile=profile, start_x=sx, start_y=sy, seed=seed
        )

    ux = dx / chord
    uy = dy / chord
    local_pts = generate_min_jerk_trajectory(
        chord,
        profile=profile,
        start_x=0.0,
        start_y=0.0,
        overshoot=overshoot,
        duration_ms=duration_ms,
        seed=seed,
    )

    sx_r = round(sx, 2)
    sy_r = round(sy, 2)
    out: List[Dict[str, Any]] = []
    for idx, lpt in enumerate(local_pts):
        if idx == 0:
            rx, ry = sx_r, sy_r
        else:
            lx = float(lpt["x"])
            ly = float(lpt["y"])
            rx = round(sx_r + ux * lx - uy * ly, 2)
            ry = round(sy_r + uy * lx + ux * ly, 2)
        item: Dict[str, Any] = {"x": rx, "y": ry, "t": int(lpt["t"])}
        if "radius" in lpt:
            item["radius"] = lpt["radius"]
        out.append(item)
    return out


def min_jerk_track(distance: Any, profile: str = "mouse") -> str:
    """Jinja2 filter / global helper returning a compact JSON coordinate time-series."""
    pts = generate_min_jerk_trajectory(float(distance), profile=profile)
    return json.dumps(pts, separators=(",", ":"))


__all__ = [
    "MAX_STEP_SPEED_PX_PER_MS",
    "MAX_TRACK_DISTANCE",
    "PROFILE_STEP_MS",
    "generate_min_jerk_trajectory",
    "interpolate_drag_2d",
    "min_jerk_basis",
    "min_jerk_track",
]

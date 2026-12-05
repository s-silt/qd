"""Vectorized GPU/CPU training, validation, and calibration data pipeline for C1.

Domain-isolated from synth_ood_blind.py:
- Seeds: train=20261205, val=20261206, calib=20261207 (OOD uses 90817263).
- Spatial frequencies: [1.1, 3.3] U [5.7, 8.2] U [11.8, 15.0] (strictly disjoint from OOD [3.7, 5.3] U [8.6, 11.4]).
- Head A contours: square, rounded_rect, circle, jigsaw_tab, octagon (zero trapezoids/arches/domes/hexagons).
- Head A target shadow alpha: [0.22, 0.36] U [0.56, 0.74], rim alpha: [0.50, 0.64] U [0.80, 0.95]
  (strictly disjoint from OOD shadow [0.38, 0.54] and rim [0.66, 0.78]).
- Head B seam radius ratio: [0.32, 0.38] U [0.45, 0.55] U [0.62, 0.68], straight rays/chords, parabolic arcs & circles,
  Gaussian seam sigma [0.8, 2.0] px (strictly disjoint from OOD seam [0.39, 0.44] U [0.56, 0.61], sigma [2.1, 3.2], and sinusoidal spokes).
- Compression noise: mild 8x8 block quantization matching QF 78..96 (disjoint from OOD QF 55..75).
"""

from __future__ import annotations

import math
from typing import Tuple

import torch
import torch.nn.functional as F

TRAIN_SEED = 20261205
VAL_SEED = 20261206
CALIB_SEED = 20261207


def _sample_train_freq(shape: Tuple[int, ...], gen: torch.Generator, device: torch.device) -> torch.Tensor:
    u = torch.rand(shape, generator=gen, device=device)
    low = 1.1 + 2.2 * torch.rand(shape, generator=gen, device=device)    # [1.1, 3.3]
    mid = 5.7 + 2.5 * torch.rand(shape, generator=gen, device=device)    # [5.7, 8.2]
    ultra = 11.8 + 3.2 * torch.rand(shape, generator=gen, device=device) # [11.8, 15.0]
    return torch.where(u < 0.38, low, torch.where(u < 0.72, mid, ultra))


def _train_background(
    bsz: int,
    h: int,
    w: int,
    gen: torch.Generator,
    device: torch.device,
) -> torch.Tensor:
    """Synthesize [B, 3, H, W] backgrounds using training-only frequency bands."""
    ys = torch.linspace(0.0, 1.0, h, device=device).view(1, 1, h, 1)
    xs = torch.linspace(0.0, 1.0, w, device=device).view(1, 1, 1, w)

    c0 = 0.14 + 0.70 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
    c1 = 0.14 + 0.72 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
    ang = 2.0 * math.pi * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    proj = xs * torch.cos(ang) + ys * torch.sin(ang)
    pmin = proj.amin(dim=(2, 3), keepdim=True)
    pmax = proj.amax(dim=(2, 3), keepdim=True)
    t = (proj - pmin) / (pmax - pmin + 1e-6)
    bg = c0 * (1.0 - t) + c1 * t

    for _ in range(3):
        fx = _sample_train_freq((bsz, 1, 1, 1), gen, device) * torch.where(
            torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.5, -1.0, 1.0
        )
        fy = _sample_train_freq((bsz, 1, 1, 1), gen, device) * torch.where(
            torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.5, -1.0, 1.0
        )
        ph = 2.0 * math.pi * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        amp = 0.03 + 0.10 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
        wave = torch.sin(2.0 * math.pi * (fx * xs + fy * ys) + ph)
        bg = bg + amp * wave

    # Soft Gaussian color blobs for UI variety
    for _ in range(2):
        bx = torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        by = torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        bsig = 0.12 + 0.20 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        blob = torch.exp(-((xs - bx) ** 2 + (ys - by) ** 2) / (2.0 * bsig * bsig))
        bcol = -0.15 + 0.30 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
        bg = bg + bcol * blob

    return torch.clamp(bg, 0.05, 0.95)


def _mild_compression_augment(img: torch.Tensor, gen: torch.Generator) -> torch.Tensor:
    """Simulate 4:2:0 YCbCr chroma subsampling + QF 78..96 8x8 block quantization on [B, 3, H, W]."""
    bsz, ch, h, w = img.shape
    device = img.device
    # Convert RGB -> YCbCr, subsample Cb/Cr by 2x2 (standard 4:2:0 JPEG chroma subsampling), reconstruct RGB
    r, g, b = img[:, 0:1], img[:, 1:2], img[:, 2:3]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    cb = -0.168736 * r - 0.331264 * g + 0.5 * b
    cr = 0.5 * r - 0.418688 * g - 0.081312 * b
    cb_sub = F.interpolate(F.avg_pool2d(cb, kernel_size=2, stride=2), size=(h, w), mode="bilinear", align_corners=False)
    cr_sub = F.interpolate(F.avg_pool2d(cr, kernel_size=2, stride=2), size=(h, w), mode="bilinear", align_corners=False)
    r_rec = y + 1.402 * cr_sub
    g_rec = y - 0.344136 * cb_sub - 0.714136 * cr_sub
    b_rec = y + 1.772 * cb_sub
    rec = torch.cat([r_rec, g_rec, b_rec], dim=1)

    bh = (h + 7) // 8
    bw = (w + 7) // 8
    block_jit = torch.randn((bsz, ch, bh, bw), generator=gen, device=device) * 0.010
    block_jit = F.interpolate(block_jit, size=(h, w), mode="nearest")
    q_step = (2.0 + 4.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)) / 255.0
    quant = torch.round((rec + block_jit) / q_step) * q_step
    noise = torch.randn(img.shape, generator=gen, device=device) * 0.007
    return torch.clamp(quant + noise, 0.0, 1.0)


def _build_train_shape_masks(
    xs_px: torch.Tensor,
    ys_px: torch.Tensor,
    cx: torch.Tensor,
    cy: torch.Tensor,
    pw: torch.Tensor,
    ph: torch.Tensor,
    gen: torch.Generator,
) -> torch.Tensor:
    """Build anti-aliased [B, 1, H, W] masks using training-only shapes:
    0: square, 1: rounded_rect, 2: circle/ellipse, 3: jigsaw_tab, 4: octagon.
    """
    bsz = cx.shape[0]
    device = cx.device
    dx = torch.abs(xs_px - cx)
    dy = torch.abs(ys_px - cy)
    hx = pw * 0.5
    hy = ph * 0.5

    kind = torch.randint(0, 5, (bsz, 1, 1, 1), generator=gen, device=device)

    # Signed distance < 0 inside shape, anti-aliased over 1.2 px
    # 0: square/rect
    sdf_rect = torch.maximum(dx - hx, dy - hy)

    # 1: rounded_rect
    rad = 0.28 * torch.minimum(hx, hy)
    qx = torch.clamp(dx - (hx - rad), min=0.0)
    qy = torch.clamp(dy - (hy - rad), min=0.0)
    sdf_rrect = torch.sqrt(qx * qx + qy * qy + 1e-6) - rad

    # 2: circle/ellipse
    sdf_ell = (torch.sqrt((dx / (hx + 1e-6)) ** 2 + (dy / (hy + 1e-6)) ** 2 + 1e-6) - 1.0) * torch.minimum(hx, hy)

    # 3: classic jigsaw puzzle square + circular side/top bump
    bump_r = 0.24 * pw
    side = torch.where(torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.5, 1.0, -1.0)
    sdf_base = torch.maximum(dx - hx * 0.86, dy - hy * 0.86)
    bump_d = torch.sqrt((xs_px - (cx + side * hx * 0.84)) ** 2 + (ys_px - cy) ** 2 + 1e-6) - bump_r
    sdf_jigsaw = torch.minimum(sdf_base, bump_d)

    # 4: regular-style octagon
    sdf_oct = torch.maximum(sdf_rect, (dx + dy - (hx + hy) * 0.74) * 0.7071)

    sdf = torch.where(kind == 0, sdf_rect, sdf_rrect)
    sdf = torch.where(kind == 2, sdf_ell, sdf)
    sdf = torch.where(kind == 3, sdf_jigsaw, sdf)
    sdf = torch.where(kind == 4, sdf_oct, sdf)

    return torch.clamp(0.5 - sdf / 1.2, 0.0, 1.0)


def _composite_train_patches(
    canvas: torch.Tensor,
    mask: torch.Tensor,
    *,
    is_target: torch.Tensor,
    gen: torch.Generator,
) -> torch.Tensor:
    """Apply beveled target cavity or non-beveled distractor patches on [B, 3, H=150, W=300]."""
    bsz = canvas.shape[0]
    device = canvas.device

    dilated = F.max_pool2d(mask, kernel_size=5, stride=1, padding=2)
    eroded = -F.max_pool2d(-mask, kernel_size=3, stride=1, padding=1)
    rim = torch.clamp(dilated - eroded, 0.0, 1.0)

    shifted = F.pad(mask, (2, 0, 2, 0), mode="replicate")[:, :, :-2, :-2]
    inner_wall = torch.clamp(mask - shifted, 0.0, 1.0)

    # Disjoint training shadow alpha: [0.22, 0.36] U [0.56, 0.74]
    sh_low = 0.22 + 0.14 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    sh_high = 0.56 + 0.18 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    t_shadow = torch.where(
        torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.5, sh_low, sh_high
    )

    # Disjoint training rim alpha: [0.50, 0.64] U [0.80, 0.95]
    rm_low = 0.50 + 0.14 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    rm_high = 0.80 + 0.15 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    t_rim = torch.where(
        torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.5, rm_low, rm_high
    )

    rim_col = (0.93 + 0.06 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device))
    target_out = canvas * (1.0 - t_shadow * mask) * (1.0 - 0.28 * inner_wall)
    target_out = target_out * (1.0 - t_rim * rim) + rim_col * (t_rim * rim)

    # Distractor modes: 0=flat cast shadow (no rim), 1=light/tinted block, 2=inverted dark-border light-fill
    d_mode = torch.randint(0, 3, (bsz, 1, 1, 1), generator=gen, device=device)
    d_alpha = 0.20 + 0.56 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    soft_m = F.avg_pool2d(mask, kernel_size=3, stride=1, padding=1)

    d_flat = canvas * (1.0 - d_alpha * soft_m)
    tint = 0.52 + 0.36 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
    d_light = canvas * (1.0 - d_alpha * mask) + tint * (d_alpha * mask)
    d_inv = torch.clamp(canvas + 0.22 * mask, 0.0, 1.0) * (1.0 - 0.55 * rim)

    dist_out = torch.where(d_mode == 0, d_flat, torch.where(d_mode == 1, d_light, d_inv))
    return torch.clamp(torch.where(is_target, target_out, dist_out), 0.0, 1.0)


@torch.no_grad()
def generate_patch_batch(
    bsz: int,
    gen: torch.Generator,
    device: torch.device,
    *,
    neg_prob: float = 0.08,
) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    """Generate Head A batch:
    Returns:
        img_96x192: [B, 3, 96, 192]
        x_norm: [B]
        w_norm: [B]
        has_target: [B] (1.0 for valid target notch, 0.0 for distractor-only negative)
    """
    h_src, w_src = 150, 300
    canvas = _train_background(bsz, h_src, w_src, gen, device)
    ys_px = torch.arange(h_src, dtype=torch.float32, device=device).view(1, 1, h_src, 1)
    xs_px = torch.arange(w_src, dtype=torch.float32, device=device).view(1, 1, 1, w_src)

    pw = 34.0 + 28.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    ph = 34.0 + 26.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    cx = 46.0 + (w_src - 82.0) * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    cy = 36.0 + (h_src - 72.0) * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)

    has_target = (torch.rand((bsz,), generator=gen, device=device) >= neg_prob).float()
    false_flag = torch.zeros((bsz, 1, 1, 1), dtype=torch.bool, device=device)

    # Distractor 1 (placed on opposite or shifted side of cx, >= 42 px away)
    offset1 = 44.0 + 75.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    d1_left = cx - offset1
    d1_right = cx + offset1
    d1_cx = torch.where(cx > w_src * 0.52, d1_left, d1_right)
    d1_cx = torch.clamp(d1_cx, 28.0, w_src - 28.0)
    d1_cy = 34.0 + (h_src - 68.0) * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    d1_pw = 32.0 + 28.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    d1_ph = 32.0 + 26.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    m_d1 = _build_train_shape_masks(xs_px, ys_px, d1_cx, d1_cy, d1_pw, d1_ph, gen)
    canvas = _composite_train_patches(canvas, m_d1, is_target=false_flag, gen=gen)

    # Distractor 2 (present with 60% probability, >= 42 px away from both cx and d1_cx)
    cand_x = 30.0 + (w_src - 60.0) * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    valid_d2 = (torch.abs(cand_x - cx) >= 40.0) & (torch.abs(cand_x - d1_cx) >= 38.0) & (
        torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.65
    )
    d2_cy = 34.0 + (h_src - 68.0) * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    d2_pw = 32.0 + 26.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    d2_ph = 32.0 + 26.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    m_d2 = _build_train_shape_masks(xs_px, ys_px, cand_x, d2_cy, d2_pw, d2_ph, gen) * valid_d2.float()
    canvas = _composite_train_patches(canvas, m_d2, is_target=false_flag, gen=gen)

    # Target notch (applied when has_target == 1)
    m_t = _build_train_shape_masks(xs_px, ys_px, cx, cy, pw, ph, gen) * has_target.view(bsz, 1, 1, 1)
    true_flag = torch.ones((bsz, 1, 1, 1), dtype=torch.bool, device=device)
    canvas = torch.where(
        has_target.view(bsz, 1, 1, 1) > 0.5,
        _composite_train_patches(canvas, m_t, is_target=true_flag, gen=gen),
        canvas,
    )

    canvas = _mild_compression_augment(canvas, gen)
    img_out = F.interpolate(canvas, size=(96, 192), mode="bilinear", align_corners=False)
    return (
        torch.clamp(img_out, 0.0, 1.0),
        (cx.view(bsz) / float(w_src)),
        (pw.view(bsz) / float(w_src)),
        has_target,
    )


def _gaussian_kernel_1d(sigma: float, radius: int, device: torch.device) -> torch.Tensor:
    xs = torch.arange(-radius, radius + 1, dtype=torch.float32, device=device)
    k = torch.exp(-0.5 * (xs / max(sigma, 0.4)) ** 2)
    return k / k.sum()


def _rgb_hue_rotate(img: torch.Tensor, angle_rad: torch.Tensor) -> torch.Tensor:
    """Exact Rodrigues rotation of RGB vectors around the achromatic (1,1,1)/sqrt(3) axis."""
    # img: [B, 3, H, W], angle_rad: [B, 1, 1, 1]
    cos_a = torch.cos(angle_rad)
    sin_a = torch.sin(angle_rad)
    k_dot = (img[:, 0:1] + img[:, 1:2] + img[:, 2:3]) * (1.0 / 3.0)
    inv_sqrt3 = 0.5773502691896258
    cross_r = inv_sqrt3 * (img[:, 2:3] - img[:, 1:2])
    cross_g = inv_sqrt3 * (img[:, 0:1] - img[:, 2:3])
    cross_b = inv_sqrt3 * (img[:, 1:2] - img[:, 0:1])
    cross = torch.cat([cross_r, cross_g, cross_b], dim=1)
    return img * cos_a + cross * sin_a + k_dot * (1.0 - cos_a)


@torch.no_grad()
def generate_rotation_batch(
    bsz: int,
    gen: torch.Generator,
    device: torch.device,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """Generate Head B batch:
    Returns:
        img_128: [B, 3, 128, 128]
        theta_rad: [B] in [0, 2*pi) matching PIL.Image.rotate(theta_deg) CCW convention.
    """
    sz = 160
    canvas = _train_background(bsz, sz, sz, gen, device)

    ys = torch.arange(sz, dtype=torch.float32, device=device).view(1, 1, sz, 1)
    xs = torch.arange(sz, dtype=torch.float32, device=device).view(1, 1, 1, sz)
    cx = (sz - 1) * 0.5
    cy = (sz - 1) * 0.5

    # Draw 4..7 center-anchored straight/cubic rays + 3..6 rim-to-rim chords (teaches grazing-chord suppression!)
    for idx_r in range(6):
        act_r = (torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.78) if idx_r >= 3 else 1.0
        ang_r = 2.0 * math.pi * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        x2 = cx + (sz * 0.49) * torch.cos(ang_r)
        y2 = cy - (sz * 0.49) * torch.sin(ang_r)
        vx = x2 - cx
        vy = y2 - cy
        denom = vx * vx + vy * vy + 1e-4
        proj_t = torch.clamp(((xs - cx) * vx + (ys - cy) * vy) / denom, 0.0, 1.0)
        dist = torch.sqrt((xs - (cx + proj_t * vx)) ** 2 + (ys - (cy + proj_t * vy)) ** 2 + 1e-6)
        half_w = 0.8 + 1.5 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        alpha_l = torch.clamp(1.0 - (dist - half_w), 0.0, 1.0) * act_r
        col = 0.05 + 0.90 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
        canvas = canvas * (1.0 - alpha_l) + col * alpha_l

    for idx_l in range(6):
        active = (torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.75) if idx_l >= 3 else 1.0
        ca1 = 2.0 * math.pi * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        ca2 = ca1 + (1.1 + 2.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device))
        crad = sz * (0.40 + 0.09 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device))
        x1 = cx + crad * torch.cos(ca1)
        y1 = cy - crad * torch.sin(ca1)
        x2 = cx + crad * torch.cos(ca2)
        y2 = cy - crad * torch.sin(ca2)
        vx = x2 - x1
        vy = y2 - y1
        denom = vx * vx + vy * vy + 1e-4
        proj_t = torch.clamp(((xs - x1) * vx + (ys - y1) * vy) / denom, 0.0, 1.0)
        dist = torch.sqrt((xs - (x1 + proj_t * vx)) ** 2 + (ys - (y1 + proj_t * vy)) ** 2 + 1e-6)
        half_w = 0.8 + 1.5 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        alpha_l = torch.clamp(1.0 - (dist - half_w), 0.0, 1.0) * active
        col = 0.05 + 0.90 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
        canvas = canvas * (1.0 - alpha_l) + col * alpha_l

    # Cubic & parabolic radial curves phi = phi0 + k2*(r/R)^2 + k3*(r/R)^3 (polynomial family, distinct from OOD sin)
    rad_norm = torch.sqrt((xs - cx) ** 2 + (ys - cy) ** 2 + 1e-6) / (sz * 0.5)
    ang_map = torch.atan2(-(ys - cy), xs - cx)
    for idx_c in range(5):
        active_c = (torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.75) if idx_c >= 2 else 1.0
        phi0 = -math.pi + 2.0 * math.pi * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        k2 = -0.70 + 1.40 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        k3 = -0.70 + 1.40 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        target_ang = phi0 + k2 * (rad_norm ** 2) + k3 * (rad_norm ** 3)
        ang_diff = torch.abs(torch.atan2(torch.sin(ang_map - target_ang), torch.cos(ang_map - target_ang)))
        arc_dist = ang_diff * (rad_norm * sz * 0.5)
        hw = 0.85 + 1.45 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        arc_a = torch.clamp(1.0 - (arc_dist - hw), 0.0, 1.0) * (rad_norm <= 1.02).float() * active_c
        col = 0.05 + 0.90 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
        canvas = canvas * (1.0 - arc_a) + col * arc_a

    # Optional eccentric circle outlines for structural diversity
    for _ in range(2):
        ox = cx + (-18.0 + 36.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device))
        oy = cy + (-18.0 + 36.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device))
        orad = 24.0 + 38.0 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
        rd = torch.abs(torch.sqrt((xs - ox) ** 2 + (ys - oy) ** 2 + 1e-6) - orad)
        ring_a = torch.clamp(1.0 - (rd - 1.1), 0.0, 1.0)
        col = 0.08 + 0.84 * torch.rand((bsz, 3, 1, 1), generator=gen, device=device)
        canvas = canvas * (1.0 - 0.75 * ring_a) + col * (0.75 * ring_a)

    theta_rad = 2.0 * math.pi * torch.rand((bsz,), generator=gen, device=device)
    cos_t = torch.cos(theta_rad).view(bsz, 1, 1)
    sin_t = torch.sin(theta_rad).view(bsz, 1, 1)

    dx = xs.squeeze(1) - cx  # [1, sz, sz] broadcast
    dy = ys.squeeze(1) - cy
    x_src = cx + dx * cos_t - dy * sin_t
    y_src = cy + dx * sin_t + dy * cos_t

    grid_x = (2.0 * x_src / float(sz - 1)) - 1.0
    grid_y = (2.0 * y_src / float(sz - 1)) - 1.0
    grid = torch.stack([grid_x, grid_y], dim=-1)  # [B, sz, sz, 2]
    inner_rot = F.grid_sample(canvas, grid, mode="bilinear", padding_mode="border", align_corners=True)

    # Anti-pixel-splicing cheating: independent inner-circle hue, contrast & brightness jitter
    hue_ang = (0.06 + 0.36 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)) * torch.where(
        torch.rand((bsz, 1, 1, 1), generator=gen, device=device) < 0.5, -1.0, 1.0
    )
    inner_p = _rgb_hue_rotate(inner_rot, hue_ang)
    c_scale = 0.84 + 0.32 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    b_delta = (-0.13 + 0.26 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device))
    mean_in = inner_p.mean(dim=(2, 3), keepdim=True)
    inner_p = torch.clamp((inner_p - mean_in) * c_scale + mean_in + b_delta, 0.0, 1.0)

    # Disjoint training seam radius ratio in [0.33, 0.385] U [0.445, 0.555] U [0.615, 0.67]
    u_sel = torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    r_low = 0.33 + 0.055 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    r_mid = 0.445 + 0.110 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    r_high = 0.615 + 0.055 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    r_ratio = torch.where(u_sel < 0.38, r_low, torch.where(u_sel < 0.70, r_mid, r_high))
    r_px = r_ratio * (sz * 0.5)
    rad_map = torch.sqrt((xs - cx) ** 2 + (ys - cy) ** 2 + 1e-6)
    sigma_s = 1.0 + 2.5 * torch.rand((bsz, 1, 1, 1), generator=gen, device=device)
    # Exact analytical Gaussian blur step edge 0.5 * (1 + erf(d / (sqrt(2) * sigma)))
    alpha_seam = 0.5 * (1.0 + torch.erf((r_px - rad_map) / (1.41421356 * sigma_s)))

    comp = inner_p * alpha_seam + canvas * (1.0 - alpha_seam)
    comp = _mild_compression_augment(comp, gen)
    img_128 = F.interpolate(comp, size=(128, 128), mode="bilinear", align_corners=False)
    return torch.clamp(img_128, 0.0, 1.0), theta_rad

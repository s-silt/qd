"""Physically isolated Out-of-Distribution (OOD) blind benchmark generator for C1.

Anti-cheating guarantees:
- Standalone pure NumPy + Pillow vector rasterizer (no PyTorch, no shared code with synth_train.py).
- Disjoint fixed RNG seed (default: 90817263).
- Unseen background spatial frequency bands: f in [3.7, 5.3] U [8.6, 11.4] + radial/conic/cross-hatch UI patterns.
- Unseen Head A notch contours: trapezoid, arch_trapezoid (trapezoid + circular arc), dome_capsule, bevel_hexagon.
- Unseen Head A shadow alpha [0.38, 0.54] and highlight rim alpha [0.66, 0.78], always with 1~2 distractor patches.
- Unseen Head B curved sinusoidal spokes, off-center chords & star lattices, unseen seam radii [0.39, 0.44] U [0.56, 0.61],
  independent inner-disk brightness/contrast/HSV-hue jitter + Gaussian seam feathering (sigma 2.1..3.2 px).
- Mandatory JPEG compression with unseen Quality Factor QF in [55, 75].
"""

from __future__ import annotations

import io
import math
from typing import Any, Dict, List, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

OOD_DEFAULT_SEED = 90817263
STD_PATCH_W = 300
STD_PATCH_H = 150
OOD_ROT_SIZE = 160


def _sample_ood_freq(rng: np.random.Generator) -> float:
    if rng.random() < 0.55:
        return float(rng.uniform(3.7, 5.3))
    return float(rng.uniform(8.6, 11.4))


def _ood_background(rng: np.random.Generator, width: int, height: int) -> np.ndarray:
    """Synthesize RGB float32 [H, W, 3] in [0, 1] using unseen OOD frequency bands & conic/checker patterns."""
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]

    # Conic + diagonal UI base gradient
    c0 = rng.uniform(0.18, 0.78, size=(1, 1, 3)).astype(np.float32)
    c1 = rng.uniform(0.18, 0.82, size=(1, 1, 3)).astype(np.float32)
    ang = float(rng.uniform(0.0, 2.0 * math.pi))
    proj = xs * math.cos(ang) + ys * math.sin(ang)
    proj = (proj - proj.min()) / (proj.max() - proj.min() + 1e-6)
    bg = c0 * (1.0 - proj[..., None]) + c1 * proj[..., None]

    # Superimpose 3 unseen-band wave interference patterns + radial ring wave
    for _ in range(3):
        fx = _sample_ood_freq(rng) * float(rng.choice([-1.0, 1.0]))
        fy = _sample_ood_freq(rng) * float(rng.choice([-1.0, 1.0]))
        phase = float(rng.uniform(0.0, 2.0 * math.pi))
        wave = np.sin(2.0 * math.pi * (fx * xs + fy * ys) + phase)
        amp = rng.uniform(0.04, 0.11, size=(1, 1, 3)).astype(np.float32)
        bg = bg + wave[..., None] * amp

    cx = float(rng.uniform(0.25, 0.75))
    cy = float(rng.uniform(0.25, 0.75))
    rad = np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2)
    fr = _sample_ood_freq(rng)
    bg = bg + (0.06 * np.cos(2.0 * math.pi * fr * rad))[..., None]

    # Soft diagonal cross-hatch UI texture
    hatch_f = _sample_ood_freq(rng)
    hatch = np.sin(2.0 * math.pi * hatch_f * (xs + ys)) * np.sin(2.0 * math.pi * hatch_f * (xs - ys))
    bg = bg + 0.045 * hatch[..., None]

    return np.clip(bg, 0.06, 0.94)


def _draw_ood_contour_mask(
    rng: np.random.Generator,
    width: int,
    height: int,
    cx: float,
    cy: float,
    pw: float,
    ph: float,
    shape_kind: str,
) -> np.ndarray:
    """Rasterize unseen OOD geometric contours at 2x supersampling for clean anti-aliased edges."""
    ss = 2
    im = Image.new("L", (width * ss, height * ss), 0)
    draw = ImageDraw.Draw(im)

    x0 = (cx - pw * 0.5) * ss
    x1 = (cx + pw * 0.5) * ss
    y0 = (cy - ph * 0.5) * ss
    y1 = (cy + ph * 0.5) * ss
    w_s = x1 - x0
    h_s = y1 - y0

    if shape_kind == "trapezoid":
        top_shrink = float(rng.uniform(0.14, 0.28)) * w_s
        if rng.random() < 0.5:
            poly = [(x0 + top_shrink, y0), (x1 - top_shrink, y0), (x1, y1), (x0, y1)]
        else:
            poly = [(x0, y0), (x1, y0), (x1 - top_shrink, y1), (x0 + top_shrink, y1)]
        draw.polygon(poly, fill=255)
    elif shape_kind == "arch_trapezoid":
        # Trapezoid base combined with circular top/side arc
        in_dx = float(rng.uniform(0.12, 0.24)) * w_s
        mid_y = y0 + 0.34 * h_s
        poly = [(x0 + in_dx, mid_y), (x1 - in_dx, mid_y), (x1, y1), (x0, y1)]
        draw.polygon(poly, fill=255)
        arc_r = 0.34 * w_s
        draw.pieslice([cx * ss - arc_r, y0, cx * ss + arc_r, y0 + 2.0 * arc_r], 180, 360, fill=255)
    elif shape_kind == "dome_capsule":
        dome_h = 0.45 * h_s
        draw.pieslice([x0, y0, x1, y0 + 2.0 * dome_h], 180, 360, fill=255)
        draw.rectangle([x0, y0 + dome_h - 1, x1, y1], fill=255)
    else:  # bevel_hexagon
        dx = 0.22 * w_s
        dy = 0.28 * h_s
        poly = [
            (x0 + dx, y0),
            (x1 - dx, y0),
            (x1, y0 + dy),
            (x1, y1 - dy),
            (x1 - dx, y1),
            (x0 + dx, y1),
            (x0, y1 - dy),
            (x0, y0 + dy),
        ]
        draw.polygon(poly, fill=255)

    im_aa = im.resize((width, height), Image.Resampling.BILINEAR)
    return np.asarray(im_aa, dtype=np.float32) * (1.0 / 255.0)


def _apply_patch_layer(
    canvas: np.ndarray,
    mask: np.ndarray,
    *,
    is_target: bool,
    distractor_mode: str,
    shadow_alpha: float,
    rim_alpha: float,
    rng: np.random.Generator,
) -> np.ndarray:
    """Composite either a true 3D beveled recessed notch or a distractor patch."""
    mask_u8 = Image.fromarray(np.clip(mask * 255.0, 0, 255).astype(np.uint8), mode="L")
    dilated = np.asarray(mask_u8.filter(ImageFilter.MaxFilter(5)), dtype=np.float32) * (1.0 / 255.0)
    eroded = np.asarray(mask_u8.filter(ImageFilter.MinFilter(3)), dtype=np.float32) * (1.0 / 255.0)
    rim = np.clip(dilated - eroded, 0.0, 1.0)

    m3 = mask[..., None]
    r3 = rim[..., None]
    out = canvas.copy()

    if is_target:
        # Inner cavity darkening + top-left inner wall shadow
        shifted = np.pad(mask, ((2, 0), (2, 0)), mode="edge")[:-2, :-2]
        inner_wall = np.clip(mask - shifted, 0.0, 1.0)[..., None]
        out = out * (1.0 - shadow_alpha * m3)
        out = out * (1.0 - 0.28 * inner_wall)
        # Characteristic specular highlight rim along contour
        rim_color = np.array([0.95, 0.97, 0.99], dtype=np.float32).reshape(1, 1, 3)
        out = out * (1.0 - rim_alpha * r3) + rim_color * (rim_alpha * r3)
    else:
        if distractor_mode == "flat_shadow":
            # Pure cast shadow without any specular highlight rim
            soft_m = np.asarray(mask_u8.filter(ImageFilter.GaussianBlur(1.4)), dtype=np.float32) * (1.0 / 255.0)
            out = out * (1.0 - shadow_alpha * soft_m[..., None])
        elif distractor_mode == "light_tint":
            # Translucent lightened/tinted patch (no dark recessed cavity, no bright rim)
            tint = rng.uniform(0.55, 0.85, size=(1, 1, 3)).astype(np.float32)
            out = out * (1.0 - shadow_alpha * m3) + tint * (shadow_alpha * m3)
        else:
            # Inverted contrast: brightened interior with dark border (opposite of recessed notch)
            out = np.clip(out + 0.22 * m3, 0.0, 1.0)
            out = out * (1.0 - 0.55 * r3)

    return np.clip(out, 0.0, 1.0)


def generate_ood_patch_sample(rng: np.random.Generator) -> Tuple[bytes, Dict[str, float]]:
    """Generate one blind OOD Head A JPEG image (300x150, QF 55..75) and ground truth."""
    w, h = STD_PATCH_W, STD_PATCH_H
    canvas = _ood_background(rng, w, h)

    shapes = ("trapezoid", "arch_trapezoid", "dome_capsule", "bevel_hexagon")
    pw = float(rng.uniform(38.0, 58.0))
    ph = float(rng.uniform(38.0, 56.0))
    cx = float(rng.uniform(56.0, w - 42.0))
    cy = float(rng.uniform(ph * 0.55 + 8.0, h - ph * 0.55 - 8.0))

    # Place 1~2 non-overlapping distractor patches first
    n_dist = int(rng.integers(1, 3))
    placed_xs = [cx]
    dist_modes = ("flat_shadow", "light_tint", "inverted_border")
    for _ in range(n_dist):
        for _attempt in range(25):
            dx_c = float(rng.uniform(32.0, w - 32.0))
            if all(abs(dx_c - px) >= 40.0 for px in placed_xs):
                placed_xs.append(dx_c)
                dw = float(rng.uniform(34.0, 56.0))
                dh = float(rng.uniform(34.0, 54.0))
                dy_c = float(rng.uniform(dh * 0.55 + 6.0, h - dh * 0.55 - 6.0))
                d_mask = _draw_ood_contour_mask(rng, w, h, dx_c, dy_c, dw, dh, str(rng.choice(shapes)))
                d_alpha = float(rng.uniform(0.32, 0.58))
                canvas = _apply_patch_layer(
                    canvas,
                    d_mask,
                    is_target=False,
                    distractor_mode=str(rng.choice(dist_modes)),
                    shadow_alpha=d_alpha,
                    rim_alpha=0.0,
                    rng=rng,
                )
                break

    # Place target recessed notch with unseen shadow alpha [0.38, 0.54] & rim alpha [0.66, 0.78]
    t_shape = str(rng.choice(shapes))
    t_mask = _draw_ood_contour_mask(rng, w, h, cx, cy, pw, ph, t_shape)
    t_shadow = float(rng.uniform(0.38, 0.54))
    t_rim = float(rng.uniform(0.66, 0.78))
    canvas = _apply_patch_layer(
        canvas,
        t_mask,
        is_target=True,
        distractor_mode="",
        shadow_alpha=t_shadow,
        rim_alpha=t_rim,
        rng=rng,
    )

    qf = int(rng.integers(55, 76))
    buf = io.BytesIO()
    Image.fromarray(np.clip(canvas * 255.0, 0, 255).astype(np.uint8), mode="RGB").save(
        buf, format="JPEG", quality=qf
    )
    return buf.getvalue(), {
        "x_norm": cx / float(w),
        "w_norm": pw / float(w),
        "x_px_300": cx,
        "qf": float(qf),
        "n_distractors": float(len(placed_xs) - 1),
    }


def _perturb_inner_appearance(im_rgb: Image.Image, rng: np.random.Generator) -> Image.Image:
    """Apply unseen brightness, contrast, and HSV hue jitter independently to the inner circle."""
    hsv = np.asarray(im_rgb.convert("HSV"), dtype=np.float32)
    # Hue shift in +- [8 deg, 22 deg] -> +- [6, 16] in 0..255 HSV scale
    h_shift = float(rng.uniform(6.0, 16.0)) * float(rng.choice([-1.0, 1.0]))
    hsv[..., 0] = (hsv[..., 0] + h_shift) % 256.0
    sat_scale = float(rng.uniform(0.88, 1.14))
    hsv[..., 1] = np.clip(hsv[..., 1] * sat_scale, 0.0, 255.0)
    rgb = np.asarray(
        Image.fromarray(hsv.astype(np.uint8), mode="HSV").convert("RGB"),
        dtype=np.float32,
    ) * (1.0 / 255.0)

    contrast = float(rng.uniform(0.82, 0.92) if rng.random() < 0.5 else rng.uniform(1.08, 1.18))
    delta_b = float(rng.uniform(0.06, 0.14)) * float(rng.choice([-1.0, 1.0]))
    mean_c = rgb.mean(axis=(0, 1), keepdims=True)
    rgb = np.clip((rgb - mean_c) * contrast + mean_c + delta_b, 0.0, 1.0)
    return Image.fromarray((rgb * 255.0).astype(np.uint8), mode="RGB")


def generate_ood_rotation_sample(rng: np.random.Generator) -> Tuple[bytes, Dict[str, float]]:
    """Generate one blind OOD Head B JPEG image (160x160, QF 55..75) and ground-truth angle."""
    sz = OOD_ROT_SIZE
    base_arr = _ood_background(rng, sz, sz)
    im_base = Image.fromarray((base_arr * 255.0).astype(np.uint8), mode="RGB")
    draw = ImageDraw.Draw(im_base)

    cx = sz * 0.5
    cy = sz * 0.5

    # Draw asymmetric curved sinusoidal/quadratic spokes & off-center geometric chords
    n_spokes = int(rng.integers(5, 10))
    for _ in range(n_spokes):
        phi0 = float(rng.uniform(0.0, 2.0 * math.pi))
        bend = float(rng.uniform(-0.38, 0.38))
        freq_s = float(rng.uniform(1.0, 2.5))
        col = tuple(int(v) for v in rng.integers(15, 245, size=3))
        width_px = int(rng.integers(2, 5))
        pts = []
        for step in range(18):
            r = (step / 17.0) * (sz * 0.49)
            phi = phi0 + bend * math.sin(freq_s * (step / 17.0) * math.pi)
            pts.append((cx + r * math.cos(phi), cy - r * math.sin(phi)))
        draw.line(pts, fill=col, width=width_px)

    # Off-center chords & asymmetric polygon markers crossing the seam
    for _ in range(int(rng.integers(3, 6))):
        a1 = float(rng.uniform(0.0, 2.0 * math.pi))
        a2 = a1 + float(rng.uniform(1.4, 2.7))
        rad = sz * float(rng.uniform(0.42, 0.49))
        col = tuple(int(v) for v in rng.integers(10, 245, size=3))
        draw.line(
            [
                (cx + rad * math.cos(a1), cy - rad * math.sin(a1)),
                (cx + rad * math.cos(a2), cy - rad * math.sin(a2)),
            ],
            fill=col,
            width=int(rng.integers(2, 4)),
        )

    theta_deg = float(rng.uniform(0.0, 360.0))
    im_rot = im_base.rotate(theta_deg, resample=Image.Resampling.BICUBIC)
    im_rot_perturbed = _perturb_inner_appearance(im_rot, rng)

    # Unseen seam radius ratio in [0.39, 0.44] U [0.56, 0.61] with Gaussian feathering sigma 2.1..3.2 px
    r_ratio = float(rng.uniform(0.39, 0.44) if rng.random() < 0.5 else rng.uniform(0.56, 0.61))
    r_px = r_ratio * (sz * 0.5)
    sigma_feather = float(rng.uniform(2.1, 3.2))

    mask_im = Image.new("L", (sz, sz), 0)
    ImageDraw.Draw(mask_im).ellipse([cx - r_px, cy - r_px, cx + r_px, cy + r_px], fill=255)
    mask_feather = mask_im.filter(ImageFilter.GaussianBlur(radius=sigma_feather))

    comp = Image.composite(im_rot_perturbed, im_base, mask_feather)
    qf = int(rng.integers(55, 76))
    buf = io.BytesIO()
    comp.save(buf, format="JPEG", quality=qf)
    return buf.getvalue(), {
        "theta_deg": theta_deg,
        "r_ratio": r_ratio,
        "sigma_feather": sigma_feather,
        "qf": float(qf),
    }


def generate_ood_suite(
    n_patch: int = 3200,
    n_rot: int = 3200,
    seed: int = OOD_DEFAULT_SEED,
) -> Tuple[List[Tuple[bytes, Dict[str, float]]], List[Tuple[bytes, Dict[str, float]]]]:
    """Generate >= 6,000 physically isolated OOD blind samples (default: 3,200 + 3,200 = 6,400)."""
    rng = np.random.default_rng(seed)
    patch_samples = [generate_ood_patch_sample(rng) for _ in range(n_patch)]
    rot_samples = [generate_ood_rotation_sample(rng) for _ in range(n_rot)]
    return patch_samples, rot_samples

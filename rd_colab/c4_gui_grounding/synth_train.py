"""Batched GPU multi-theme page, dynamic profile/action/signed controls, and modal compositor."""

import argparse
import time
from dataclasses import dataclass

import numpy as np

from train_art import HEIGHTS, PALETTES, PANEL_VARIANTS, SQ_VARIANTS, WIDE_VARIANTS, build_atlas

TRAIN_SEED = 20261240


@dataclass
class SceneBatch:
    page_id: np.ndarray
    prof_sq_id: np.ndarray
    prof_box: np.ndarray
    act_is_sq: np.ndarray
    act_id: np.ndarray
    act_box: np.ndarray
    sec_is_sq: np.ndarray
    sec_id: np.ndarray
    sec_box: np.ndarray
    panel_id: np.ndarray
    panel_box: np.ndarray
    dis_is_sq: np.ndarray
    dis_id: np.ndarray
    dis_box: np.ndarray
    warp: np.ndarray
    color: np.ndarray       # [B, 7]: r_gain, g_gain, b_gain, grad, quant_levels, backdrop_alpha, backdrop_darkness
    classes: np.ndarray     # [B, 3], -1 marks padding
    boxes: np.ndarray       # [B, 3, 4], post-warp normalized [cx, cy, w, h]


def _overlaps(box_a, box_b, pad=0.02):
    return (
        (np.abs(box_a[:, 0] - box_b[:, 0]) < (box_a[:, 2] + box_b[:, 2]) * 0.5 + pad)
        & (np.abs(box_a[:, 1] - box_b[:, 1]) < (box_a[:, 3] + box_b[:, 3]) * 0.5 + pad)
    )


def sample_scenes(rng, start, count, tab_meta):
    n_pal = len(PALETTES)
    sq_empty = n_pal * 6 * SQ_VARIANTS
    wide_empty = n_pal * 5 * WIDE_VARIANTS
    panel_empty = n_pal * 4 * PANEL_VARIANTS

    def uniform(low, high):
        return rng.uniform(low, high, count)

    def sq_id(theme_arr, kind_arr):
        return (theme_arr * 6 + kind_arr) * SQ_VARIANTS + rng.integers(SQ_VARIANTS, size=count)

    def wide_id(theme_arr, kind_arr):
        return (theme_arr * 5 + kind_arr) * WIDE_VARIANTS + rng.integers(WIDE_VARIANTS, size=count)

    phase = (np.arange(start, start + count) * 17 + 5) % 40
    modal = phase < 20  # 50% modal, 50% modal-free

    theme = rng.integers(n_pal, size=count)
    aspect = rng.integers(len(HEIGHTS), size=count)
    page = rng.integers(4, size=count)  # Completely independent of foreground class!
    h = np.asarray(HEIGHTS, dtype=np.float64)[aspect]
    page_id = (theme * len(HEIGHTS) + aspect) * 4 + page

    n_tabs = tab_meta[page_id, 0]
    bar_rel_h = tab_meta[page_id, 1]
    slot_idx = tab_meta[page_id, 2]

    # 1. Dynamic NAV_PROFILE_TAB placement (74% bottom tab slot, 26% header/rail avatar)
    is_rail = rng.random(count) < 0.26
    tab_cx = (slot_idx + 0.5) / n_tabs + uniform(-0.008, 0.008)
    tab_cy = 1.0 - bar_rel_h * 0.50 + uniform(-0.005, 0.005)
    tab_w = np.clip(0.88 / n_tabs * uniform(0.86, 1.08), 0.13, 0.24)
    tab_h = np.clip(bar_rel_h * uniform(0.76, 0.96), 0.052, 0.108)

    rail_mode = rng.integers(3, size=count)
    rail_cx = np.where(rail_mode == 1, uniform(0.845, 0.920), uniform(0.080, 0.150))
    rail_cy = np.where(rail_mode == 2, uniform(0.135, 0.245), uniform(0.068, 0.122))
    rail_w = uniform(44, 64) / 360.0
    rail_h = uniform(48, 70) / h

    prof_box = np.column_stack(
        (
            np.where(is_rail, rail_cx, tab_cx),
            np.where(is_rail, rail_cy, tab_cy),
            np.where(is_rail, rail_w, tab_w),
            np.where(is_rail, rail_h, tab_h),
        )
    )
    prof_sq_id = sq_id(theme, np.where(is_rail, 2, 1))

    # 2. Independent CHECKIN_TRIGGER (cls 2) and SIGNED_BADGE (cls 3) placement across full content area!
    # Normal page mix: 44% CHECKIN_TRIGGER, 34% SIGNED_BADGE, 12% BOTH (non-overlapping), 10% pure feed/profile
    norm_roll = phase % 20
    has_checkin = norm_roll < 9        # 9/20 = 45%
    has_signed = (norm_roll >= 9) & (norm_roll < 16)  # 7/20 = 35%
    has_both = (norm_roll >= 16) & (norm_roll < 18)   # 2/20 = 10%
    want_c = has_checkin | has_both
    want_s = has_signed | has_both

    # CHECKIN_TRIGGER sub-types:
    # 0: named capsule (20%), 1: generalized capsule without '签到' (36%), 2: bubble (22%), 3: calendar cell (22%)
    # -> 80% of CHECKIN_TRIGGER samples do NOT contain '签到'!
    c_sub = rng.choice(4, size=count, p=(0.20, 0.36, 0.22, 0.22))
    c_is_sq = c_sub >= 2
    c_cx = np.where(
        c_sub == 2,
        np.where(rng.random(count) < 0.65, uniform(0.72, 0.89), uniform(0.12, 0.88)),
        np.where(c_sub == 3, uniform(0.13, 0.87), uniform(0.28, 0.72)),
    )
    c_cy = np.where(c_both := has_both, uniform(0.24, 0.48), uniform(0.22, 0.78))
    c_w = np.where(c_is_sq, uniform(48, 70) / 360.0, uniform(116, 198) / 360.0)
    c_h = np.where(c_is_sq, uniform(48, 70) / h, uniform(38, 56) / h)
    c_box = np.column_stack((c_cx, c_cy, c_w, c_h))
    c_theme = np.where(rng.random(count) < 0.75, theme, rng.integers(n_pal, size=count))
    c_id = np.where(
        ~want_c,
        np.where(c_is_sq, sq_empty, wide_empty),
        np.where(
            c_is_sq,
            sq_id(c_theme, np.where(c_sub == 2, 3, 4)),
            wide_id(c_theme, np.where(c_sub == 0, 2, 3)),
        ),
    )

    # SIGNED_BADGE sub-types: 64% disabled capsule with `✓`, 36% completed stamp/cell with `✓`
    s_is_sq = rng.random(count) < 0.36
    s_cx = np.where(s_is_sq, uniform(0.14, 0.86), uniform(0.28, 0.72))
    s_cy = np.where(c_both, uniform(0.56, 0.79), uniform(0.22, 0.78))
    s_w = np.where(s_is_sq, uniform(48, 70) / 360.0, uniform(116, 196) / 360.0)
    s_h = np.where(s_is_sq, uniform(48, 70) / h, uniform(38, 56) / h)
    s_box = np.column_stack((s_cx, s_cy, s_w, s_h))
    s_id = np.where(
        ~want_s,
        np.where(s_is_sq, sq_empty, wide_empty),
        np.where(s_is_sq, sq_id(theme, 5), wide_id(theme, 4)),
    )

    # Ensure zero overlap with profile box
    for bx in (c_box, s_box):
        ov = _overlaps(bx, prof_box, pad=0.025)
        bx[ov, 1] = np.clip(bx[ov, 1] + 0.22, 0.24, 0.76)

    # 3. Modal overlay & MODAL_DISMISS (cls 0):
    # m_sub in 0..19: 0..4 bottom `×` (25%), 5..10 top-right `×` (30%) -> 55% pure textless `×` (>= 40%!)
    #                11..15 splash skip pill (25%), 16..19 dialog secondary dismiss (20%)
    m_sub = phase % 20
    m_bottom = m_sub < 5
    m_topright = (m_sub >= 5) & (m_sub < 11)
    m_splash = (m_sub >= 11) & (m_sub < 16)
    m_dialog = m_sub >= 16

    px, py = uniform(0.46, 0.54), uniform(0.43, 0.52)
    pw = uniform(0.65, 0.87)
    ph = np.where(m_dialog, uniform(0.26, 0.40), uniform(0.32, 0.50))
    panel_box = np.column_stack((px, py, pw, ph))
    panel_box[m_splash] = [0.5, 0.5, 1.12, 1.12]
    panel_theme = rng.integers(n_pal, size=count)
    dialog_dual = m_dialog & (rng.random(count) < 0.36)
    panel_kind = np.where(m_splash, 2, np.where(dialog_dual, 3, np.where(m_dialog, 1, 0)))
    panel_id = (panel_theme * 4 + panel_kind) * PANEL_VARIANTS + rng.integers(PANEL_VARIANTS, size=count)
    panel_id = np.where(modal, panel_id, panel_empty)

    dis_is_sq = m_bottom | m_topright
    diam = uniform(25, 45)
    dw = np.where(m_dialog, uniform(82, 124), np.where(m_splash, uniform(62, 114), diam))
    dh = np.where(m_dialog, uniform(25, 36), np.where(m_splash, uniform(25, 39), diam))

    splash_bottom = m_splash & (rng.random(count) < 0.18)
    splash_left = m_splash & (~splash_bottom) & (rng.random(count) < 0.16)
    tr_roll = rng.random(count)
    tr_above = m_topright & (tr_roll < 0.34)
    tr_straddle = m_topright & (tr_roll >= 0.34) & (tr_roll < 0.62)
    tr_inside = m_topright & (tr_roll >= 0.62)
    dx = np.where(
        m_bottom,
        px + uniform(-0.015, 0.015),
        np.where(
            m_dialog,
            np.where(dialog_dual, px - pw * uniform(0.19, 0.25), px + uniform(-0.015, 0.015)),
            np.where(
                m_splash,
                np.where(
                    splash_left,
                    (uniform(12, 26) + dw * 0.5) / 360.0,
                    1.0 - (uniform(10, 26) + dw * 0.5) / 360.0,
                ),
                np.where(
                    tr_straddle,
                    px + pw * 0.5 - uniform(-4, 8) / 360.0,
                    np.where(
                        tr_above,
                        px + pw * 0.5 - uniform(6, 24) / 360.0,
                        px + pw * 0.5 - uniform(15, 28) / 360.0,
                    ),
                ),
            ),
        ),
    )
    dy = np.where(
        m_bottom,
        py + ph * 0.5 + (uniform(6, 30) + dh * 0.5) / h,
        np.where(
            m_dialog,
            np.where(dialog_dual, py + ph * uniform(0.27, 0.35), py + ph * uniform(0.28, 0.38)),
            np.where(
                splash_bottom,
                1.0 - (uniform(22, 58) + dh * 0.5) / h,
                np.where(
                    m_splash,
                    (uniform(18, 56) + dh * 0.5) / h,
                    np.where(
                        tr_above,
                        py - ph * 0.5 - (uniform(7, 26) + dh * 0.5) / h,
                        np.where(
                            tr_straddle,
                            py - ph * 0.5 + uniform(-6, 9) / h,
                            py - ph * 0.5 + uniform(14, 28) / h,
                        ),
                    ),
                ),
            ),
        ),
    )
    dis_box = np.column_stack((np.clip(dx, 0.06, 0.94), np.clip(dy, 0.04, 0.95), dw / 360.0, dh / h))
    # Choose context-appropriate `×` variants so bare `×` and stem-`×` always have realistic contrast
    v_inside = rng.choice((0, 1, 2, 3, 4, 5, 6, 7, 8, 8, 10), size=count)
    v_bottom = rng.choice((0, 1, 2, 3, 4, 5, 6, 7, 9, 11, 11), size=count)
    v_outside_tr = rng.choice((0, 1, 2, 3, 4, 5, 6, 7, 9), size=count)
    sq_var = np.where(tr_inside, v_inside, np.where(m_bottom, v_bottom, v_outside_tr))
    dis_sq_choice = (panel_theme * 6 + 0) * SQ_VARIANTS + sq_var
    dis_id = np.where(
        ~modal,
        np.where(dis_is_sq, sq_empty, wide_empty),
        np.where(
            dis_is_sq,
            dis_sq_choice,
            wide_id(panel_theme, np.where(m_splash, 0, 1)),
        ),
    )

    warp = np.column_stack(
        (uniform(0.955, 1.045), uniform(0.955, 1.045), uniform(-0.012, 0.012), uniform(-0.012, 0.012))
    )
    # Disjoint from OOD [0.42..0.54] and [0.74..0.84], bracketing all ranges cleanly!
    alpha_band = rng.integers(3, size=count)
    alpha = np.where(
        alpha_band == 0,
        uniform(0.16, 0.40),
        np.where(alpha_band == 1, uniform(0.56, 0.72), uniform(0.85, 0.92)),
    )
    color = np.column_stack(
        (
            rng.uniform(0.82, 1.16, (count, 3)),
            uniform(-0.18, 0.18),
            rng.choice((48, 64, 96, 160, 255), count),
            np.where(modal, alpha, 0.0),
            rng.uniform(0.04, 0.16, count),  # non-zero dark backdrop RGB floor (realistic charcoal dimmer)
        )
    )

    # Assemble up to 3 ground-truth targets per frame:
    # Modal frames -> ONLY [MODAL_DISMISS, -1, -1]
    # Normal frames -> [NAV_PROFILE_TAB, CHECKIN_TRIGGER or -1, SIGNED_BADGE or -1]
    cls0 = np.where(modal, 0, 1)
    cls1 = np.where((~modal) & want_c, 2, -1)
    cls2 = np.where((~modal) & want_s, 3, -1)
    classes = np.column_stack((cls0, cls1, cls2))

    box0 = np.where(modal[:, None], dis_box, prof_box)
    raw_boxes = np.stack((box0, c_box, s_box), axis=1)
    center = (raw_boxes[:, :, :2] - 0.5) * warp[:, None, :2] + 0.5 + warp[:, None, 2:]
    half = raw_boxes[:, :, 2:] * warp[:, None, :2] * 0.5
    low, high = np.clip(center - half, 0.0, 1.0), np.clip(center + half, 0.0, 1.0)
    boxes = np.concatenate(((low + high) * 0.5, high - low), axis=-1)
    boxes[classes < 0] = 0.0

    return SceneBatch(
        page_id=page_id.astype(np.int64),
        prof_sq_id=prof_sq_id.astype(np.int64),
        prof_box=prof_box.astype(np.float32),
        act_is_sq=c_is_sq,
        act_id=c_id.astype(np.int64),
        act_box=c_box.astype(np.float32),
        sec_is_sq=s_is_sq,
        sec_id=s_id.astype(np.int64),
        sec_box=s_box.astype(np.float32),
        panel_id=panel_id.astype(np.int64),
        panel_box=panel_box.astype(np.float32),
        dis_is_sq=dis_is_sq,
        dis_id=dis_id.astype(np.int64),
        dis_box=dis_box.astype(np.float32),
        warp=warp.astype(np.float32),
        color=color.astype(np.float32),
        classes=classes.astype(np.int64),
        boxes=boxes.astype(np.float32),
    )


class BatchGenerator:
    def __init__(self, device="cuda", seed=TRAIN_SEED):
        import torch

        self.torch = torch
        self.device = torch.device(device)
        self.dtype = torch.float16 if self.device.type == "cuda" else torch.float32
        self.rng = np.random.default_rng(seed)
        self.count = 0
        self.coverage = dict(modal=0, textless_cross=0, checkin=0, checkin_without_named_text=0)
        pages, self.tab_meta, sq_sprites, wide_sprites, panels = build_atlas()
        self.sq_empty = len(sq_sprites) - 1
        self.wide_empty = len(wide_sprites) - 1

        def texture(array):
            return (
                torch.from_numpy(array)
                .to(device=self.device, dtype=self.dtype)
                .permute(0, 3, 1, 2)
                .contiguous()
                .div_(255)
            )

        self.pages, self.sq_sprites, self.wide_sprites, self.panels = map(
            texture, (pages, sq_sprites, wide_sprites, panels)
        )
        noise = self.rng.uniform(-0.009, 0.009, (32, 1, 32, 18)).astype(np.float32)
        self.noise = self._tensor(noise).repeat_interleave(8, dim=2).repeat_interleave(8, dim=3)
        self.x = ((torch.arange(144, device=self.device, dtype=self.dtype) + 0.5) / 144).view(1, 1, 144)
        self.y = ((torch.arange(256, device=self.device, dtype=self.dtype) + 0.5) / 256).view(1, 256, 1)

    def _tensor(self, a, dtype=None):
        return self.torch.as_tensor(a).to(device=self.device, dtype=dtype or self.dtype, non_blocking=True)

    def _sample(self, bank, indices, u, v):
        torch = self.torch
        grid = torch.stack(torch.broadcast_tensors(2 * u - 1, 2 * v - 1), dim=-1)
        return torch.nn.functional.grid_sample(
            bank.index_select(0, indices), grid, mode="bilinear", padding_mode="zeros", align_corners=False
        )

    def _over(self, img, bank, indices, box, u, v):
        x, y, w, h = self._tensor(box)[:, :, None, None].unbind(1)
        rgba = self._sample(bank, indices, (u - x) / w + 0.5, (v - y) / h + 0.5)
        return img * (1 - rgba[:, 3:4]) + rgba[:, :3]

    def _over_mixed(self, img, is_sq, raw_id, box, u, v):
        sq_idx = np.where(is_sq, raw_id, self.sq_empty)
        wide_idx = np.where(~is_sq, raw_id, self.wide_empty)
        if np.any(sq_idx != self.sq_empty):
            img = self._over(img, self.sq_sprites, self._tensor(sq_idx, self.torch.long), box, u, v)
        if np.any(wide_idx != self.wide_empty):
            img = self._over(img, self.wide_sprites, self._tensor(wide_idx, self.torch.long), box, u, v)
        return img

    def generate(self, batch_size):
        torch = self.torch
        scene = sample_scenes(self.rng, self.count, batch_size, self.tab_meta)
        self.count += batch_size

        modals = scene.classes[:, 0] == 0
        triggers = scene.classes[:, 1] == 2
        self.coverage["modal"] += int(modals.sum())
        self.coverage["textless_cross"] += int((modals & scene.dis_is_sq).sum())
        self.coverage["checkin"] += int(triggers.sum())
        named_capsule = (~scene.act_is_sq) & ((scene.act_id // WIDE_VARIANTS) % 5 == 2)
        self.coverage["checkin_without_named_text"] += int((triggers & (~named_capsule)).sum())

        sx, sy, tx, ty = self._tensor(scene.warp)[:, :, None, None].unbind(1)
        u, v = (self.x - 0.5 - tx) / sx + 0.5, (self.y - 0.5 - ty) / sy + 0.5

        img = self._sample(
            self.pages,
            self._tensor(scene.page_id, torch.long),
            u.clamp(0.5 / 144, 1 - 0.5 / 144),
            v.clamp(0.5 / 256, 1 - 0.5 / 256),
        )
        # Render underlying profile + checkin + signed controls even beneath modals so modal occlusion is learned!
        img = self._over(img, self.sq_sprites, self._tensor(scene.prof_sq_id, torch.long), scene.prof_box, u, v)
        img = self._over_mixed(img, scene.act_is_sq, scene.act_id, scene.act_box, u, v)
        img = self._over_mixed(img, scene.sec_is_sq, scene.sec_id, scene.sec_box, u, v)

        color = self._tensor(scene.color)[:, :, None, None]
        # Realistic semi-transparent modal backdrop blend toward charcoal dimmer color[:, 6:7]
        alpha = color[:, 5:6]
        dim_bg = color[:, 6:7]
        img = img * (1 - alpha) + dim_bg * alpha

        img = self._over(img, self.panels, self._tensor(scene.panel_id, torch.long), scene.panel_box, u, v)
        img = self._over_mixed(img, scene.dis_is_sq, scene.dis_id, scene.dis_box, u, v)

        # Mild channel permutation on 18% of training frames forces geometry+contrast learning over raw RGB memorization
        if self.rng.random() < 0.18:
            perm = self._tensor(self.rng.permutation(3), torch.long)
            img = img.index_select(1, perm)

        img = img * color[:, :3] * (1 + color[:, 3:4] * (self.y[:, None] - 0.5)) + self.noise.index_select(
            0, self._tensor(self.rng.integers(32, size=batch_size), torch.long)
        )
        levels = color[:, 4:5]
        img = (img.clamp_(0, 1) * levels).round_().div_(levels)
        return (
            img.float(),
            self._tensor(scene.classes, torch.long),
            self._tensor(scene.boxes, torch.float32),
        )


def benchmark(frames, batch_size):
    import torch

    start = time.perf_counter()
    generator = BatchGenerator()
    for offset in range(0, frames, batch_size):
        generator.generate(min(batch_size, frames - offset))
    torch.cuda.synchronize()
    elapsed = time.perf_counter() - start
    return {
        "frames": frames,
        "seconds_including_atlas": elapsed,
        "frames_per_second": frames / elapsed,
        "within_240_seconds": elapsed <= 240,
        "gpu": torch.cuda.get_device_name(),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Time actual GPU synthesis, including atlas construction.")
    parser.add_argument("--benchmark-frames", type=int, default=80000)
    parser.add_argument("--batch-size", type=int, default=128)
    args = parser.parse_args()
    print(benchmark(args.benchmark_frames, args.batch_size))

"""Dual-head lightweight geometric vision registration network (C1).

Head A (patch_input: 1 x 3 x 96 x 192):
  Predicts [x_norm, w_norm, conf] for target beveled notch patch under 1~2 distractor patches.
Head B (rot_input: 1 x 3 x 128 x 128):
  Predicts vector [sin(theta), cos(theta)] for concentric inner-disk relative rotation using
  polar bilinear sampling, causal inward/outward radial extrapolation, and gather-free
  Fourier (Wiener-Khinchin) circular cross-correlation across 8 straddling seam radii.

Total parameters: ~125K (< 800K guardrail). Sub-2ms ORT CPU single-thread execution.
"""

from __future__ import annotations

import math
from typing import Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F


class ConvBNReLU(nn.Module):
    def __init__(
        self,
        in_ch: int,
        out_ch: int,
        kernel_size: int | Tuple[int, int] = 3,
        stride: int | Tuple[int, int] = 1,
        padding: int | Tuple[int, int] = 1,
        groups: int = 1,
    ) -> None:
        super().__init__()
        self.conv = nn.Conv2d(
            in_ch,
            out_ch,
            kernel_size=kernel_size,
            stride=stride,
            padding=padding,
            groups=groups,
            bias=False,
        )
        self.bn = nn.BatchNorm2d(out_ch)
        self.act = nn.ReLU(inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.act(self.bn(self.conv(x)))


class DWSepBlock(nn.Module):
    """Depthwise-separable 2D convolution block with optional residual skip."""

    def __init__(
        self,
        in_ch: int,
        out_ch: int,
        stride: int | Tuple[int, int] = 1,
    ) -> None:
        super().__init__()
        self.dw = ConvBNReLU(in_ch, in_ch, kernel_size=3, stride=stride, padding=1, groups=in_ch)
        self.pw = nn.Sequential(
            nn.Conv2d(in_ch, out_ch, kernel_size=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
        )
        self.use_res = stride in (1, (1, 1)) and in_ch == out_ch

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        y = self.pw(self.dw(x))
        return x + y if self.use_res else y


class HorizontalContextBlock(nn.Module):
    """1D depthwise-separable context along horizontal axis (H=1, W=48)."""

    def __init__(self, channels: int, dilation: int = 1) -> None:
        super().__init__()
        pad = 2 * dilation
        self.dw = nn.Conv2d(
            channels,
            channels,
            kernel_size=(1, 5),
            padding=(0, pad),
            dilation=(1, dilation),
            groups=channels,
            bias=False,
        )
        self.bn1 = nn.BatchNorm2d(channels)
        self.pw = nn.Conv2d(channels, channels, kernel_size=1, bias=False)
        self.bn2 = nn.BatchNorm2d(channels)
        self.act = nn.ReLU(inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        y = self.act(self.bn1(self.dw(x)))
        y = self.bn2(self.pw(y))
        return self.act(x + y)


class PatchOffsetBranch(nn.Module):
    """Head A: 1 x 3 x 96 x 192 -> [x_norm, w_norm, conf]."""

    NUM_BINS = 48

    def __init__(self) -> None:
        super().__init__()
        self.stem = ConvBNReLU(3, 16, kernel_size=3, stride=2, padding=1)          # 48 x 96
        self.stage1 = nn.Sequential(
            DWSepBlock(16, 32, stride=2),                                           # 24 x 48
            DWSepBlock(32, 32, stride=1),
        )
        self.stage2 = nn.Sequential(
            DWSepBlock(32, 48, stride=(2, 1)),                                      # 12 x 48
            DWSepBlock(48, 48, stride=1),
        )
        self.stage3 = DWSepBlock(48, 64, stride=(2, 1))                             # 6 x 48
        self.stage4 = DWSepBlock(64, 64, stride=(2, 1))                             # 3 x 48

        self.vert_fuse = ConvBNReLU(128, 64, kernel_size=1, stride=1, padding=0)    # 1 x 48
        self.global_cmp = ConvBNReLU(192, 64, kernel_size=1, stride=1, padding=0)
        self.hctx1 = HorizontalContextBlock(64, dilation=1)
        self.hctx2 = HorizontalContextBlock(64, dilation=3)
        self.hctx3 = HorizontalContextBlock(64, dilation=6)

        self.col_head = nn.Conv2d(64, 3, kernel_size=1, bias=True)
        self.conf_head = nn.Sequential(
            nn.Linear(128, 32),
            nn.ReLU(inplace=True),
            nn.Linear(32, 1),
        )

        centers = (torch.arange(self.NUM_BINS, dtype=torch.float32) + 0.5) / float(self.NUM_BINS)
        self.register_buffer("bin_centers", centers.view(1, self.NUM_BINS))
        self.register_buffer("ones_w", torch.ones((1, 1, 1, self.NUM_BINS), dtype=torch.float32))

    def forward_with_logits(self, x: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor]:
        f = self.stem(x)
        f = self.stage1(f)
        f = self.stage2(f)
        f = self.stage3(f)
        f = self.stage4(f)  # [B, 64, 3, 48]

        f_max = F.max_pool2d(f, kernel_size=(3, 1))
        f_avg = F.avg_pool2d(f, kernel_size=(3, 1))
        h = self.vert_fuse(torch.cat([f_max, f_avg], dim=1))  # [B, 64, 1, 48]

        # Multiply by constant ones_w instead of .expand(-1, ...) to avoid Shape/ConstantOfShape ops
        g_mean = h.mean(dim=3, keepdim=True) * self.ones_w
        g_max = h.amax(dim=3, keepdim=True) * self.ones_w
        h = self.global_cmp(torch.cat([h, g_mean, g_max], dim=1))
        h = self.hctx1(h)
        h = self.hctx2(h)
        h = self.hctx3(h)  # [B, 64, 1, 48]

        raw = self.col_head(h).squeeze(2)  # [B, 3, 48]
        col_logits = raw[:, 0, :]
        delta = torch.tanh(raw[:, 1, :]) * (1.25 / float(self.NUM_BINS))
        widths = 0.04 + 0.46 * torch.sigmoid(raw[:, 2, :])

        probs = F.softmax(col_logits, dim=1)
        x_norm = torch.clamp((probs * (self.bin_centers + delta)).sum(dim=1, keepdim=True), 0.0, 1.0)
        w_norm = (probs * widths).sum(dim=1, keepdim=True)

        h_pool = torch.cat([h.amax(dim=3).reshape(x.shape[0], 64), h.mean(dim=3).reshape(x.shape[0], 64)], dim=1)
        conf = torch.sigmoid(self.conf_head(h_pool))
        return torch.cat([x_norm, w_norm, conf], dim=1), col_logits

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out, _ = self.forward_with_logits(x)
        return out


class CausalRadialBlock(nn.Module):
    """Causal 2D depthwise-separable block on polar [B, C, R, Phi]:
    direction='outward' only reads <= r (inner disk side),
    direction='inward' only reads >= r (outer ring side),
    extrapolating oblique/curved spokes to the seam without cross-seam blur bleed.
    """

    def __init__(self, in_ch: int, out_ch: int, direction: str) -> None:
        super().__init__()
        assert direction in ("outward", "inward")
        self.direction = direction
        self.dw = nn.Conv2d(in_ch, in_ch, kernel_size=(3, 3), padding=0, groups=in_ch, bias=False)
        self.bn1 = nn.BatchNorm2d(in_ch)
        self.pw = nn.Conv2d(in_ch, out_ch, kernel_size=1, bias=False)
        self.bn2 = nn.BatchNorm2d(out_ch)
        self.act = nn.ReLU(inplace=True)
        self.use_res = in_ch == out_ch

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x_phi = torch.cat([x[:, :, :, -1:], x, x[:, :, :, :1]], dim=3)
        if self.direction == "outward":
            x_pad = torch.cat([x_phi[:, :, :1, :], x_phi[:, :, :1, :], x_phi], dim=2)
        else:
            x_pad = torch.cat([x_phi, x_phi[:, :, -1:, :], x_phi[:, :, -1:, :]], dim=2)
        y = self.act(self.bn1(self.dw(x_pad)))
        y = self.act(self.bn2(self.pw(y)))
        return x + y if self.use_res else y


class CircularConv1dAs2d(nn.Module):
    """Dilated circular 1D conv implemented via 2D [B, C, 1, Phi] for full-360 receptive field."""

    def __init__(self, in_ch: int, out_ch: int, kernel_phi: int = 5, dilation: int = 1) -> None:
        super().__init__()
        self.pad = (kernel_phi // 2) * dilation
        self.conv = nn.Conv2d(
            in_ch,
            out_ch,
            kernel_size=(1, kernel_phi),
            dilation=(1, dilation),
            padding=0,
            bias=False,
        )
        self.bn = nn.BatchNorm2d(out_ch)
        self.act = nn.ReLU(inplace=True)
        self.use_res = in_ch == out_ch

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        p = self.pad
        x_pad = torch.cat([x[:, :, :, -p:], x, x[:, :, :, :p]], dim=3)
        y = self.act(self.bn(self.conv(x_pad)))
        return x + y if self.use_res else y


class ConcentricAngleBranch(nn.Module):
    """Head B: 1 x 3 x 128 x 128 -> [sin(theta), cos(theta)]."""

    IMG_SIZE = 128
    N_RADII = 28
    N_PHI = 96
    N_HARMONICS = 32
    GROUPS = 4
    GROUP_CH = 11
    FEAT_CH = GROUPS * GROUP_CH  # 44
    # 9 dense seam candidates in 0..27 spanning r_ratio in [0.31, 0.72]
    SEAM_CENTERS = (5, 7, 9, 11, 13, 15, 17, 19, 21)

    def __init__(self) -> None:
        super().__init__()
        idx00, idx01, idx10, idx11, w00, w01, w10, w11 = self._build_polar_lut()
        self.register_buffer("idx00", idx00)
        self.register_buffer("idx01", idx01)
        self.register_buffer("idx10", idx10)
        self.register_buffer("idx11", idx11)
        self.register_buffer("w00", w00)
        self.register_buffer("w01", w01)
        self.register_buffer("w10", w10)
        self.register_buffer("w11", w11)

        # Gather-free Fourier cross-correlation basis (harmonics m = 1..N_HARMONICS, DC m=0 excluded!)
        p_idx = torch.arange(self.N_PHI, dtype=torch.float32).view(self.N_PHI, 1)
        m_idx = torch.arange(1, self.N_HARMONICS + 1, dtype=torch.float32).view(1, self.N_HARMONICS)
        omega = 2.0 * math.pi * p_idx * m_idx / float(self.N_PHI)
        scale = math.sqrt(2.0 / float(self.N_PHI))
        dft_cos = torch.cos(omega) * scale  # [80, 28]
        dft_sin = torch.sin(omega) * scale  # [80, 28]
        self.register_buffer("dft_cos", dft_cos)
        self.register_buffer("dft_sin", dft_sin)
        self.register_buffer("idft_cos", dft_cos.t().contiguous())  # [28, 80]
        self.register_buffer("idft_sin", dft_sin.t().contiguous())  # [28, 80]
        self.register_buffer("ones_phi", torch.ones((1, 1, 1, self.N_PHI), dtype=torch.float32))

        angles = torch.arange(self.N_PHI, dtype=torch.float32) * (2.0 * math.pi / float(self.N_PHI))
        self.register_buffer("sin_phi", torch.sin(angles).view(1, self.N_PHI))
        self.register_buffer("cos_phi", torch.cos(angles).view(1, self.N_PHI))

        # SO(2)-isotropic 3x3 Gaussian anti-aliasing filter
        g_k = torch.tensor([[1.0, 2.0, 1.0], [2.0, 4.0, 2.0], [1.0, 2.0, 1.0]], dtype=torch.float32) / 16.0
        self.register_buffer("iso_gauss", g_k.view(1, 1, 3, 3).repeat(3, 1, 1, 1))

        # Shared angular stem on 8 RGB+Luminance angular structure channels
        self.ang_stem = nn.Sequential(
            nn.Conv2d(8, 32, kernel_size=(1, 5), padding=0, bias=False),
            nn.BatchNorm2d(32),
            nn.ReLU(inplace=True),
        )
        # 2-step causal radial extrapolation (avoids reaching into tiny r<0.20 center singularity!)
        self.inner_tower = nn.Sequential(
            CausalRadialBlock(32, self.FEAT_CH, direction="outward"),
            CausalRadialBlock(self.FEAT_CH, self.FEAT_CH, direction="outward"),
        )
        self.outer_tower = nn.Sequential(
            CausalRadialBlock(32, self.FEAT_CH, direction="inward"),
            CausalRadialBlock(self.FEAT_CH, self.FEAT_CH, direction="inward"),
        )

        # Triple straddle margins: +-2 (~4.1px, crisp for r<0.44), +-3 (~6.2px), and +-4 (~8.3px, clear of wide sigma)
        in_idx = torch.tensor(
            [max(0, c - 2) for c in self.SEAM_CENTERS]
            + [max(0, c - 3) for c in self.SEAM_CENTERS]
            + [max(0, c - 4) for c in self.SEAM_CENTERS],
            dtype=torch.long,
        )
        out_idx = torch.tensor(
            [min(self.N_RADII - 1, c + 2) for c in self.SEAM_CENTERS]
            + [min(self.N_RADII - 1, c + 3) for c in self.SEAM_CENTERS]
            + [min(self.N_RADII - 1, c + 4) for c in self.SEAM_CENTERS],
            dtype=torch.long,
        )
        self.register_buffer("in_row_idx", in_idx)
        self.register_buffer("out_row_idx", out_idx)

        n_total_pairs = len(self.SEAM_CENTERS) * 3  # 27 pairs
        in_corr_ch = n_total_pairs * self.GROUPS * 2 + self.GROUPS  # 220
        self.corr_proj = ConvBNReLU(in_corr_ch, 56, kernel_size=1, stride=1, padding=0)
        self.corr_global = ConvBNReLU(168, 56, kernel_size=1, stride=1, padding=0)
        self.corr_net = nn.Sequential(
            CircularConv1dAs2d(56, 56, kernel_phi=5, dilation=1),
            CircularConv1dAs2d(56, 56, kernel_phi=5, dilation=3),
            CircularConv1dAs2d(56, 56, kernel_phi=5, dilation=9),
            CircularConv1dAs2d(56, 56, kernel_phi=5, dilation=1),
        )
        self.ang_head = nn.Conv2d(56, 2, kernel_size=1, bias=True)

    @classmethod
    def _build_polar_lut(cls):
        cx = (cls.IMG_SIZE - 1) * 0.5
        cy = (cls.IMG_SIZE - 1) * 0.5
        half = cls.IMG_SIZE * 0.5
        # 28 radii spanning [0.18, 0.88] -> spacing 0.0259 (~2.07 px on 160x160)
        radii = torch.linspace(0.18 * half, 0.88 * half, cls.N_RADII)
        phis = torch.arange(cls.N_PHI, dtype=torch.float32) * (2.0 * math.pi / float(cls.N_PHI))

        rr, pp = torch.meshgrid(radii, phis, indexing="ij")
        xs = torch.clamp(cx + rr * torch.cos(pp), 0.0, float(cls.IMG_SIZE - 1.001))
        ys = torch.clamp(cy - rr * torch.sin(pp), 0.0, float(cls.IMG_SIZE - 1.001))

        x0 = torch.floor(xs).long()
        y0 = torch.floor(ys).long()
        x1 = torch.clamp(x0 + 1, max=cls.IMG_SIZE - 1)
        y1 = torch.clamp(y0 + 1, max=cls.IMG_SIZE - 1)

        wx = (xs - x0.float()).reshape(1, 1, -1)
        wy = (ys - y0.float()).reshape(1, 1, -1)

        w00 = (1.0 - wx) * (1.0 - wy)
        w01 = wx * (1.0 - wy)
        w10 = (1.0 - wx) * wy
        w11 = wx * wy

        idx00 = (y0 * cls.IMG_SIZE + x0).reshape(-1)
        idx01 = (y0 * cls.IMG_SIZE + x1).reshape(-1)
        idx10 = (y1 * cls.IMG_SIZE + x0).reshape(-1)
        idx11 = (y1 * cls.IMG_SIZE + x1).reshape(-1)
        return idx00, idx01, idx10, idx11, w00, w01, w10, w11

    def _sample_polar(self, img: torch.Tensor) -> torch.Tensor:
        bsz = img.shape[0]
        flat = img.reshape(bsz, 3, self.IMG_SIZE * self.IMG_SIZE)
        p = (
            flat[:, :, self.idx00] * self.w00
            + flat[:, :, self.idx01] * self.w01
            + flat[:, :, self.idx10] * self.w10
            + flat[:, :, self.idx11] * self.w11
        )
        return p.reshape(bsz, 3, self.N_RADII, self.N_PHI)

    def forward_with_logits(self, x: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor]:
        bsz = x.shape[0]
        x_smooth = F.conv2d(F.pad(x, (1, 1, 1, 1), mode="replicate"), self.iso_gauss, groups=3)
        polar = self._sample_polar(x_smooth)  # [B, 3, 28, 96]

        lum = 0.299 * polar[:, 0:1] + 0.587 * polar[:, 1:2] + 0.114 * polar[:, 2:3]
        l_mean = lum.mean(dim=3, keepdim=True)
        l_norm = (lum - l_mean) / torch.sqrt(((lum - l_mean) ** 2).mean(dim=3, keepdim=True) + 1e-5)
        l_prev = torch.cat([l_norm[:, :, :, -1:], l_norm[:, :, :, :-1]], dim=3)
        l_dphi = l_norm - l_prev

        p_mean = polar.mean(dim=3, keepdim=True)
        p_var = ((polar - p_mean) * (polar - p_mean)).mean(dim=3, keepdim=True)
        p_norm = (polar - p_mean) / torch.sqrt(p_var + 1e-5)
        p_prev = torch.cat([p_norm[:, :, :, -1:], p_norm[:, :, :, :-1]], dim=3)
        p_dphi = p_norm - p_prev

        raw_in = torch.cat([l_norm, l_dphi, p_norm, p_dphi], dim=1)  # [B, 8, 28, 96]
        raw_pad = torch.cat([raw_in[:, :, :, -2:], raw_in, raw_in[:, :, :, :2]], dim=3)
        s = self.ang_stem(raw_pad)  # [B, 32, 28, 96]

        n_pairs = len(self.SEAM_CENTERS) * 3
        f_in = self.inner_tower(s)[:, :, self.in_row_idx, :]   # [B, 36, 18, 96]
        f_out = self.outer_tower(s)[:, :, self.out_row_idx, :]  # [B, 36, 18, 96]

        q = f_in.permute(0, 2, 1, 3).reshape(bsz, n_pairs, self.GROUPS, self.GROUP_CH, self.N_PHI)
        k = f_out.permute(0, 2, 1, 3).reshape(bsz, n_pairs, self.GROUPS, self.GROUP_CH, self.N_PHI)

        q = q - q.mean(dim=4, keepdim=True)
        k = k - k.mean(dim=4, keepdim=True)
        q = q / torch.sqrt((q * q).sum(dim=(3, 4), keepdim=True) + 1e-6)
        k = k / torch.sqrt((k * k).sum(dim=(3, 4), keepdim=True) + 1e-6)

        qa = torch.matmul(q, self.dft_cos)
        qb = torch.matmul(q, self.dft_sin)
        kc = torch.matmul(k, self.dft_cos)
        kd = torch.matmul(k, self.dft_sin)

        cross_re = (qa * kc + qb * kd).sum(dim=3)
        cross_im = (qb * kc - qa * kd).sum(dim=3)

        corr = torch.matmul(cross_re, self.idft_cos) + torch.matmul(cross_im, self.idft_sin)  # [B, 18, 4, 96]

        disc_0 = 1.0 - corr[:, :, :, :1]
        seam_attn = F.softmax(disc_0 * 7.0, dim=1)
        weighted_corr = (corr * seam_attn).sum(dim=1).reshape(bsz, self.GROUPS, 1, self.N_PHI)

        corr_flat = corr.reshape(bsz, n_pairs * self.GROUPS, 1, self.N_PHI)
        disc_flat = disc_0.reshape(bsz, n_pairs * self.GROUPS, 1, 1) * self.ones_phi

        c_feat = self.corr_proj(torch.cat([weighted_corr, corr_flat, disc_flat], dim=1))  # [B, 48, 1, 96]
        c_mean = c_feat.mean(dim=3, keepdim=True) * self.ones_phi
        c_max = c_feat.amax(dim=3, keepdim=True) * self.ones_phi
        c_feat = self.corr_global(torch.cat([c_feat, c_mean, c_max], dim=1))
        c_feat = self.corr_net(c_feat)
        head_out = self.ang_head(c_feat).squeeze(2)  # [B, 2, 96]

        ang_logits = head_out[:, 0, :]
        delta = torch.tanh(head_out[:, 1, :]) * (math.pi / float(self.N_PHI))
        probs = F.softmax(ang_logits, dim=1)

        half_d2 = 0.5 * delta * delta
        sin_est = (probs * (self.sin_phi * (1.0 - half_d2) + delta * self.cos_phi)).sum(dim=1, keepdim=True)
        cos_est = (probs * (self.cos_phi * (1.0 - half_d2) - delta * self.sin_phi)).sum(dim=1, keepdim=True)

        vec = torch.cat([sin_est, cos_est], dim=1)
        norm = torch.sqrt((vec * vec).sum(dim=1, keepdim=True) + 1e-8)
        vec_out = vec / torch.clamp(norm, min=1.0)
        return vec_out, ang_logits

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        vec, _ = self.forward_with_logits(x)
        return vec


class DualHeadVisionRegNet(nn.Module):
    """Single-file dual-head geometric vision registration model (< 800K params)."""

    def __init__(self) -> None:
        super().__init__()
        self.patch_branch = PatchOffsetBranch()
        self.rot_branch = ConcentricAngleBranch()

    def forward(
        self,
        patch_input: torch.Tensor,
        rot_input: torch.Tensor,
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        return self.patch_branch(patch_input), self.rot_branch(rot_input)


def count_parameters(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters() if p.requires_grad)

"""Fixed-resolution, stride-eight mobile GUI detector with Sobel-edge stem and strip context."""

import torch
from torch import nn
from torch.nn import functional as F


class ConvBNReLU(nn.Sequential):
    def __init__(self, cin, cout, k, stride=1, groups=1):
        super().__init__(
            nn.Conv2d(cin, cout, k, stride, k // 2, groups=groups, bias=False),
            nn.BatchNorm2d(cout),
            nn.ReLU(inplace=True),
        )


class DWSepBlock(nn.Module):
    def __init__(self, cin, cout, stride=1):
        super().__init__()
        self.dw = ConvBNReLU(cin, cin, 3, stride, groups=cin)
        self.pw = nn.Sequential(
            nn.Conv2d(cin, cout, 1, bias=False),
            nn.BatchNorm2d(cout),
        )
        self.act = nn.ReLU(inplace=True)
        self.use_res = stride == 1 and cin == cout

    def forward(self, x):
        y = self.pw(self.dw(x))
        if self.use_res:
            y = y + x
        return self.act(y)


class GuiDetector(nn.Module):
    """Input: gui_input [B, 3, 256, 144] -> Output: dets_map [B, 8, 32, 18] (~145K params)."""

    def __init__(self):
        super().__init__()
        sobel_x = torch.tensor([[[-1.0, 0.0, 1.0], [-2.0, 0.0, 2.0], [-1.0, 0.0, 1.0]]]) / 4.0
        sobel_y = torch.tensor([[[-1.0, -2.0, -1.0], [0.0, 0.0, 0.0], [1.0, 2.0, 1.0]]]) / 4.0
        self.register_buffer("sobel_xy", torch.stack((sobel_x, sobel_y), dim=0), persistent=False)

        # 10-channel stem: [RGB(3), rel_RGB(3), |sobel_x|, |sobel_y|, luma(1), chroma_sat(1)]
        self.stem = ConvBNReLU(10, 24, 3, 2)
        self.stage1 = nn.Sequential(DWSepBlock(24, 40, 2), DWSepBlock(40, 40), DWSepBlock(40, 40))
        self.stage2 = nn.Sequential(
            DWSepBlock(40, 64, 2),
            DWSepBlock(64, 64),
            DWSepBlock(64, 64),
            DWSepBlock(64, 64),
        )
        self.stage3 = nn.Sequential(
            DWSepBlock(64, 96, 2),
            DWSepBlock(96, 96),
            DWSepBlock(96, 96),
        )
        self.register_buffer("context_grid", torch.ones(1, 1, 16, 9), persistent=False)
        self.register_buffer("fuse_grid", torch.ones(1, 1, 32, 18), persistent=False)
        self.context = ConvBNReLU(288, 96, 1)
        self.fuse = nn.Sequential(ConvBNReLU(160, 64, 1), DWSepBlock(64, 64))
        # Strip + global context: [features(64), row_mean(64), col_mean(64), global_mean(64), global_max(64)] = 320
        self.hm_ctx = ConvBNReLU(320, 64, 1)
        self.hm_head = nn.Sequential(DWSepBlock(64, 64), DWSepBlock(64, 64), nn.Conv2d(64, 4, 1))
        self.box_head = nn.Sequential(DWSepBlock(64, 64), nn.Conv2d(64, 4, 1))
        nn.init.constant_(self.hm_head[-1].bias, -2.5)
        with torch.no_grad():
            self.box_head[-1].bias.copy_(torch.tensor([0.0, 0.0, -1.35, -2.65]))

    def _enrich_stem_inputs(self, x):
        local_bg = F.avg_pool2d(x, kernel_size=9, stride=1, padding=4, count_include_pad=False)
        rel_rgb = x - local_bg
        luma = 0.299 * x[:, 0:1] + 0.587 * x[:, 1:2] + 0.114 * x[:, 2:3]
        edges = F.conv2d(luma, self.sobel_xy.to(dtype=luma.dtype), padding=1).abs()
        sat = x.amax(dim=1, keepdim=True) - x.amin(dim=1, keepdim=True)
        return torch.cat((x, rel_rgb, edges, luma, sat), dim=1)

    def forward_raw(self, gui_input):
        x10 = self._enrich_stem_inputs(gui_input)
        c3 = self.stage2(self.stage1(self.stem(x10)))
        c4 = self.stage3(c3)
        grid = self.context_grid.to(c4.dtype)
        mean = c4.mean((2, 3), keepdim=True) * grid
        maximum = c4.amax((2, 3), keepdim=True) * grid
        context = self.context(torch.cat((c4, mean, maximum), dim=1))
        up = F.interpolate(context, scale_factor=2.0, mode="nearest")
        features = self.fuse(torch.cat((c3, up), dim=1))

        f_grid = self.fuse_grid.to(features.dtype)
        row_m = features.mean(dim=3, keepdim=True) * f_grid
        col_m = features.mean(dim=2, keepdim=True) * f_grid
        f_mean = features.mean((2, 3), keepdim=True) * f_grid
        f_max = features.amax((2, 3), keepdim=True) * f_grid
        hm_in = self.hm_ctx(torch.cat((features, row_m, col_m, f_mean, f_max), dim=1))
        return self.hm_head(hm_in), self.box_head(features)

    def forward(self, gui_input):
        heat, box = self.forward_raw(gui_input)
        return torch.cat((heat.sigmoid(), box.sigmoid()), dim=1)

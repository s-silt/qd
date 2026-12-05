"""Multi-theme (light, dark, and campaign) raster assets for the GPU training compositor."""

import os
from functools import lru_cache

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

HEIGHTS = (600, 720, 800)

# 16 diverse training palettes: (bg, surface_card, ink, muted, accent, on_accent)
# Covers clean light, pastel, slate, dark-mode surfaces, and vivid brand/campaign themes.
PALETTES = (
    # Light & Pastel
    ("#F2F5F9", "#FFFFFF", "#223042", "#67788A", "#336FD1", "#FFFFFF"),
    ("#E6F2EB", "#FAFFFA", "#23433B", "#617D72", "#348567", "#FFFFFF"),
    ("#FFF4E8", "#FFFCF6", "#543F31", "#8A7464", "#CA6B38", "#FFFFFF"),
    ("#E8EFFA", "#F8FBFF", "#283D5E", "#67809B", "#526BB5", "#FFFFFF"),
    ("#F1EAF5", "#FFFBFF", "#46334E", "#877392", "#8E5CA0", "#FFFFFF"),
    ("#687786", "#82919E", "#FFFFFF", "#E0E8F0", "#CBE0F5", "#293D52"),
    # Dark Mode & Charcoal / Midnight / Obsidian
    ("#141821", "#212736", "#EEF3FA", "#8B97AB", "#4A8AF4", "#FFFFFF"),
    ("#111A1E", "#1C2930", "#EAF5F8", "#839AA4", "#30B48D", "#0D241E"),
    ("#1A1624", "#282238", "#F4EEFA", "#9B8FB0", "#A675F5", "#FFFFFF"),
    ("#18181C", "#25262D", "#F3F4F6", "#9094A0", "#F07B3F", "#FFFFFF"),
    ("#1E222B", "#2C3240", "#F5F7FA", "#96A0B2", "#E6556F", "#FFFFFF"),
    ("#221C19", "#322925", "#FAF1EC", "#A8968D", "#E6A832", "#261A08"),
    # High-contrast Brand & Campaign Surfaces
    ("#9B282A", "#FFF7F5", "#3A1818", "#805858", "#D9432E", "#FFFFFF"),
    ("#8E2D24", "#281615", "#FCEEEB", "#BA9590", "#F5B841", "#2E1508"),
    ("#244854", "#F4FAFA", "#1D3842", "#5E7B85", "#E06D44", "#FFFFFF"),
    ("#3A2969", "#241B42", "#F4F0FC", "#A398C2", "#F29F3D", "#241406"),
)

SQ_VARIANTS = 12
WIDE_VARIANTS = 12
PANEL_VARIANTS = 4


@lru_cache(maxsize=64)
def _font(size):
    for path in filter(
        None,
        (
            os.getenv("C4_TRAIN_FONT"),
            "C:/Windows/Fonts/msyh.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ),
    ):
        try:
            return ImageFont.truetype(
                path, size, index=2 if "Noto" in path and path.endswith(".ttc") else 0
            )
        except OSError:
            continue
    raise RuntimeError("Install fonts-noto-cjk or set C4_TRAIN_FONT to a CJK sans font.")


def _write(d, x, y, value, size, color, anchor="mm"):
    d.text((x, y), value, font=_font(size), fill=color, anchor=anchor)


def _is_dark(hex_color):
    r, g, b = ImageColor.getrgb(hex_color)[:3]
    return (0.299 * r + 0.587 * g + 0.114 * b) < 115


def _icon(d, x, y, r, kind, ink, style=0):
    pen = max(2, round(r * 0.22))
    if kind == "profile":
        if style % 3 == 0:
            d.ellipse((x - r * 0.44, y - r * 0.96, x + r * 0.44, y - r * 0.08), fill=ink)
            d.pieslice((x - r * 0.92, y + 0.04 * r, x + r * 0.92, y + 1.40 * r), 180, 360, fill=ink)
        elif style % 3 == 1:
            d.ellipse((x - r * 0.42, y - r * 0.95, x + r * 0.42, y - r * 0.11), outline=ink, width=pen)
            d.arc((x - r * 0.90, y + 0.02 * r, x + r * 0.90, y + 1.38 * r), 185, 355, fill=ink, width=pen + 1)
        else:
            d.ellipse((x - r * 1.05, y - r * 1.05, x + r * 1.05, y + r * 1.05), outline=ink, width=max(2, pen - 1))
            d.ellipse((x - r * 0.36, y - r * 0.72, x + r * 0.36, y - r * 0.04), fill=ink)
            d.arc((x - r * 0.72, y + 0.08 * r, x + r * 0.72, y + 1.02 * r), 190, 350, fill=ink, width=pen)
    elif kind == "gift":
        d.rounded_rectangle((x - r * 0.85, y - 0.28 * r, x + r * 0.85, y + 0.80 * r), 2, outline=ink, width=pen)
        d.line((x - r * 0.95, y - 0.30 * r, x + r * 0.95, y - 0.30 * r), fill=ink, width=pen + 1)
        d.line((x, y - 0.30 * r, x, y + 0.80 * r), fill=ink, width=pen)
        d.ellipse((x - 0.65 * r, y - 0.88 * r, x, y - 0.28 * r), outline=ink, width=pen)
        d.ellipse((x, y - 0.88 * r, x + 0.65 * r, y - 0.28 * r), outline=ink, width=pen)
    elif kind == "date":
        d.rounded_rectangle((x - r, y - r * 0.86, x + r, y + r * 0.86), 3, outline=ink, width=pen)
        d.line((x - r, y - 0.34 * r, x + r, y - 0.34 * r), fill=ink, width=pen)
        for lx in (-0.50, 0.50):
            d.line((x + lx * r, y - 1.05 * r, x + lx * r, y - 0.62 * r), fill=ink, width=pen)
        for i in (-0.48, 0.18):
            for j in (-0.02, 0.40):
                d.rectangle((x + i * r, y + j * r, x + (i + 0.28) * r, y + (j + 0.22) * r), fill=ink)
    elif kind == "check":
        if style % 2 == 1:
            d.ellipse((x - r * 1.02, y - r * 1.02, x + r * 1.02, y + r * 1.02), outline=ink, width=max(2, pen - 1))
            s = 0.68 * r
        else:
            s = r
        d.line(
            [(x - s * 0.84, y - 0.02 * s), (x - s * 0.20, y + 0.62 * s), (x + s * 0.90, y - 0.64 * s)],
            fill=ink,
            width=pen + 1,
        )
    elif kind == "star":
        angle = np.arange(10) * np.pi / 5 - np.pi / 2
        radii = np.where(np.arange(10) % 2 == 0, r, r * 0.46)
        d.polygon(list(zip(x + radii * np.cos(angle), y + radii * np.sin(angle))), fill=ink)
    else:
        # Coin icon
        d.ellipse((x - r, y - r, x + r, y + r), outline=ink, width=pen)
        if style % 2 == 0:
            d.line((x, y - r * 0.52, x, y + r * 0.52), fill=ink, width=pen)
        else:
            d.regular_polygon((x, y, r * 0.46), n_sides=4, outline=ink)


def _page(theme, aspect, page):
    """Render background page WITHOUT baked-in profile target (profile is stamped dynamically)."""
    h = HEIGHTS[aspect]
    rng = np.random.default_rng([20261240, theme, aspect, page])
    bg, card, ink, muted, accent, on = PALETTES[theme]
    header_ink = "#FFFFFF" if _is_dark(bg) and not _is_dark(ink) else (on if _is_dark(bg) else ink)
    img = Image.new("RGB", (360, h), bg)
    d = ImageDraw.Draw(img)

    # Status bar
    _write(d, 20, 14, f"{8 + (theme + page) % 12}:{12 + aspect * 15:02d}", 13, header_ink, "lm")
    for j in range(4):
        d.rectangle((296 + j * 4, 18 - 2 * j, 298 + j * 4, 20), fill=header_ink)
    d.rounded_rectangle((322, 10, 346, 20), 3, outline=header_ink, width=2)
    d.rectangle((325, 13, 341, 17), fill=header_ink)

    # App bar title
    title_x = 76 if page == 3 else 20
    _write(
        d,
        title_x,
        55,
        ("发现精选", "福利中心", "任务日历", "会员生活")[page],
        23,
        header_ink,
        "lm",
    )
    if page % 2 == 0:
        d.rounded_rectangle((264, 41, 344, 67), 13, fill=card)
        for xx in (288, 304, 320):
            d.ellipse((xx - 2, 52, xx + 2, 56), fill=muted)

    # Hero card / banner
    hero_top = 94
    hero_bot = int(h * rng.uniform(0.27, 0.35))
    d.rounded_rectangle((14, hero_top, 346, hero_bot), 16, fill=accent if page != 2 else card)
    hero_fg = on if page != 2 else ink
    if page % 2 == 1:
        d.polygon([(210, hero_bot), (315, hero_top), (346, hero_top), (346, hero_bot)], fill=card)
    else:
        d.arc((180, hero_top - 24, 368, hero_bot + 58), 115, 285, fill=card, width=5)
    _write(d, 28, hero_top + 32, ("本周热门活动", "连续活跃奖励", "成长等级概览", "尊享积分商城")[page], 21, hero_fg, "lm")
    _write(d, 28, hero_top + 62, "MEMBER REWARDS · DAILY", 13, hero_fg, "lm")

    # Mid-section grid or 7-slot strip (neutral non-target slots)
    if page in (1, 2):
        for i in range(6):
            x = 16 + i * 56
            d.rounded_rectangle((x, hero_bot + 14, x + 46, hero_bot + 60), 7, fill=card)
            _write(d, x + 23, hero_bot + 29, f"0{i + 1}", 12, muted)
            d.ellipse((x + 19, hero_bot + 42, x + 27, hero_bot + 50), outline=muted, width=2)
    else:
        for i, word in enumerate(("榜单", "商城", "动态", "礼券", "客服")[: 4 + theme % 2]):
            cols_n = 4 + theme % 2
            step_w = 328 // cols_n
            x = 16 + i * step_w
            d.rounded_rectangle((x, hero_bot + 14, x + step_w - 10, hero_bot + 52), 9, fill=card)
            _write(d, x + (step_w - 10) // 2, hero_bot + 33, word, 14, ink)

    # Feed cards in lower half
    for i in range(3):
        y = int(0.60 * h) + i * 56
        if y + 46 >= h - 72:
            break
        d.rounded_rectangle((15, y, 345, y + 45), 10, fill=card)
        d.rounded_rectangle((24, y + 8, 58, y + 37), 6, fill=accent)
        _write(d, 72, y + 16, ("热门专题", "积分兑换", "猜你喜欢")[i], 14, ink, "lm")
        d.rectangle((72, y + 31, 155 + (theme % 5) * 14, y + 34), fill=muted)

    # Bottom navigation bar strip (clean bar surface; non-profile tabs in 0..n_tabs-2)
    n_tabs = 4 if (theme + aspect) % 2 == 0 else 5
    bar_h = 56 + (aspect * 4)
    d.rectangle((0, h - bar_h, 360, h), fill=card)
    d.line((0, h - bar_h, 360, h - bar_h), fill=muted, width=1)
    prof_slot = 3 if (n_tabs == 5 and page % 2 == 1) else (n_tabs - 1)
    yy = h - bar_h // 2 - 7
    non_prof_words = ("首页", "发现", "动态", "消息", "商城")
    for j in range(n_tabs):
        if j == prof_slot:
            continue
        x = round((j + 0.5) * 360 / n_tabs)
        if j % 2 == 0:
            d.line([(x - 10, yy), (x, yy - 10), (x + 10, yy), (x + 6, yy + 9), (x - 6, yy + 9), (x - 10, yy)], fill=muted, width=2)
        else:
            d.regular_polygon((x, yy, 9), n_sides=4 + j % 2, outline=muted)
        _write(d, x, yy + 21, non_prof_words[j], 12, muted)

    return np.asarray(img.resize((144, 256), Image.Resampling.BILINEAR)), n_tabs, bar_h / h, prof_slot


def _sq_sprite(theme, kind, v):
    """Square 80x80 RGBA premultiplied sprite bank (zero aspect distortion!).
    kind:
      0: MODAL_DISMISS pure geometric circle/ring `x` (NO text)
      1: NAV_PROFILE_TAB bottom-tab icon + label
      2: NAV_PROFILE_TAB top/rail avatar badge
      3: CHECKIN_TRIGGER floating bubble (icon + generalized short tag, NO '签到')
      4: CHECKIN_TRIGGER calendar cell (icon + Day/+N, NO '签到')
      5: SIGNED_BADGE completed stamp / gray cell with checkmark `✓`
    """
    bg, card, ink, muted, accent, on = PALETTES[theme]
    dark_ui = _is_dark(card)
    s = 80
    img = Image.new("RGBA", (s, s))
    d = ImageDraw.Draw(img)

    if kind == 0:
        # Diverse pure geometric `×` close controls: circles, rings, rounded-squares, bare `×`, and stem-`×`
        mode = v % 12
        cy_c = 40
        if mode == 0:
            d.ellipse((4, 4, 75, 75), fill=(22, 26, 34, 190), outline=(255, 255, 255, 235), width=3)
            stroke = (255, 255, 255, 250)
        elif mode == 1:
            d.ellipse((4, 4, 75, 75), fill=(246, 248, 252, 235), outline=(45, 52, 64, 220), width=3)
            stroke = (36, 42, 54, 250)
        elif mode == 2:
            d.ellipse((3, 3, 76, 76), fill=(15, 18, 24, 130), outline=(255, 215, 150, 245), width=3)
            d.ellipse((9, 9, 70, 70), outline=(255, 235, 190, 195), width=2)
            stroke = (255, 242, 210, 255)
        elif mode == 3:
            d.ellipse((5, 5, 74, 74), fill=(60, 68, 80, 170), outline=(230, 236, 244, 215), width=2)
            stroke = (245, 248, 252, 250)
        elif mode == 4:
            d.ellipse((4, 4, 75, 75), fill=(150, 32, 38, 215), outline=(255, 220, 155, 240), width=3)
            stroke = (255, 244, 218, 255)
        elif mode == 5:
            d.ellipse((6, 6, 73, 73), outline=(255, 255, 255, 240) if dark_ui else (42, 50, 62, 230), width=4)
            stroke = (255, 255, 255, 250) if dark_ui else (35, 42, 55, 250)
        elif mode == 6:
            d.rounded_rectangle(
                (6, 6, 73, 73),
                18,
                fill=(28, 34, 44, 170) if dark_ui else (238, 242, 248, 215),
                outline=(240, 244, 250, 220) if dark_ui else (64, 74, 88, 210),
                width=3,
            )
            stroke = (248, 250, 255, 250) if dark_ui else (38, 46, 58, 250)
        elif mode == 7:
            d.regular_polygon((40, 40, 34), n_sides=8, fill=(24, 28, 36, 165), outline=(245, 247, 252, 230))
            stroke = (255, 255, 255, 250)
        elif mode == 8:
            # Bare `×` inside card header (contrasts cleanly with `card`)
            stroke = (246, 249, 255, 250) if dark_ui else (46, 56, 70, 250)
        elif mode == 9:
            # Bare `×` on dimmed backdrop or dark/campaign surface (crisp white stroke)
            stroke = (248, 250, 255, 252)
        elif mode == 10:
            # Bare `×` inside card header using theme ink/gold stroke
            r_c, g_c, b_c = ImageColor.getrgb("#FFE4AD" if dark_ui else muted)[:3]
            stroke = (r_c, g_c, b_c, 250)
        else:
            # Stem-connected lollipop `×` below modal cards
            d.line((40, 0, 40, 14), fill=(245, 248, 252, 225), width=3)
            cy_c = 45
            d.ellipse((9, 14, 71, 76), fill=(20, 24, 32, 180), outline=(255, 255, 255, 240), width=3)
            stroke = (255, 255, 255, 252)
        k = (18 + (v % 3) * 3) if mode in (8, 9, 10) else (14 + (v % 4) * 2)
        w_line = 6 + (v % 2) if mode in (8, 9, 10) else (5 + v % 3)
        d.line((40 - k, cy_c - k, 40 + k, cy_c + k), fill=stroke, width=w_line)
        d.line((40 + k, cy_c - k, 40 - k, cy_c + k), fill=stroke, width=w_line)
    elif kind == 1:
        # Bottom TabBar profile item (transparent RGBA so zero artificial box seam on bar!)
        if v % 4 == 0:
            pill_rgba = (255, 255, 255, 32) if dark_ui else (30, 45, 70, 22)
            d.rounded_rectangle((8, 6, s - 9, 48), 16, fill=pill_rgba)
        icon_col = accent if v % 2 == 0 else ink
        _icon(d, 40, 27, 15, "profile", icon_col, style=v)
        lbl = ("我的", "个人中心", "账户", "主页", "我的主页", "空间", "尊享", "中心", "Me", "", "账号", "会员")[v % 12]
        if lbl:
            _write(d, 40, 62, lbl, 15, ink if v % 3 != 0 else accent)
    elif kind == 2:
        # Top-left / side-rail avatar profile entry
        if v % 2 == 0:
            d.ellipse((4, 4, 75, 62), fill=card, outline=accent if v % 4 == 0 else muted, width=3)
        else:
            d.rounded_rectangle((4, 4, 75, 62), 18, fill=card, outline=muted, width=2)
        _icon(d, 40, 33, 15, "profile", accent if v % 3 != 0 else ink, style=v)
        lbl = ("账户", "主页", "我的", "", "空间")[v % 5]
        if lbl:
            _write(d, 40, 71, lbl, 13, ink)
    elif kind == 3:
        # Floating reward bubble CHECKIN_TRIGGER (no '签到')
        if v % 3 == 0:
            d.ellipse((2, 2, 77, 77), fill=accent, outline=on, width=3)
        elif v % 3 == 1:
            d.rounded_rectangle((3, 3, 76, 76), 22, fill=accent, outline=on, width=2)
        else:
            d.ellipse((2, 2, 77, 77), fill=accent)
            d.ellipse((7, 7, 72, 72), outline=on, width=2)
        lbl = ("+50", "领奖", "打卡", "+100", "", "领福利", "+30", "领豆", "Claim", "")[v % 10]
        _icon(d, 40, 29 if lbl else 40, 15, ("gift", "coin", "star", "date")[v % 4], on, style=v)
        if lbl:
            _write(d, 40, 58, lbl, 15, on)
    elif kind == 4:
        # Calendar cell CHECKIN_TRIGGER (no '签到')
        d.rounded_rectangle((2, 2, 77, 77), 12, fill=accent, outline=on if v % 2 == 0 else accent, width=2)
        lbl = ("Day 3", "Day 7", "今日", "+20", "+50", "打卡", "Day 1", "+80", "领", "Day 5")[v % 10]
        _icon(d, 40, 28, 14, ("date", "coin", "gift", "star")[v % 4], on, style=v)
        _write(d, 40, 58, lbl, 15, on)
    else:
        # kind == 5: Compact SIGNED_BADGE stamp / completed cell with `✓`
        if dark_ui:
            fill_c = ("#323846", "#2D3540", "#3B3F4C")[v % 3]
            fg_c = "#B8C2D0"
        else:
            fill_c = ("#848C96", "#C9D0D8", "#76808A")[v % 3]
            fg_c = "#434B56" if fill_c == "#C9D0D8" else "#F8FAFC"
        if v % 3 == 0:
            d.ellipse((3, 3, 76, 76), fill=fill_c, outline=fg_c, width=2)
        else:
            d.rounded_rectangle((3, 3, 76, 76), 13, fill=fill_c, outline=muted, width=2)
        lbl = ("已领", "已完成", "OK", "Done", "", "已打卡", "今日已领", "", "已签", "完成")[v % 10]
        _icon(d, 40, 29 if lbl else 40, 15, "check", fg_c, style=v)
        if lbl:
            _write(d, 40, 59, lbl, 14, fg_c)

    return np.asarray(img.convert("RGBa"))


def _wide_sprite(theme, kind, v):
    """Wide 56x176 RGBA premultiplied capsule/button sprite bank.
    kind:
      0: MODAL_DISMISS splash skip pill ('跳过 3s' etc.)
      1: MODAL_DISMISS dialog secondary dismiss ('残忍拒绝' / '我知道了' etc.)
      2: CHECKIN_TRIGGER capsule WITH '签到'
      3: CHECKIN_TRIGGER capsule WITHOUT '签到' ('立即领取' / '打卡' / 'Claim' etc.)
      4: SIGNED_BADGE disabled/completed capsule with `✓`
    """
    bg, card, ink, muted, accent, on = PALETTES[theme]
    dark_ui = _is_dark(card)
    w, h = 176, 56
    img = Image.new("RGBA", (w, h))
    d = ImageDraw.Draw(img)

    if kind == 0:
        m_v = v % 6
        if m_v == 0:
            fill_rgba, fg, border = (20, 24, 32, 185), "#FFFFFF", "#E2E8F0"
        elif m_v == 1:
            fill_rgba, fg, border = (84, 98, 108, 225), "#FFFFFF", "#DFE4E9"
        elif m_v == 2:
            fill_rgba, fg, border = (245, 247, 250, 225), "#222A36", "#64748B"
        elif m_v == 3:
            fill_rgba, fg, border = (48, 56, 68, 155), "#F8FAFC", "#CBD5E1"
        elif m_v == 4:
            fill_rgba, fg, border = (138, 28, 34, 215), "#FFF5DC", "#F6C978"
        else:
            fill_rgba, fg, border = (18, 22, 30, 115), "#FFFFFF", "#FFFFFF"
        rad = h // 2 if v % 3 != 2 else 11
        d.rounded_rectangle((2, 3, w - 3, h - 4), rad, fill=fill_rgba, outline=border, width=2)
        txt = (
            "跳过 3s",
            "跳过 5s",
            "跳过广告",
            "Skip 3s",
            "跳过",
            "关闭广告",
            "略过",
            "Skip 2s",
            "跳过 2s",
            "3s 跳过",
            "关闭",
            "4s 跳过",
        )[v % 12]
        _write(d, w // 2, h // 2, txt, 21, fg)
    elif kind == 1:
        if v % 4 == 0:
            d.rounded_rectangle((3, 5, w - 4, h - 6), h // 2 - 3, outline=muted, width=2)
        elif v % 4 == 1:
            sub_fill = (55, 62, 76, 185) if dark_ui else (232, 236, 242, 225)
            d.rounded_rectangle((3, 5, w - 4, h - 6), h // 2 - 3, fill=sub_fill)
        # Remaining 50% are clean bare-text secondary dismiss links inside dialog cards!
        txt = (
            "残忍拒绝",
            "我知道了",
            "以后再说",
            "暂不开启",
            "稍后处理",
            "暂不参与",
            "放弃福利",
            "下次再说",
            "关闭窗口",
            "取消",
            "暂不需要",
            "朕知道了",
        )[v % 12]
        _write(d, w // 2, h // 2, txt, 21 + v % 3, muted if v % 2 == 0 else ink)
    elif kind in (2, 3):
        rad = h // 2 - 2 if v % 3 != 2 else 12
        d.rounded_rectangle((1, 2, w - 2, h - 3), rad, fill=accent, outline=on if v % 4 == 0 else None, width=2)
        if kind == 2:
            txt = ("立即签到", "每日签到", "签到领奖", "签到", "去签到")[v % 5]
        else:
            txt = ("立即领取", "点我打卡", "今日打卡", "领福利", "Claim", "领取奖励", "+50 领取", "打卡领豆", "一键领取", "马上打卡")[v % 10]
        _icon(d, 32, h // 2, 13, ("gift", "coin", "date", "star")[v % 4], on, style=v)
        _write(d, 103, h // 2, txt, 21, on)
    else:
        # kind == 4: SIGNED_BADGE disabled/completed capsule with `✓`
        if dark_ui:
            fill_c = ("#2F3542", "#3A4150", "#282E3A")[v % 3]
            fg_c = "#B6C0CE"
            border = "#525C6E"
        else:
            fill_c = ("#868E98", "#CFD5DD", "#757E88")[v % 3]
            fg_c = "#464F5B" if fill_c == "#CFD5DD" else "#F8FAFC"
            border = "#9AA3AE"
        rad = h // 2 - 2 if v % 3 != 2 else 12
        d.rounded_rectangle((1, 2, w - 2, h - 3), rad, fill=fill_c, outline=border if v % 2 == 0 else None, width=2)
        txt = ("已打卡", "已完成", "明日再来", "今日已领", "打卡完成", "Done", "下次再来", "已领取", "", "今日完成")[v % 10]
        _icon(d, 32 if txt else w // 2, h // 2, 14, "check", fg_c, style=v)
        if txt:
            _write(d, 104, h // 2, txt, 20, fg_c)

    return np.asarray(img.convert("RGBa"))


def _panel(theme, kind, v):
    """Modal container artwork (244x256 -> 128x144 premultiplied RGBA).
    kind:
      0: Promo/reward card (paired with pure `×` close)
      1: Stacked vertical dialog (primary CTA in middle, secondary dismiss at bottom center)
      2: Full-screen splash campaign poster (paired with corner '跳过' pill)
      3: Side-by-side dual-button dialog (left secondary dismiss + right primary CTA)
    """
    _, card, ink, muted, accent, on = PALETTES[theme]
    dark_card = _is_dark(card)
    rim = (255, 255, 255, 92) if dark_card else (muted if v % 2 == 1 else (30, 40, 55, 45))
    w, h = 244, 256
    img = Image.new("RGBA", (w, h))
    d = ImageDraw.Draw(img)
    if kind == 2:
        d.rectangle((0, 0, w, h), fill=accent if v % 3 != 2 else card)
        if v % 3 == 0:
            d.polygon([(0, 148), (244, 72), (244, 256), (0, 256)], fill=card)
        elif v % 3 == 1:
            d.polygon([(0, 68), (244, 142), (244, 256), (0, 256)], fill=card)
        else:
            d.ellipse((-24, -18, 268, 178), fill=accent)
        top_fg = on if v % 3 != 2 else on
        _write(d, 122, 64, ("盛典专场", "新品首发", "限时活动", "会员狂欢")[v % 4], 26, top_fg)
        _write(d, 122, 160, ("季节限定系列", "年度会员盛典", "超级品牌日", "限时福利专场")[v % 4], 24, ink)
        _write(d, 122, 192, ("立即探索更多惊喜", "全场专享礼遇", "点击了解详情", "会员尊享权益")[v % 4], 15, muted)
        if v % 2 == 0:
            d.rounded_rectangle((36, 210, 208, 240), 15, fill=accent, outline=on, width=1)
            _write(d, 122, 225, ("点击跳转详情", "立即前往会场")[v // 2 % 2], 15, on)
    elif kind == 3:
        d.rounded_rectangle((4, 7, w - 1, h - 1), 16, fill=(8, 12, 18, 135))
        d.rounded_rectangle((1, 1, w - 5, h - 7), 16, fill=card, outline=rim, width=2)
        _write(d, 120, 48, ("温馨提示", "活动开启提醒", "专属权益通知", "版本更新说明")[v % 4], 22, ink)
        _write(d, 120, 92, ("开启后可实时接收福利提醒", "限时专享大礼包已送达账户", "立即体验全新升级会员服务", "参与每日互动赢取专属好礼")[v % 4], 14, muted)
        d.line((18, 166, w - 22, 166), fill=rim, width=1)
        # Right-hand primary CTA button; left-hand slot is occupied by dis_box secondary dismiss!
        d.rounded_rectangle((124, 180, 222, 228), 20, fill=accent)
        _write(d, 173, 204, ("立即开启", "去看看", "立即参与", "马上体验")[v % 4], 17, on)
    else:
        d.rounded_rectangle((4, 7, w - 1, h - 1), 15, fill=(8, 12, 18, 130))
        d.rounded_rectangle((1, 1, w - 5, h - 7), 15, fill=card, outline=rim, width=2)
        if kind == 1:
            _write(d, 120, 44, ("开启消息通知", "专属惊喜礼遇", "版本升级提示", "系统公告提醒")[v % 4], 22, ink)
            _write(d, 120, 82, "第一时间获取福利动态", 15, muted)
            if v != 3:
                d.rounded_rectangle((24, 118, 216, 164), 21, fill=accent)
                _write(d, 120, 141, ("立即开启", "去看看", "马上体验")[v % 3], 19, on)
            else:
                # Single-button notice dialog ('我知道了' / '稍后处理' is the sole footer control)
                d.rounded_rectangle((28, 108, 212, 156), 10, outline=muted, width=1)
                _write(d, 120, 132, "系统维护与权益升级说明", 14, ink)
        else:
            if v % 2 == 0:
                _write(d, 120, 44, ("参与有礼", "专享好礼", "惊喜福利", "会员礼遇")[v % 4], 23, ink)
                d.rounded_rectangle((14, 76, 225, 178), 12, fill=accent)
                _write(d, 120, 127, ("60 POINTS", "¥ 88 礼券", "+188 积分", "VIP 特权")[v % 4], 24, on)
                _write(d, 120, 216, ("查看我的礼遇", "查看活动规则", "立即前往使用", "了解权益详情")[v % 4], 16, ink if v < 2 else muted)
            else:
                d.rounded_rectangle((10, 12, 229, 162), 12, fill=accent)
                d.arc((78, 24, 238, 192), 190, 495, fill=card, width=4)
                _write(d, 22, 54, ("天降红包", "专享好礼", "节日特惠", "幸运大礼")[v % 4], 25, on, "lm")
                _write(d, 72, 112, ("¥ 88", "+188 豆", "VIP 礼", "5 折券")[v % 4], 22, on)
                _write(d, 120, 190, ("限时专享权益礼包", "查看我的礼遇", "参与规则说明", "专属礼包待领取")[v % 4], 16, ink)
                if v == 1:
                    d.rounded_rectangle((46, 212, 194, 236), 12, fill=accent)
                    _write(d, 120, 224, "立即查看", 15, on)
                else:
                    _write(d, 120, 222, "点击卡片查看详情", 15, muted)
    return np.asarray(img.convert("RGBa").resize((128, 144), Image.Resampling.BILINEAR))


def build_atlas():
    pages, tab_meta = [], []
    for theme in range(len(PALETTES)):
        for aspect in range(len(HEIGHTS)):
            for page in range(4):
                image, n_tabs, bar_rel_h, prof_slot = _page(theme, aspect, page)
                pages.append(image)
                tab_meta.append((n_tabs, bar_rel_h, prof_slot))
    sq_sprites = [
        _sq_sprite(t, k, v)
        for t in range(len(PALETTES))
        for k in range(6)
        for v in range(SQ_VARIANTS)
    ]
    wide_sprites = [
        _wide_sprite(t, k, v)
        for t in range(len(PALETTES))
        for k in range(5)
        for v in range(WIDE_VARIANTS)
    ]
    panels = [
        _panel(t, k, v)
        for t in range(len(PALETTES))
        for k in range(4)
        for v in range(PANEL_VARIANTS)
    ]
    sq_sprites.append(np.zeros_like(sq_sprites[0]))
    wide_sprites.append(np.zeros_like(wide_sprites[0]))
    panels.append(np.zeros_like(panels[0]))
    return (
        np.stack(pages),
        np.array(tab_meta, np.float32),
        np.stack(sq_sprites),
        np.stack(wide_sprites),
        np.stack(panels),
    )

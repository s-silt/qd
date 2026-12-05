"""Held-out native screenshot renderer. This module owns all its artwork and sampling."""

import io
import multiprocessing as mp
import os
from dataclasses import dataclass
from functools import lru_cache, partial

import numpy as np
from PIL import Image, ImageDraw, ImageFont

OOD_SEED = 94817263
OOD_COUNT = 4200
WIDTH = 360
# Canvas, raised surface, ink, subdued ink, accent, contrasting accent ink.
SKINS = (
    ("#12141C", "#1E2230", "#F5F6FF", "#B4B8CC", "#79E3CB", "#102D31"),
    ("#171922", "#1D202D", "#F8F5FF", "#BBB2D0", "#BDA4FF", "#28203F"),
    ("#B81D24", "#D83B32", "#FFF4D1", "#FFE1A5", "#FFD15D", "#73221A"),
    ("#E84A27", "#A92C28", "#FFF6E0", "#FFDDAD", "#FFDE82", "#702327"),
    ("#2F105F", "#4A1E79", "#FFF0FF", "#DBC3F5", "#FF91EC", "#440E59"),
)
PAGE_TYPES = ("feed", "active", "signed", "profile")


@dataclass(frozen=True)
class FrameSpec:
    height: int
    skin: int
    page: str
    modal: str
    alpha: float
    nav: str
    action: str
    action_text: str
    dismiss_text: str
    encoding: str


def frame_spec(index, seed=OOD_SEED):
    if index < 0:
        raise ValueError("Frame index must be nonnegative")
    rng = np.random.default_rng([seed, index, 0])
    # Each 21 frames contain 13 modals and 8 ordinary pages, in interleaved order.
    slot = (index * 8 + 3) % 21
    modal = (
        "lower_cross"
        if slot < 4
        else "upper_cross"
        if slot < 8
        else "splash"
        if slot < 11
        else "dialog"
        if slot < 13
        else ""
    )
    page = PAGE_TYPES[(slot - 13) % 4] if not modal else str(rng.choice(PAGE_TYPES))
    action = ""
    if page == "signed":
        action = "completed"
    elif page == "active" or rng.random() < 0.55:
        action = str(rng.choice(("ribbon", "medallion", "date_tile")))
    # The alternate lexicon and textless medallions both count as non-OCR positives.
    text = {
        "completed": ("今日已领", "打卡完成", "下次再来", ""),
        "ribbon": ("点我打卡", "领金豆", "收下开心", "签到领取"),
        "medallion": ("", "+100", ""),
        "date_tile": ("Day 7", "+100", "第七天"),
        "": ("",),
    }[action]
    dismiss_text = {
        "splash": ("跳过 5s", "关闭广告", "跳过 5 秒"),
        "dialog": ("暂不参与", "下回提醒", "先去逛逛"),
    }.get(modal, ("",))
    band = (0.42, 0.54) if rng.integers(2) else (0.74, 0.84)
    return FrameSpec(
        int(rng.choice((640, 780, 840))),
        int(rng.integers(len(SKINS))),
        page,
        modal,
        float(rng.uniform(*band)),
        "rail" if rng.random() < 0.24 else "tab",
        action,
        str(rng.choice(text)),
        str(rng.choice(dismiss_text)),
        "PNG" if rng.random() < 0.37 else "JPEG",
    )


@lru_cache(maxsize=32)
def _font(size):
    names = (
        os.getenv("C4_OOD_FONT"),
        "C:/Windows/Fonts/simkai.ttf",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "C:/Windows/Fonts/simsun.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
    )
    for name in filter(None, names):
        try:
            return ImageFont.truetype(
                name, size, index=2 if "Noto" in name and name.endswith(".ttc") else 0
            )
        except OSError:
            continue
    raise RuntimeError("A CJK serif font is required. Install fonts-noto-cjk or set C4_OOD_FONT.")


def _text(draw, xy, text, size, fill, anchor="mm"):
    if text:
        draw.text(xy, text, fill=fill, font=_font(size), anchor=anchor)


def _label(cls, rect, height):
    x_min, t, r, b = rect
    return {
        "cls": cls,
        "bbox": [(x_min + r) / (2 * WIDTH), (t + b) / (2 * height), (r - x_min) / WIDTH, (b - t) / height],
    }


def _tag(draw, rect, color, outline=None):
    x_min, t, r, b = rect
    cut = min(9, (r - x_min) // 5, (b - t) // 4)
    points = [
        (x_min + cut, t),
        (r - cut, t),
        (r, t + cut),
        (r, b - cut),
        (r - cut, b),
        (x_min + cut, b),
        (x_min, b - cut),
        (x_min, t + cut),
    ]
    draw.polygon(points, color)
    if outline:
        draw.line(points + points[:1], fill=outline, width=2)


def _pictogram(d, x, y, size, kind, ink):
    r = size / 2

    def p(a, b):
        return (round(x + a * r), round(y + b * r))

    pen = max(2, round(size * 0.10))
    if kind == "account":
        d.ellipse([p(-0.41, -0.93), p(0.41, -0.14)], outline=ink, width=pen)
        d.arc([p(-0.88, 0.01), p(0.88, 1.43)], 181, 359, fill=ink, width=pen)
        d.line([p(-0.83, 0.68), p(0.83, 0.68)], fill=ink, width=pen)
    elif kind == "parcel":
        d.rectangle([p(-0.73, -0.1), p(0.73, 0.86)], outline=ink, width=pen)
        d.rectangle([p(-0.89, -0.36), p(0.89, -0.02)], fill=ink)
        d.line([p(0, -0.35), p(0, 0.84)], fill=ink, width=pen)
        d.arc([p(-0.70, -0.93), p(0.02, -0.30)], 160, 425, ink, pen)
        d.arc([p(-0.02, -0.93), p(0.68, -0.30)], 115, 390, ink, pen)
    elif kind == "stamp":
        d.rounded_rectangle([p(-0.86, -0.73), p(0.86, 0.86)], radius=3, outline=ink, width=pen)
        d.line([p(-0.80, -0.20), p(0.80, -0.20)], fill=ink, width=pen)
        for a in (-0.48, 0.13):
            for b in (0.04, 0.43):
                d.rectangle([p(a, b), p(a + 0.25, b + 0.22)], fill=ink)
    elif kind == "tick":
        d.line([p(-0.87, -0.02), p(-0.26, 0.60), p(0.9, -0.68)], fill=ink, width=pen + 1, joint="curve")
    else:
        d.ellipse([p(-0.90, -0.90), p(0.90, 0.90)], outline=ink, width=pen)
        d.polygon([p(0, -0.65), p(0.45, 0), p(0, 0.60), p(-0.45, 0)], fill=ink)


def _page(spec, rng):
    h = spec.height
    base, surface, ink, sub, accent, on = SKINS[spec.skin]
    img = Image.new("RGB", (WIDTH, h), base)
    d = ImageDraw.Draw(img)
    _text(d, (19, 14), f"{int(rng.integers(7, 23))}:42", 13, ink, "lm")
    for i in range(4):
        d.rectangle((294 + i * 4, 16 - i * 2, 296 + i * 4, 19), fill=ink)
    d.rounded_rectangle((322, 9, 342, 18), radius=2, outline=sub, width=2)
    d.rectangle((325, 12, 337, 15), fill=accent)
    title = {"feed": "发现广场", "active": "金豆日历", "signed": "我的奖励", "profile": "尊享中心"}[
        spec.page
    ]
    _text(d, (88 if spec.nav == "rail" else 21, 56), title, 24, ink, "lm")
    d.rounded_rectangle((293, 39, 342, 64), radius=12, outline=sub, width=1)
    for x in (305, 317, 329):
        d.ellipse((x - 2, 50, x + 2, 54), fill=ink)

    hero_bottom = int(h * rng.uniform(0.30, 0.38))
    _tag(d, (14, 91, 346, hero_bottom), surface, sub)
    d.polygon([(237, 93), (323, 93), (343, 119), (343, hero_bottom - 13)], fill=accent)
    _text(d, (32, 121), str(rng.choice(("限定特典", "城市生活", "本周精选", "会员礼遇"))), 22, ink, "lm")
    _text(d, (32, 153), "SPECIAL  /  07", 13, sub, "lm")
    y = hero_bottom + 16
    if spec.page in ("active", "signed"):
        for i in range(7):
            x = 19 + i * 46
            _tag(d, (x, y, x + 39, y + 54), surface)
            _text(d, (x + 19, y + 17), str(i + 1), 13, sub)
            d.ellipse((x + 15, y + 32, x + 23, y + 40), outline=sub, width=2)
    else:
        for i, word in enumerate(("卡券", "好物", "新鲜事", "排行")):
            x = 19 + i * 82
            d.rounded_rectangle((x, y, x + 73, y + 39), radius=9, fill=surface)
            _text(d, (x + 36, y + 20), word, 15, sub)
    for i in range(3):
        yy = int(0.64 * h) + i * 60
        if yy + 48 >= h - 69:
            break
        d.rounded_rectangle((15, yy, 345, yy + 49), radius=11, fill=surface)
        d.polygon([(25, yy + 39), (43, yy + 9), (62, yy + 39)], fill=sub)
        _text(
            d,
            (76, yy + 18),
            str(rng.choice(("福利动态", "新品预告", "人气精选", "活动时间表"))),
            16,
            ink,
            "lm",
        )
        d.line((76, yy + 36, int(rng.integers(143, 232)), yy + 36), fill=sub, width=2)
        if i == 1:
            # An inline clear affordance on an ordinary page is a hard negative.
            d.line((321, yy + 19, 329, yy + 27), fill=sub, width=2)
            d.line((329, yy + 19, 321, yy + 27), fill=sub, width=2)

    tab_count = int(rng.choice((4, 5)))
    tab_h = int(rng.integers(55, 68))
    d.rectangle((0, h - tab_h, 359, h), fill=surface)
    d.line((0, h - tab_h, 359, h - tab_h), fill=sub)
    pos = tab_count - 1 if tab_count == 4 or rng.integers(2) else 3
    nav_box = None
    for i in range(tab_count):
        x = int((i + 0.5) * WIDTH / tab_count)
        yy = h - tab_h + 20
        if i == pos and spec.nav == "tab":
            _pictogram(d, x, yy, 24, "account", accent)
            _text(d, (x, yy + 23), str(rng.choice(("空间", "尊享中心"))), 13, ink)
            nav_box = (x - 29, yy - 14, x + 29, yy + 32)
        else:
            if i % 2:
                d.rounded_rectangle((x - 9, yy - 9, x + 9, yy + 9), 4, outline=sub, width=2)
            else:
                d.polygon(
                    [(x - 10, yy), (x, yy - 10), (x + 10, yy), (x + 6, yy + 9), (x - 6, yy + 9)],
                    outline=sub,
                )
            _text(d, (x, yy + 23), ("逛逛", "发现", "动态", "服务", "更多")[i], 13, sub)
    if spec.nav == "rail":
        d.ellipse((14, 32, 57, 75), outline=sub, width=2)
        _pictogram(d, 36, 51, 26, "account", ink)
        _text(d, (36, 82), "空间", 11, sub)
        nav_box = (13, 31, 59, 89)
    targets = [_label(1, nav_box, h)]
    if spec.action:
        cx = int(rng.integers(141, 220))
        cy = int(h * rng.uniform(0.50, 0.60))
        w, ht = int(rng.integers(118, 191)), int(rng.integers(41, 55))
        if spec.action == "medallion":
            cx, cy = int(rng.integers(273, 317)), int(h * rng.uniform(0.43, 0.65))
            w = ht = int(rng.integers(49, 65))
        elif spec.action == "date_tile":
            cx = int(rng.integers(51, 307))
            w, ht = int(rng.integers(50, 67)), int(rng.integers(48, 63))
        box = (cx - w // 2, cy - ht // 2, cx + w // 2, cy + ht // 2)
        done = spec.action == "completed"
        fill, stroke = ("#737883", "#F1F2F3") if done else (accent, on)
        if spec.action == "medallion":
            d.ellipse(box, fill=fill, outline=ink, width=2)
        elif spec.action == "date_tile":
            _tag(d, box, fill)
        else:
            d.rounded_rectangle(box, radius=ht // 2, fill=fill)
        vert = spec.action in ("date_tile", "medallion")
        ix = cx if vert or not spec.action_text else box[0] + 26
        iy = cy - 8 if vert and spec.action_text else cy
        kind = {
            "completed": "tick",
            "ribbon": str(rng.choice(("parcel", "coin"))),
            "date_tile": "stamp",
            "medallion": "coin",
        }[spec.action]
        _pictogram(d, ix, iy, 24 if vert else 27, kind, stroke)
        if spec.action_text:
            _text(
                d,
                (cx if vert else cx + 12, cy + 14 if vert else cy),
                spec.action_text,
                13 if vert else 16,
                stroke,
            )
        targets.append(_label(3 if done else 2, box, h))
    return img, targets


def _overlay(img, spec, rng):
    h = spec.height
    _, surface, ink, sub, accent, on = SKINS[spec.skin]
    img = Image.blend(img, Image.new("RGB", img.size, "#070817"), spec.alpha)
    d = ImageDraw.Draw(img)
    if spec.modal == "splash":
        d.rectangle((0, 0, 359, h - 1), fill=surface)
        d.polygon([(0, int(h * 0.66)), (359, int(h * 0.32)), (359, h), (0, h)], fill=accent)
        d.arc((-87, int(h * 0.1), 369, int(h * 0.66)), 195, 510, fill=sub, width=9)
        _text(d, (33, int(h * 0.28)), "节日特别放送", 34, ink, "lm")
        _text(d, (32, int(h * 0.35)), "FESTIVAL PASS", 18, sub, "lm")
        _text(d, (180, int(h * 0.75)), "限时礼遇", 32, on)
        r = int(rng.integers(336, 351))
        t = int(rng.integers(21, 52))
        box = (r - int(rng.integers(80, 106)), t, r, t + int(rng.integers(29, 38)))
        # Composite a translucent capsule over the poster.
        glass = Image.new("RGBA", img.size)
        gd = ImageDraw.Draw(glass)
        gd.rounded_rectangle(box, 16, fill=(18, 18, 30, 158), outline=(255, 255, 255, 178), width=2)
        img.paste(glass, mask=glass.getchannel("A"))
        _text(
            ImageDraw.Draw(img),
            ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2),
            spec.dismiss_text,
            16,
            "white",
        )
        return img, _label(0, box, h)

    w = int(rng.integers(240, 305))
    ht = int(h * rng.uniform(0.26, 0.37) if spec.modal == "dialog" else h * rng.uniform(0.33, 0.49))
    x = (WIDTH - w) // 2 + int(rng.integers(-9, 10))
    y = (h - ht) // 2 + int(rng.integers(-25, 15))
    panel = (x, y, x + w, y + ht)
    d.rounded_rectangle((x + 4, y + 8, x + w + 4, y + ht + 8), 16, fill="#241C32")
    d.rounded_rectangle(panel, 16, fill=surface, outline=sub, width=2)
    if spec.modal == "dialog":
        _text(d, (x + w // 2, y + ht * 0.22), "开启专属礼遇", 25, ink)
        _text(d, (x + w // 2, y + ht * 0.40), "领取活动消息与到期提醒", 15, sub)
        d.rounded_rectangle((x + 33, y + ht * 0.52, x + w - 33, y + ht * 0.71), 17, fill=accent)
        _text(d, (x + w // 2, y + ht * 0.615), "立即开启", 16, on)
        cx, cy = x + w // 2, int(y + ht * 0.84)
        box = (cx - 52, cy - 15, cx + 52, cy + 15)
        _text(d, (cx, cy), spec.dismiss_text, 18, sub)
    else:
        d.polygon(
            [
                (x + 3, y + ht * 0.48),
                (x + w - 3, y + ht * 0.20),
                (x + w - 3, y + ht * 0.64),
                (x + 3, y + ht * 0.78),
            ],
            fill=accent,
        )
        _text(d, (x + 20, y + ht * 0.19), "惊喜福袋", 29, ink, "lm")
        _text(d, (x + w * 0.49, y + ht * 0.51), "¥ 88", 36, on)
        _text(d, (x + w // 2, y + ht * 0.85), "打开我的礼盒", 17, ink)
        size = int(rng.integers(30, 42))
        if spec.modal == "lower_cross":
            cx, cy = x + w // 2 + int(rng.integers(-7, 8)), y + ht + size // 2 + int(rng.integers(9, 26))
        else:
            cx, cy = x + w - int(rng.integers(13, 29)), y + int(rng.integers(14, 30))
        r = size // 2
        box = (cx - r, cy - r, cx + r, cy + r)
        d.ellipse(box, fill="#3C354A", outline="#F2E6D9", width=2)
        d.ellipse((cx - r + 4, cy - r + 4, cx + r - 4, cy + r - 4), outline=sub, width=1)
        k = round(r * 0.46)
        pen = int(rng.integers(2, 5))
        d.line((cx - k, cy - k, cx + k, cy + k), fill="white", width=pen)
        d.line((cx - k, cy + k, cx + k, cy - k), fill="white", width=pen)
    return img, _label(0, box, h)


def generate_frame(index, seed=OOD_SEED):
    """Return compressed bytes, normalized center-format annotations, and modal flag."""
    spec = frame_spec(index, seed)
    rng = np.random.default_rng([seed, index, 1])
    img, annotations = _page(spec, rng)
    if spec.modal:
        img, dismiss = _overlay(img, spec, rng)
        annotations = [dismiss]
    stream = io.BytesIO()
    if spec.encoding == "JPEG":
        img.save(stream, "JPEG", quality=int(rng.integers(71, 96)), subsampling=int(rng.integers(1, 3)))
    else:
        img.save(stream, "PNG", compress_level=2)
    return stream.getvalue(), annotations, bool(spec.modal)


def iter_frames(count=OOD_COUNT, seed=OOD_SEED, workers=0, start=0):
    render = partial(generate_frame, seed=seed)
    if workers <= 1:
        yield from map(render, range(start, start + count))
        return
    # Spawn keeps workers independent of the parent's CUDA context and ORT threads.
    chunk = max(32, workers * 16)
    with mp.get_context("spawn").Pool(workers) as pool:
        for first in range(start, start + count, chunk):
            yield from pool.map(render, range(first, min(first + chunk, start + count)), chunksize=4)

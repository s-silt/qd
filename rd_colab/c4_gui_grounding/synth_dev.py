"""Independent Pillow development set, fixed across epochs and used for calibration."""

import io
import os
import random
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

DEV_SEED = 61490281
DEV_COUNT = 800


@lru_cache(maxsize=24)
def _face(size):
    for file in filter(
        None,
        (
            os.getenv("C4_DEV_FONT"),
            "C:/Windows/Fonts/Dengb.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ),
    ):
        try:
            return ImageFont.truetype(
                file, size, index=2 if "Noto" in file and file.endswith(".ttc") else 0
            )
        except OSError:
            continue
    raise RuntimeError("Install fonts-noto-cjk or set C4_DEV_FONT to a CJK font.")


def generate_dev_frame(index):
    rng = random.Random(DEV_SEED + 104729 * index)
    slot = index * 7 % 10
    modal = slot < 6
    mode = (slot + index // 10) % 4
    page = rng.randrange(4) if modal else (slot - 6 + index // 10) % 4
    width, height = 384, rng.choice((704, 736, 816))
    bg, tile, ink, accent = rng.choice(
        (
            ("#DAE6E4", "#F7FBFA", "#264B49", "#398F88"),
            ("#DADBE6", "#F4F2FA", "#404057", "#8E6E99"),
            ("#ECDDD2", "#FFFAF1", "#514338", "#AA7158"),
            ("#55676F", "#70868B", "#F8FBFB", "#42626D"),
            ("#151A24", "#242B3A", "#EFF4FC", "#4B8BF5"),
            ("#1D1726", "#2C233B", "#F5EFFB", "#E06377"),
            ("#7D2628", "#2B1718", "#FCEFEB", "#F2B644"),
        )
    )
    img = Image.new("RGB", (width, height), bg)
    d = ImageDraw.Draw(img)

    def word(x, y, s, size=16, color=ink):
        d.text((x, y), s, fill=color, anchor="mm", font=_face(size))

    def label(c, r):
        x_min, t, rr, b = r
        return {
            "cls": c,
            "bbox": [
                (x_min + rr) / (2 * width),
                (t + b) / (2 * height),
                (rr - x_min) / width,
                (b - t) / height,
            ],
        }

    word(42, 16, "10:26", 13)
    d.line((319, 17, 333, 12, 333, 18), fill=ink, width=3)
    d.rounded_rectangle((345, 9, 368, 19), 3, outline=ink, width=2)
    rail = rng.random() < 0.27
    word(143 if rail else 83, 56, ("今日推荐", "任务手册", "领取记录", "我的生活")[page], 23)
    d.line((21, 87, 364, 87), fill=accent, width=2)
    hero_end = int(height * rng.uniform(0.27, 0.34))
    d.rounded_rectangle((18, 106, 366, hero_end), 14, fill=tile)
    d.polygon([(221, hero_end - 2), (329, 110), (361, 110), (361, hero_end - 2)], fill=accent)
    word(103, 139, "新一周的发现", 22)
    word(88, 172, "WEEKLY PICKS", 13)
    for j in range(5):
        x = 18 + 71 * j
        d.rounded_rectangle((x, hero_end + 12, x + 59, hero_end + 50), 8, fill=tile)
        word(x + 30, hero_end + 31, ("分类", "积分", "热榜", "消息", "设置")[j], 14)
    for j in range(3):
        y = int(height * 0.64) + j * 56
        if y + 46 > height - 76:
            break
        d.rectangle((19, y, 365, y + 46), fill=tile)
        d.ellipse((28, y + 7, 60, y + 39), fill=accent)
        word(132, y + 16, ("主题推荐", "近期消息", "精选好物")[j], 15)
        d.line((76, y + 32, 202, y + 32), fill=ink, width=1)

    n = rng.choice((4, 5))
    dest = rng.choice((3, n - 1))
    d.rectangle((0, height - 62, width, height), fill=tile)

    def person(x, y):
        d.ellipse((x - 5, y - 13, x + 5, y - 3), fill=ink)
        d.arc((x - 12, y, x + 12, y + 17), 180, 360, fill=ink, width=4)

    for j in range(n):
        x, y = int((j + 0.5) * width / n), height - 42
        if j == dest and not rail:
            person(x, y)
            word(x, y + 23, "我的主页", 12)
            nav = (x - 28, y - 15, x + 28, y + 32)
        else:
            d.regular_polygon((x, y, 9), n_sides=4 + j % 3, outline=ink)
            word(x, y + 22, ("首页", "资讯", "应用", "列表", "发现")[j], 12)
    if rail:
        d.rounded_rectangle((13, 31, 61, 78), 17, fill=tile)
        person(37, 55)
        word(38, 85, "主页", 11)
        nav = (12, 30, 63, 92)
    gt = [label(1, nav)]
    if page in (1, 2) or rng.random() < 0.47:
        done = page == 2
        style = 0 if done else rng.randrange(3)
        cx = rng.randint(146, 225) if style == 0 else rng.randint(60, 325)
        cy = int(height * rng.uniform(0.49, 0.61))
        w, h = (rng.randint(119, 179), rng.randint(39, 53)) if style == 0 else (59, 58)
        r = (cx - w // 2, cy - h // 2, cx + w // 2, cy + h // 2)
        color = "#858B90" if done else accent
        if style == 1:
            d.ellipse(r, fill=color)
        else:
            d.rounded_rectangle(r, 8 if style == 2 else h // 2, fill=color)
        ix, iy = (r[0] + 24, cy) if style == 0 else (cx, cy - 7)
        if done:
            d.line((ix - 10, iy, ix - 4, iy + 6, ix + 10, iy - 8), fill="white", width=4)
        elif style == 2:
            d.rectangle((ix - 10, iy - 9, ix + 10, iy + 10), outline="white", width=2)
            d.line((ix - 9, iy - 3, ix + 9, iy - 3), fill="white", width=3)
            for xx in (ix - 4, ix + 3):
                d.rectangle((xx, iy + 1, xx + 2, iy + 5), fill="white")
        else:
            d.ellipse((ix - 10, iy - 10, ix + 10, iy + 10), outline="white", width=3)
            d.line((ix, iy - 5, ix, iy + 5), fill="white", width=2)
        caption = (
            rng.choice(("已完成", "下次再来", "OK")) if done else rng.choice(("领积分", "签到有礼", "领取"))
        )
        word(
            cx + 12 if style == 0 else cx,
            cy if style == 0 else cy + 14,
            caption if style == 0 else ("+30" if style == 1 else "Day 2"),
            16 if style == 0 else 12,
            "white",
        )
        gt.append(label(3 if done else 2, r))

    if modal:
        alpha = rng.choice((rng.uniform(0.18, 0.36), rng.uniform(0.58, 0.70), rng.uniform(0.85, 0.90)))
        img = Image.blend(img, Image.new("RGB", img.size, "#161C24"), alpha)
        d = ImageDraw.Draw(img)
        if mode == 2:
            d.rectangle((0, 0, width, height), fill=accent)
            d.polygon(
                [(0, int(0.24 * height)), (width, int(0.56 * height)), (width, height), (0, height)],
                fill=tile,
            )
            word(width // 2, height * 0.60, "季节限定系列", 31)
            x, y = rng.randint(298, 326), rng.randint(38, 66)
            r = (x - 45, y - 16, x + 45, y + 16)
            d.rounded_rectangle(r, 16, fill="#36414C", outline="#DFE4E9")
            word(x, y, rng.choice(("略过", "跳过 3s", "Skip 2s")), 15, "white")
        else:
            w = rng.randint(251, 313)
            h = int(height * rng.uniform(0.28, 0.38) if mode == 3 else height * rng.uniform(0.34, 0.47))
            x_min = (width - w) // 2 + rng.randint(-10, 10)
            t = (height - h) // 2 + rng.randint(-24, 11)
            d.rounded_rectangle((x_min + 4, t + 6, x_min + w + 4, t + h + 6), 15, fill="#10151C")
            d.rounded_rectangle((x_min, t, x_min + w, t + h), 15, fill=tile, outline=accent, width=1)
            word(x_min + w // 2, t + h * 0.20, "参与有礼" if mode != 3 else "启用提醒", 25)
            if mode == 3:
                if index % 2 == 0:
                    d.rounded_rectangle(
                        (x_min + 32, t + h * 0.48, x_min + w - 32, t + h * 0.68), 18, fill=accent
                    )
                    word(x_min + w // 2, t + h * 0.58, "现在启用", 18, "white")
                    x, y = x_min + w // 2, int(t + h * 0.83)
                    word(x, y, rng.choice(("稍后处理", "我知道了", "残忍拒绝")), 17)
                    r = (x - 47, y - 15, x + 47, y + 15)
                else:
                    # Dual-button dialog footer
                    y = int(t + h * 0.80)
                    x = x_min + int(w * 0.28)
                    d.rounded_rectangle((x - 50, y - 17, x + 50, y + 17), 17, outline=ink, width=1)
                    word(x, y, rng.choice(("以后再说", "残忍拒绝")), 16)
                    x2 = x_min + int(w * 0.72)
                    d.rounded_rectangle((x2 - 50, y - 17, x2 + 50, y + 17), 17, fill=accent)
                    word(x2, y, "立即开启", 16, "white")
                    r = (x - 50, y - 17, x + 50, y + 17)
            else:
                d.rounded_rectangle(
                    (x_min + 17, t + h * 0.32, x_min + w - 17, t + h * 0.71), 12, fill=accent
                )
                word(x_min + w // 2, t + h * 0.52, "60 POINTS", 28, "white")
                word(x_min + w // 2, t + h * 0.87, "查看我的礼遇", 16)
                radius = rng.randint(14, 21)
                if mode == 0:
                    x, y = x_min + w // 2, t + h + radius + rng.randint(9, 20)
                elif index % 3 == 0:
                    # Above top-right corner of card
                    x, y = x_min + w - rng.randint(8, 18), t - radius - rng.randint(8, 18)
                else:
                    x, y = x_min + w - 20, t + 21
                r = (x - radius, y - radius, x + radius, y + radius)
                bare_x = (mode == 1) and (index % 3 == 1)
                if not bare_x:
                    d.ellipse(r, fill="#3D4652", outline="white", width=2)
                stroke_c = ink if bare_x else "white"
                for sign in (-1, 1):
                    d.line((x - 8, y + sign * 8, x + 8, y - sign * 8), fill=stroke_c, width=3)
        gt = [label(0, r)]
    buf = io.BytesIO()
    if index % 3:
        img.save(buf, "JPEG", quality=rng.randint(69, 92))
    else:
        img.save(buf, "PNG", compress_level=1)
    return buf.getvalue(), gt, modal

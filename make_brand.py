#!/usr/bin/env python3
"""Crit & Quip — pixellated brand kit generator.

Creates the channel art from scratch with a chunky 8-bit aesthetic:

  assets/logo_256.png         profile picture (YouTube channel image — 800x800 uploads fine)
  assets/logo_800.png         profile picture, upload size
  assets/banner_2560x1440.png channel banner (safe area in the middle)
  assets/banner_1546x423.png  banner safe-area crop (what shows on TV/desktop)
  assets/watermark_logo.png   transparent pixel logo for the video brand bug
  assets/wordmark.png         "@critandquip" pixel wordmark (transparent)

Run:  python make_brand.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
OUT = HERE / "assets"
OUT.mkdir(exist_ok=True)

# ---- palette (Studio theme: purple bg, gold, pink, teal) ----
BG0 = (18, 15, 34, 255)      # deep purple
BG1 = (28, 22, 52, 255)
GOLD = (255, 210, 63, 255)
GOLD_D = (196, 148, 28, 255)
PINK = (255, 95, 162, 255)
PINK_D = (176, 52, 104, 255)
TEAL = (111, 240, 210, 255)
TEAL_D = (44, 150, 128, 255)
WHITE = (245, 243, 255, 255)
DIM = (164, 159, 196, 255)
INK = (14, 12, 26, 255)

# ---- 8-bit icon: a pixel game controller "C&Q" badge ----
# 16x16 pixel art, one char per cell; '.' = transparent
ICON = [
    "................",
    "..####....####..",
    ".#qqqq#..#qqqq#.",
    "#qqqqqq##qqqqqq#",
    "#qqqqqqqqqqqqqq#",
    "#qq######qqqqqq#",
    "#q#pppppp#qqqqq#",
    "#q#pppppp#qqqqq#",
    "#qq######qqqqqq#",
    "#qqqqqqqqqqqqqq#",
    "#qqqq############",
    "#qqqqqqqqqqqqqq#",
    "#qqqq##qq##qqqq#",
    ".#qqqqqqqqqqqq#.",
    "..##############..",
    "................",
]
# The icon above is rough — replaced by the generated one below (procedural, crisp).


def pixel_canvas(w: int, h: int, bg=None) -> Image.Image:
    return Image.new("RGBA", (w, h), bg if bg is not None else (0, 0, 0, 0))


def draw_block_logo(size: int) -> Image.Image:
    """Square pixel-art avatar: chunky CRT monitor with a pixel 'C & Q' on screen."""
    S = 32  # logical pixels
    img = pixel_canvas(S, S)
    d = ImageDraw.Draw(img)

    # background: 2px checker in deep purple
    for y in range(S):
        for x in range(S):
            d.point((x, y), fill=BG0 if ((x // 2) + (y // 2)) % 2 == 0 else BG1)

    # antenna
    d.rectangle([15, 3, 16, 7], fill=WHITE)
    d.rectangle([15, 3, 16, 4], fill=PINK)
    d.rectangle([11, 5, 13, 6], fill=DIM)
    d.rectangle([18, 5, 20, 6], fill=DIM)

    # CRT shell
    d.rectangle([3, 8, 28, 28], fill=INK)
    d.rectangle([4, 9, 27, 27], fill=(44, 36, 84, 255))
    d.rectangle([3, 8, 28, 8], fill=GOLD)
    d.rectangle([3, 8, 3, 28], fill=GOLD)
    d.rectangle([28, 9, 28, 28], fill=GOLD_D)
    d.rectangle([4, 28, 28, 28], fill=GOLD_D)

    # screen (wide: 20x9 logical px)
    d.rectangle([6, 11, 25, 19], fill=(8, 16, 26, 255))
    d.rectangle([6, 11, 25, 11], fill=(26, 80, 82, 255))

    # pixel letters C & Q  (5x5)
    C = ["#####", "#....", "#....", "#....", "#####"]
    AMP = [".#.", "#.#", ".#.", "#.#", ".#."]
    Q = ["#####", "#...#", "#.#.#", "#..#.", "####."]
    def blit(pat, ox, oy, col):
        for r, line in enumerate(pat):
            for c, ch in enumerate(line):
                if ch == "#":
                    d.point((ox + c, oy + r), fill=col)
    blit(C, 7, 12, TEAL)
    blit(AMP, 13, 12, GOLD)
    blit(Q, 18, 12, PINK)

    # controls row under the screen
    d.rectangle([8, 22, 11, 23], fill=WHITE)        # d-pad horizontal
    d.rectangle([9, 21, 10, 24], fill=WHITE)        # d-pad vertical
    d.rectangle([18, 22, 19, 23], fill=PINK)        # A
    d.rectangle([21, 22, 22, 23], fill=TEAL)        # B

    # power LED
    d.point((5, 10), fill=PINK)
    d.point((6, 10), fill=GOLD)

    return img.resize((size, size), Image.NEAREST)


def pixel_text(text: str, px: int, color, font_path=r"C:\Windows\Fonts\consolab.ttf",
               shadow=(0, 0, 0, 200), shadow_off: int = 1) -> Image.Image:
    """Render text at a tiny logical size then nearest-upscale -> chunky pixel font."""
    f = ImageFont.truetype(font_path, px)
    bbox = f.getbbox(text)
    w, h = bbox[2] - bbox[0] + 4, bbox[3] - bbox[1] + 4
    # draw at logical size
    small = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ds = ImageDraw.Draw(small)
    if shadow:
        ds.text((2 - bbox[0] + shadow_off, 2 - bbox[1] + shadow_off), text, font=f, fill=shadow)
    ds.text((2 - bbox[0], 2 - bbox[1]), text, font=f, fill=color)
    return small


def make_avatar(size: int = 800) -> Image.Image:
    """Channel image: 32x32 pixel CRT logo on a purple field, upscaled nearest-neighbour."""
    base = draw_block_logo(size)
    return base


def make_wordmark(text: str = "@critandquip", px: int = 10, scale: int = 3) -> Image.Image:
    """Pixel wordmark for the video brand bug (transparent)."""
    # render at logical size then nearest-upscale -> chunky pixel glyphs
    small = pixel_text(text, px, WHITE, shadow=(0, 0, 0, 235))
    return small.resize((small.width * scale, small.height * scale), Image.NEAREST)


def make_watermark_logo(height: int = 96) -> Image.Image:
    """Transparent pixel logo (icon + handle) for the top-left brand bug."""
    icon = draw_block_logo(height)
    wm = make_wordmark("@critandquip", px=10, scale=max(2, height // 26))
    w = icon.width + 16 + wm.width
    h = max(icon.height, wm.height)
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.alpha_composite(icon, (0, (h - icon.height) // 2))
    out.alpha_composite(wm, (icon.width + 16, (h - wm.height) // 2))
    return out


def make_banner() -> Image.Image:
    """YouTube channel banner 2560x1440 (8-bit arcade title screen).
    Everything important sits inside the 1546x423 safe area: x 507..2053, y 508..931."""
    W, H = 2560, 1440
    img = pixel_canvas(W, H, BG0)
    d = ImageDraw.Draw(img)
    P = 8

    # vertical banded gradient
    for y in range(0, H, P):
        t = y / H
        d.rectangle([0, y, W, y + P], fill=(int(14 + 30 * t), int(11 + 20 * t), int(26 + 48 * t), 255))

    # retro sun behind the safe area (centred, mostly inside the 423px band)
    cx, cy, R = W // 2, 700, 210
    for y in range(cy - R, cy + R, P):
        for x in range(cx - R, cx + R, P):
            if (x - cx) ** 2 + (y - cy) ** 2 <= R ** 2:
                if y < cy + 30:
                    col = (150, 84, 52, 255) if (y // (2 * P)) % 2 == 0 else (128, 70, 46, 255)
                else:
                    col = (150, 44, 92, 255) if (y // P) % 2 == 0 else (118, 36, 78, 255)
                d.rectangle([x, y, x + P - 1, y + P - 1], fill=col)
    for i in range(2):
        yy = cy + 50 + i * 34
        d.rectangle([cx - R, yy, cx + R, yy + 8], fill=(20, 14, 38, 255))

    # pixel hills along the bottom
    for x in range(0, W, P):
        h = int(80 + 50 * abs(((x // 160) % 3) - 1))
        for y in range(H - h, H, P):
            d.rectangle([x, y, x + P - 1, y + P - 1], fill=(22, 64, 72, 255) if (x // P) % 2 == 0 else (18, 52, 60, 255))

    # stars
    import random
    rnd = random.Random(7)
    for _ in range(60):
        sx = rnd.randrange(0, W // 16) * 16
        sy = rnd.randrange(0, 460 // 16) * 16
        c = rnd.choice([WHITE, GOLD, TEAL, PINK])
        d.rectangle([sx, sy, sx + 8, sy + 8], fill=c)

    # logo: 250px, placed at the left edge of the safe area (x=540, vertically centred)
    logo = draw_block_logo(250)
    img.alpha_composite(logo, (540, 508 + (423 - 250) // 2))

    # pixel title, sized to fit the right side of the safe area (x 820 .. 2020)
    def big_pixel_text(txt, px, color):
        f = ImageFont.truetype(r"C:\Windows\Fonts\consolab.ttf", px)
        bb = f.getbbox(txt)
        tw, th = bb[2] - bb[0] + 8, bb[3] - bb[1] + 8
        sm = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sm)
        sd.text((4 - bb[0] + 2, 4 - bb[1] + 2), txt, font=f, fill=(0, 0, 0, 235))
        sd.text((4 - bb[0], 4 - bb[1]), txt, font=f, fill=color)
        return sm

    t1 = big_pixel_text("CRIT & QUIP", 30, GOLD)
    scale = 5
    t1 = t1.resize((t1.width * scale, t1.height * scale), Image.NEAREST)  # ~ 750 x 250
    tx = 830
    ty = 508 + (423 - 250 - 60) // 2
    img.alpha_composite(t1, (tx, ty))

    sub = pixel_text("ONE IDEA  ·  ONE CLIP  ·  EVERY DAY", px=10, color=TEAL, shadow=(0, 0, 0, 220))
    sub = sub.resize((sub.width * 2, sub.height * 2), Image.NEAREST)
    img.alpha_composite(sub, (tx + 4, ty + 250))

    # arcade frame top/bottom
    for i in range(0, W, 32):
        d.rectangle([i, 0, i + 15, 16], fill=GOLD_D)
        d.rectangle([i + 16, 0, i + 31, 16], fill=INK)
        d.rectangle([i, H - 16, i + 15, H], fill=GOLD_D)
        d.rectangle([i + 16, H - 16, i + 31, H], fill=INK)
    return img


def main() -> int:
    logo = make_avatar(800)
    logo.resize((256, 256), Image.LANCZOS).save(OUT / "logo_256.png")
    logo.save(OUT / "logo_800.png")

    wm = make_watermark_logo(96)
    wm.save(OUT / "watermark_logo.png")

    word = make_wordmark("@critandquip", px=10, scale=4)
    word.save(OUT / "wordmark.png")

    banner = make_banner()
    banner.save(OUT / "banner_2560x1440.png")
    # YouTube "safe" preview crop (1546x423 centred)
    sx = (2560 - 1546) // 2
    sy = (1440 - 423) // 2
    banner.crop((sx, sy, sx + 1546, sy + 423)).save(OUT / "banner_1546x423.png")

    for f in sorted(OUT.glob("*.png")):
        print(f"{f.name:26s} {f.stat().st_size//1024:5d} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

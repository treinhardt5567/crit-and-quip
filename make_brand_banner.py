#!/usr/bin/env python3
"""Crit & Quip — channel banner v2: the scissors cut.

Concept: a long accordion-folded paper strip runs across the banner. On the
left of the pixel scissors it reads CLIP; the scissors are mid-snip along the
cut line; on the right the SAME paper continues and reads CRIT & QUIP — the
clipped word folds away into the brand name.

Mooninite-dark palette (space black + stars), brand gold/teal/pink accents,
gold arcade frame top/bottom. Safe area (1546x423 centred) holds the strip.

Outputs (assets/):
  banner_2560x1440.png
  banner_1546x423.png   (safe-area crop, what desktop/TV shows)

Run:  python make_brand_banner.py
"""
from __future__ import annotations

import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
OUT = HERE / "assets"
OUT.mkdir(exist_ok=True)

# ---- palette ----
SPACE = (10, 10, 22)
INK = (8, 8, 16)
GOLD = (255, 205, 66)
GOLD_D = (170, 124, 24)
PINK = (255, 95, 162)
TEAL = (111, 240, 210)
WHITE = (245, 243, 255)
PAPER = (240, 238, 250)
PAPER_SH = (196, 194, 214)
SILVER = (216, 220, 232)

W, H = 2560, 1440
P = 8                       # pixel size for chunky rendering


def pixel_text(text: str, px: int, color, font_path=r"C:\Windows\Fonts\consolab.ttf",
               shadow=(0, 0, 0, 220), shadow_off: int = 2):
    f = ImageFont.truetype(font_path, px)
    bb = f.getbbox(text)
    tw, th = bb[2] - bb[0] + 8, bb[3] - bb[1] + 8
    sm = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sm)
    if shadow:
        sd.text((4 - bb[0] + shadow_off, 4 - bb[1] + shadow_off), text, font=f, fill=shadow)
    sd.text((4 - bb[0], 4 - bb[1]), text, font=f, fill=color)
    return sm


def make_scissors(scale: int) -> Image.Image:
    """The pin's pixel scissors, V-open pointing down, bigger for the banner."""
    SCW = 15
    scc = Image.new("RGBA", (SCW, SCW), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scc)

    def sstep(x1, y1, x2, y2, col, w=2):
        n = int(max(abs(x2 - x1), abs(y2 - y1))) * 2 + 1
        for i in range(n + 1):
            x = x1 + (x2 - x1) * i / n
            y = y1 + (y2 - y1) * i / n
            sd.rectangle([x, y, x + w - 1, y + w - 1], fill=col + (255,))

    PV = (7, 7)
    sstep(PV[0], PV[1], 1, 14, SILVER, w=2)
    sstep(PV[0] - 1, PV[1], 13, 14, SILVER, w=2)

    def sring(cx, cy):
        sd.rectangle([cx - 2, cy - 2, cx + 1, cy + 1], outline=PINK + (255,), width=1)

    sring(3, 2)
    sring(11, 2)
    sstep(4, 4, 6, 6, PINK, w=1)
    sstep(10, 4, 8, 6, PINK, w=1)
    sd.rectangle([6, 6, 8, 8], fill=GOLD + (255,))
    sd.point((7, 7), fill=INK + (255,))

    import numpy as np
    a = np.array(scc.split()[3])
    grow = np.zeros_like(a)
    grow[1:, :] |= a[:-1, :]
    grow[:-1, :] |= a[1:, :]
    grow[:, 1:] |= a[:, :-1]
    grow[:, :-1] |= a[:, 1:]
    outline = (grow > 0) & (a == 0)
    out = Image.new("RGBA", (SCW, SCW), (0, 0, 0, 0))
    od = ImageDraw.Draw(out)
    for r in range(SCW):
        for c in range(SCW):
            if outline[r, c]:
                od.point((c, r), fill=INK + (255,))
    for r in range(SCW):
        for c in range(SCW):
            if a[r, c] > 0:
                out.putpixel((c, r), scc.getpixel((c, r)))
    return out.resize((SCW * scale, SCW * scale), Image.NEAREST)


def draw_folded_strip(img: Image.Image, y0: int, y1: int, x0: int, x1: int):
    """Accordion-folded paper strip: alternating panel shading, crease lines,
    perforated zigzag ends, drop shadow under the strip."""
    d = ImageDraw.Draw(img)
    hgt = y1 - y0

    # drop shadow
    sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rectangle([x0 + 14, y0 + 18, x1 + 14, y1 + 18], fill=(0, 0, 0, 150))
    sh = sh.filter(ImageFilter.GaussianBlur(10))
    img.alpha_composite(sh)

    # paper base
    d.rectangle([x0, y0, x1, y1], fill=PAPER + (255,))

    # accordion panels: alternate light/shade, crease between
    panel = 150
    x = x0
    i = 0
    while x < x1:
        x2 = min(x + panel, x1)
        if i % 2 == 1:
            d.rectangle([x, y0, x2 - 1, y1], fill=PAPER_SH + (70,))
        # crease
        d.rectangle([x2 - 2, y0, x2, y1], fill=(120, 118, 140, 90))
        x = x2
        i += 1

    # top highlight + bottom shade (light from above)
    d.rectangle([x0, y0, x1, y0 + 6], fill=(255, 255, 255, 160))
    d.rectangle([x0, y1 - 6, x1, y1], fill=(90, 88, 110, 140))

    # perforated zigzag ends (left & right)
    tooth = 22
    for yy in range(y0, y1, tooth * 2):
        d.polygon([(x0, yy), (x0 - tooth, yy + tooth), (x0, yy + tooth * 2)],
                  fill=SPACE + (255,))
        d.polygon([(x1, yy + tooth), (x1 + tooth, yy + tooth * 2), (x1, yy + tooth * 2)],
                  fill=SPACE + (255,))
    return img


def main() -> int:
    img = Image.new("RGBA", (W, H), SPACE + (255,))
    d = ImageDraw.Draw(img)

    # ---- stars ----
    rnd = random.Random(21)
    for _ in range(90):
        sx, sy = rnd.randrange(0, W), rnd.randrange(0, H)
        c = rnd.choice([WHITE, TEAL, PINK, GOLD])
        r = rnd.choice([3, 4, 6])
        d.rectangle([sx, sy, sx + r, sy + r], fill=c + (150 + rnd.randrange(0, 100),))

    # ---- gold arcade frame top/bottom ----
    for i in range(0, W, 32):
        d.rectangle([i, 0, i + 15, 16], fill=GOLD_D + (255,))
        d.rectangle([i + 16, 0, i + 16 + 15, 16], fill=INK + (255,))
        d.rectangle([i, H - 16, i + 15, H], fill=GOLD_D + (255,))
        d.rectangle([i + 16, H - 16, i + 16 + 15, H], fill=INK + (255,))

    # ---- geometry: everything readable inside the 1546x423 safe band ----
    SAFE_L, SAFE_R = 560, 2000          # text must stay inside this column range
    y0, y1 = 620, 830                    # strip 210px tall, centred in the band
    cy = (y0 + y1) // 2
    x0, x1 = 180, W - 180
    draw_folded_strip(img, y0, y1, x0, x1)

    # ---- scissors first (they define the centre gap) ----
    scissors = make_scissors(22)
    scw, sch = scissors.width, scissors.height
    scx = (SAFE_L + SAFE_R) // 2 - scw // 2
    # blades point down; sink the blade tips ~40px past the cut line
    scy = cy + 45 - sch
    img.alpha_composite(scissors, (scx, scy))
    gap_l = scx - 60
    gap_r = scx + scw + 60

    # ---- the cut line: dashed through the strip, gap at the scissors ----
    cy2 = cy
    dash, gap = 30, 20
    x = x0 + 30
    while x < x1 - 30:
        if not (scx - 120 < x < scx + scw + 120):
            d.rectangle([x, cy2 - 3, x + dash, cy2 + 3], fill=INK + (110,))
        x += dash + gap

    # ---- left text: CLIP, letters individually jittered (loose cut paper) ----
    letters = ["C", "L", "I", "P"]
    jitters = [0, 8, -6, 12]

    def clip_tiles(scale):
        out = []
        for ch in letters:
            tl = pixel_text(ch, 34, INK + (255,), shadow=None)
            tl = tl.resize((tl.width * scale, tl.height * scale), Image.NEAREST)
            out.append(tl)
        return out

    sc = 5
    tiles = clip_tiles(sc)
    clip_w = sum(t.width for t in tiles) + 24 * (len(tiles) - 1)
    # fit: word must start at or right of the safe left edge
    min_lx = (W - 1546) // 2 + 40
    avail = gap_l - 40 - min_lx
    if clip_w > avail:
        sc = max(2, int(sc * avail / clip_w))
        tiles = clip_tiles(sc)
        clip_w = sum(t.width for t in tiles) + 24 * (len(tiles) - 1)
    jit = [int(j * sc / 5) for j in jitters]
    lx = gap_l - 40 - clip_w
    for t, j in zip(tiles, jit):
        img.alpha_composite(t, (lx, cy - t.height // 2 + j))
        lx += t.width + 24

    # ---- right text: CRIT & QUIP ----
    tr = pixel_text("CRIT & QUIP", 34, INK + (255,), shadow=None)
    tr = tr.resize((tr.width * sc, tr.height * sc), Image.NEAREST)
    # fit check: shrink until it fits between scissors and safe right edge
    room = SAFE_R - gap_r - 30
    if tr.width > room:
        ns = max(2, int(sc * room / tr.width))
        tr = pixel_text("CRIT & QUIP", 34, INK + (255,), shadow=None)
        tr = tr.resize((tr.width * ns, tr.height * ns), Image.NEAREST)
    img.alpha_composite(tr, (gap_r + 20, cy - tr.height // 2))


    # ---- snip sparks where the blades meet the paper ----
    blade_y = cy + 10
    for (ox, oy, col) in ((-70, -14, PINK), (60, -26, WHITE), (-30, 30, TEAL),
                          (95, 22, PINK), (20, -52, GOLD)):
        d.rectangle([scx + scw // 2 + ox, blade_y + oy, scx + scw // 2 + ox + 14,
                     blade_y + oy + 14], fill=col + (230,))

    # ---- subtitle + handle under the strip ----
    sub = pixel_text("ONE IDEA  ·  ONE CLIP  ·  EVERY DAY", 11, TEAL + (255,),
                     shadow=(0, 0, 0, 220))
    sub = sub.resize((sub.width * 3, sub.height * 3), Image.NEAREST)
    img.alpha_composite(sub, (W // 2 - sub.width // 2, y1 + 70))

    handle = pixel_text("@critandquip", 10, WHITE + (255,), shadow=(0, 0, 0, 220))
    handle = handle.resize((handle.width * 2, handle.height * 2), Image.NEAREST)
    img.alpha_composite(handle, (W // 2 - handle.width // 2, y1 + 70 + sub.height + 24))

    # ---- save ----
    banner = img.convert("RGB")
    banner.save(OUT / "banner_2560x1440.png")
    sx = (W - 1546) // 2
    sy = (H - 423) // 2
    banner.crop((sx, sy, sx + 1546, sy + 423)).save(OUT / "banner_1546x423.png")
    print("banner_2560x1440.png + banner_1546x423.png written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
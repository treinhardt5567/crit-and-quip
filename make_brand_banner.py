#!/usr/bin/env python3
"""Crit & Quip — channel banner v3: Player One, low-angle hero shot.

Player One silhouette — drawn from a LOW camera angle looking up (small head,
huge shoulders/legs, arms folded across the chest) — backlit by the gold sun
disc, same Mooninite-dark palette as the pin: space black, gold, pink, teal.

Supersampled 2x and Lanczos-downsampled for HD smooth gradients.

Outputs (assets/):
  banner_2560x1440.png
  banner_1546x423.png   (safe-area crop)

Run:  python make_brand_banner.py
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
OUT = HERE / "assets"
OUT.mkdir(exist_ok=True)

# ---- palette (same as the pin) ----
SPACE = (8, 8, 18)
INK = (6, 6, 14)
BODY = (24, 24, 48)          # silhouette fill
ARM = (34, 34, 64)           # folded arms, a shade lighter
GOLD = (255, 205, 66)
GOLD_HI = (255, 232, 150)
GOLD_D = (150, 104, 20)
PINK = (255, 95, 162)
TEAL = (111, 240, 210)
WHITE = (245, 243, 255)

W, H = 2560, 1440
SS = 2                        # supersample
SW, SH = W * SS, H * SS       # canvas dims (must match banner aspect!)


def _gradient_sky(d: ImageDraw.ImageDraw):
    for yy in range(SH):
        t = yy / SH
        # deep purple at top fading to space black, slight lift at horizon
        r = int(20 - 14 * t)
        g = int(16 - 10 * t)
        b = int(44 - 28 * t)
        d.line([(0, yy), (SW, yy)], fill=(max(r, 6), max(g, 6), max(b, 12), 255))


def _glow_disc(cx, cy, r):
    """Smooth gold sun disc + halo, drawn additively into an RGBA layer."""
    layer = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    yy, xx = np.mgrid[0:SH, 0:SW].astype(np.float32)
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    # disc with soft edge
    disc_a = np.clip((r - dist) / (r * 0.10), 0, 1) * 255
    # halo
    halo_a = np.clip(1 - dist / (r * 2.4), 0, 1) ** 2 * 110
    a = np.clip(disc_a + halo_a, 0, 255).astype(np.uint8)
    col = np.zeros((SH, SW, 4), np.uint8)
    # warmer core, deeper gold at rim
    tt = np.clip(dist / r, 0, 1)[..., None]
    for ch, (hi, lo) in enumerate(zip(GOLD_HI, GOLD)):
        col[..., ch] = (hi + (lo - hi) * tt[..., 0]).astype(np.uint8)
    col[..., 3] = a
    return Image.fromarray(col)


def capsule(d, x1, y1, x2, y2, w, fill, outline=INK, ow=0):
    """Thick rounded bar (capsule) with optional outline."""
    k = SS
    if ow:
        d.line([x1 * k, y1 * k, x2 * k, y2 * k], fill=outline + (255,),
               width=int((w + ow) * k))
        for (px, py) in ((x1, y1), (x2, y2)):
            r = (w + ow) / 2 * k
            d.ellipse([px * k - r, py * k - r, px * k + r, py * k + r],
                      fill=outline + (255,))
    d.line([x1 * k, y1 * k, x2 * k, y2 * k], fill=fill + (255,),
           width=int(w * k))
    for (px, py) in ((x1, y1), (x2, y2)):
        r = w / 2 * k
        d.ellipse([px * k - r, py * k - r, px * k + r, py * k + r],
                  fill=fill + (255,))


def _catmull(pts, samples=10):
    """Catmull-Rom spline through pts -> dense smooth polyline."""
    out = []
    P = [pts[0]] + list(pts) + [pts[-1]]
    for i in range(len(P) - 3):
        p0, p1, p2, p3 = P[i], P[i + 1], P[i + 2], P[i + 3]
        for s in range(samples):
            t = s / samples
            t2, t3 = t * t, t * t * t
            x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t
                       + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
                       + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
            y = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t
                       + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
                       + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
            out.append((x, y))
    out.append(pts[-1])
    return out


def _silhouette(hx: int) -> Image.Image:
    """Player One, low camera angle, arms folded — human silhouette.

    Built from ONE continuous anatomical outline (7.5-head canon with heroic
    proportions and low-angle foreshortening: head small & high, shoulders
    ~2 heads wide, deltoid flowing into the upper arm, V-taper waist), then
    smoothed with a Catmull-Rom spline so the curves are human, not angular.
    """
    img = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    k = SS

    # right-side profile control points: (dx from centre, y)
    profile = [
        (0, 500),        # cap crown
        (42, 508),       # cap dome
        (72, 540),       # cap side
        (100, 560),      # brim bump (seen from below)
        (70, 586),       # under the brim
        (54, 606),       # temple
        (52, 636),       # jaw / chin
        (44, 664),       # neck
        (50, 686),
        (122, 714),      # trapezius slope
        (182, 738),      # shoulder
        (214, 782),      # deltoid cap (widest torso point)
        (186, 862),      # side of chest, tucks behind the arm
        (168, 952),
        (150, 1022),     # waist below the arms
        (146, 1064),     # waist pinch
        (152, 1108),     # hip
        (162, 1216),     # thigh
        (172, 1352),
        (180, 1480),     # outer bottom (crops)
        (62, 1480),      # inner bottom
        (46, 1332),      # inner thigh
        (30, 1244),
        (0, 1222),       # crotch notch
    ]
    # mirror the right profile to the left (smooth, closed loop)
    left = [(-dx, y) for (dx, y) in reversed(profile[1:-1]) if dx != 0]
    ctrl = profile + left

    # smooth the closed loop: wrap the ends so the crotch & crown stay soft
    loop = ctrl + [ctrl[0], ctrl[1]]
    smooth = _catmull([(x + hx, y) for (x, y) in loop], samples=8)
    pts = [(x * k, y * k) for (x, y) in smooth[:-2]]

    # torso outline only reaches the deltoid; arms are separate overlays
    d.polygon(pts, fill=BODY + (255,))
    d.line(pts + [pts[0]], fill=INK + (255,), width=int(12 * k), joint="curve")

    # ---- brim underside line: separates cap from face ----
    d.arc([(hx - 100) * k, 544 * k, (hx + 100) * k, 618 * k],
          start=20, end=160, fill=INK + (255,), width=int(9 * k))

    # ---- upper arms: separate capsules from the deltoid down to the elbow,
    # each with its own ink outline so it reads apart from the torso ----
    def limb(x1, y1, x2, y2, w):
        capsule(d, x1, y1, x2, y2, w, ARM, ow=12)

    # upper arms: shoulder joint -> elbow, slightly thicker than the forearm
    limb(hx + 200, 760, hx + 176, 966, 82)   # right upper arm
    limb(hx - 200, 760, hx - 176, 966, 82)   # left upper arm

    # ---- crossed forearms: near-horizontal at chest height, ~0.8x upper-arm
    # width, reaching ACROSS to the opposite upper arm (full arm span) ----
    limb(hx + 176, 952, hx - 150, 878, 66)   # right forearm (under)
    limb(hx - 176, 952, hx + 150, 878, 66)   # left forearm (over)

    # hands tucked at the far biceps (just past the forearm ends)
    d.ellipse([(hx - 176) * k, 852 * k, (hx - 124) * k, 904 * k], fill=ARM + (255,))
    d.ellipse([(hx + 124) * k, 852 * k, (hx + 176) * k, 904 * k], fill=ARM + (255,))

    return img


def _rim_light(sil: Image.Image) -> Image.Image:
    """Gold rim on top-left edges, faint pink kick on bottom-right."""
    a = np.array(sil.split()[3])
    o = int(5 * SS)
    up = np.zeros_like(a)
    dn = np.zeros_like(a)
    up[o:, o:] = a[:-o, :-o]           # lit from top-left
    dn[:-o, :-o] = a[o:, o:]           # bounced from bottom-right
    out = Image.new("RGBA", sil.size, (0, 0, 0, 0))
    gold = ((up > 235) & (a < 40)).astype(np.uint8)
    pink = ((dn > 235) & (a < 40)).astype(np.uint8)
    g = np.zeros((*a.shape, 4), np.uint8)
    g[gold == 1] = (*GOLD, 210)
    p = np.zeros((*a.shape, 4), np.uint8)
    p[pink == 1] = (*PINK, 130)
    out = Image.alpha_composite(out, Image.fromarray(g))
    out = Image.alpha_composite(out, Image.fromarray(p))
    return out.filter(ImageFilter.GaussianBlur(SS * 0.6))


def pixel_text(text: str, px: int, color, font_path=r"C:\Windows\Fonts\consolab.ttf",
               shadow=None, shadow_off=2):
    f = ImageFont.truetype(font_path, px)
    bb = f.getbbox(text)
    tw, th = bb[2] - bb[0] + 8, bb[3] - bb[1] + 8
    sm = Image.new("RGBA", (tw * SS, th * SS), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sm)
    f2 = ImageFont.truetype(font_path, px * SS)
    if shadow:
        sd.text(((4 - bb[0] + shadow_off) * SS, (4 - bb[1] + shadow_off) * SS),
                text, font=f2, fill=shadow)
    sd.text(((4 - bb[0]) * SS, (4 - bb[1]) * SS), text, font=f2, fill=color)
    return sm


def main() -> int:
    img = Image.new("RGBA", (SW, SH), SPACE + (255,))
    d = ImageDraw.Draw(img)
    _gradient_sky(d)

    hx = 1780                            # hero centre (2560-space)

    # ---- gold sun disc behind the hero ----
    img.alpha_composite(_glow_disc(hx * SS, 800 * SS, 470 * SS))

    # ---- sparse stars, kept off the hero and title columns ----
    rnd = np.random.default_rng(7)
    d = ImageDraw.Draw(img)
    for _ in range(70):
        sx, sy = rnd.uniform(60, W - 60), rnd.uniform(40, H - 40)
        if 1300 < sx < 2260 and 200 < sy < 1300:
            continue
        if 520 < sx < 1500 and 480 < sy < 1000:
            continue
        r = float(rnd.choice([2.4, 3.2, 4.2]))
        a = int(rnd.integers(90, 190))
        c = rnd.choice([WHITE, TEAL, PINK])
        d.rectangle([sx * SS - r * SS, sy * SS - r * SS,
                     sx * SS + r * SS, sy * SS + r * SS],
                    fill=tuple(int(v) for v in c) + (a,))

    # ---- hero silhouette with rim lighting ----
    sil = _silhouette(hx)
    rim = _rim_light(sil)
    hero = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    hero.alpha_composite(sil)
    hero.alpha_composite(rim)
    img.alpha_composite(hero)

    # ---- wordmark, left of the hero, inside the safe band ----
    cy = 720
    line1 = pixel_text("CRIT & QUIP", 44, GOLD + (255,),
                       shadow=PINK + (255,), shadow_off=3)
    room = 1380 - 580
    if line1.width > room * SS:
        pass  # width already includes SS; scale down via font size below
    # chromatic stack: teal ghost left, pink ghost right, gold on top
    ghost_t = pixel_text("CRIT & QUIP", 44, TEAL + (160,), shadow=None)
    ghost_p = pixel_text("CRIT & QUIP", 44, PINK + (160,), shadow=None)
    top = pixel_text("CRIT & QUIP", 44, GOLD + (255,), shadow=None)
    if top.width > room * SS:
        shrink = (room * SS) / top.width
        def rs(im):
            return im.resize((max(1, int(im.width * shrink)),
                              max(1, int(im.height * shrink))), Image.LANCZOS)
        ghost_t, ghost_p, top = rs(ghost_t), rs(ghost_p), rs(top)
    tx, ty = 580 * SS, cy * SS - top.height // 2
    img.alpha_composite(ghost_t, (int(tx - 5 * SS), int(ty)))
    img.alpha_composite(ghost_p, (int(tx + 5 * SS), int(ty)))
    img.alpha_composite(top, (int(tx), int(ty)))

    # teal underline chip under the wordmark
    chip_y = ty + top.height + 14 * SS
    d.rectangle([tx, chip_y, tx + top.width, chip_y + 10 * SS],
                fill=TEAL + (255,))

    # ---- subtitle + handle (mobile-visible, below the safe band) ----
    sub = pixel_text("ONE IDEA  ·  ONE CLIP  ·  EVERY DAY", 13, TEAL + (255,))
    img.alpha_composite(sub, (W * SS // 2 - sub.width // 2, 1000 * SS))
    handle = pixel_text("@critandquip", 12, WHITE + (255,),
                        shadow=(0, 0, 0, 220), shadow_off=2)
    img.alpha_composite(handle, (W * SS // 2 - handle.width // 2, 1064 * SS))

    # ---- gold arcade frame top/bottom ----
    for i in range(0, SW, 32 * SS):
        d.rectangle([i, 0, i + 15 * SS, 16 * SS], fill=GOLD_D + (255,))
        d.rectangle([i + 16 * SS, 0, i + 31 * SS, 16 * SS], fill=INK + (255,))
        d.rectangle([i, SH - 16 * SS, i + 15 * SS, SH], fill=GOLD_D + (255,))
        d.rectangle([i + 16 * SS, SH - 16 * SS, i + 31 * SS, SH], fill=INK + (255,))

    # ---- downsample + save ----
    banner = img.convert("RGB").resize((W, H), Image.LANCZOS)
    banner.save(OUT / "banner_2560x1440.png")
    sx = (W - 1546) // 2
    sy = (H - 423) // 2
    banner.crop((sx, sy, sx + 1546, sy + 423)).save(OUT / "banner_1546x423.png")
    print("banner_2560x1440.png + banner_1546x423.png written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
#!/usr/bin/env python3
"""Crit & Quip — HD neo-modern embossed pin (v5).

Everything is drawn at 4x and Lanczos-downsampled: no chunky pixels, just
smooth edges, soft gradients and visible lighting.

Layers (back to front):
  1. soft ambient drop shadow
  2. gold rim — angle-based metal shading + torus bevel + specular streak
  3. space field — diagonal radial gradient (light top-left), sparse stars
  4. emblem — smooth CRT monitor: gradient shell, gold bezel, dark screen
     with two soft-glow amber eyes, slim controls
  5. scissors — silver gradient blades, pink ring handles, gold rivet,
     biting the monitor's bottom-right corner
  6. emboss pass — deep soft shadow + top-left rim light on the emblem
  7. cabochon dome — broad gloss sweep + inner shadow ring + bounce light

Outputs (assets/): logo_3d_800.png, logo_3d_256.png, pin_preview.png
Run: python make_brand_3d.py
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
OUT = HERE / "assets"
OUT.mkdir(exist_ok=True)

SS = 4                     # supersample factor (HD)
BASE = 800
S = BASE * SS

# ---- Mooninite palette, refined for gradients ----
INK = (10, 10, 20)
FIELD_HI = (34, 32, 60)    # lit corner of the enamel
FIELD_LO = (9, 9, 20)      # shadow corner
BODY_HI = (74, 78, 116)
BODY_LO = (34, 36, 62)
GOLD_HI = (255, 228, 130)
GOLD = (244, 194, 64)
GOLD_LO = (150, 104, 20)
EYE_HI = (255, 244, 190)
EYE = (255, 205, 64)
EYE_LO = (214, 140, 24)
PINK = (255, 95, 162)
TEAL = (111, 240, 210)
WHITE = (245, 243, 255)
SILVER_HI = (246, 248, 252)
SILVER = (198, 204, 218)
SILVER_LO = (120, 128, 148)


def _lerp(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def rr(d: ImageDraw.ImageDraw, box, r, **kw):
    d.rounded_rectangle(box, radius=r, **kw)


# --------------------------------------------------------------------------
def draw_emblem(size: int) -> Image.Image:
    """Smooth CRT monitor emblem on transparent bg, `size` px square."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = size / 100.0                      # unit = 1% of canvas

    # ---- antenna: slim silver mast + pink ball tip ----
    d.rounded_rectangle([48.6 * u, 8 * u, 51.4 * u, 17 * u], radius=1.4 * u,
                        fill=SILVER + (255,))
    d.ellipse([46.4 * u, 4.6 * u, 53.6 * u, 11.8 * u], outline=INK + (255,),
              width=int(1.2 * u))
    d.ellipse([47 * u, 5.2 * u, 53 * u, 11.2 * u], fill=PINK + (255,))
    d.ellipse([48.4 * u, 6.2 * u, 50.8 * u, 8.6 * u], fill=(255, 176, 212, 235))

    # ---- monitor body: vertical gradient shell ----
    bx0, by0, bx1, by1 = 12 * u, 16 * u, 88 * u, 88 * u
    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for yy in range(int(by0), int(by1) + 1):
        t = (yy - by0) / (by1 - by0)
        gd.line([(0, yy), (size, yy)], fill=_lerp(BODY_HI, BODY_LO, t) + (255,))
    body_mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(body_mask).rounded_rectangle([bx0, by0, bx1, by1],
                                                radius=7 * u, fill=255)
    img.paste(grad, (0, 0), body_mask)
    d = ImageDraw.Draw(img)
    # dark outline
    d.rounded_rectangle([bx0, by0, bx1, by1], radius=7 * u,
                        outline=INK + (255,), width=int(1.6 * u))

    # ---- gold bezel (gradient stroke: light top, dark bottom) ----
    ins = 3.2 * u
    sx0, sy0, sx1, sy1 = bx0 + ins, by0 + ins, bx1 - ins, by1 - ins
    bez = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bez)
    for i in range(int(1.8 * u), 0, -1):
        t = i / (1.8 * u)
        col = _lerp(GOLD_HI, GOLD_LO, t)
        bd.rounded_rectangle([sx0 - i, sy0 - i, sx1 + i, sy1 + i],
                             radius=5 * u + i, outline=col + (255,), width=1)
    img.alpha_composite(bez)
    d = ImageDraw.Draw(img)

    # ---- screen: near-black inset with inner shadow ----
    scr = [18 * u, 23 * u, 82 * u, 57 * u]
    d.rounded_rectangle(scr, radius=3.5 * u, fill=(7, 10, 20, 255))
    # inner top shadow
    ish = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(ish).rounded_rectangle(
        [scr[0] - u, scr[1] - u, scr[2] + u, scr[3] + u],
        radius=4 * u, outline=(0, 0, 0, 200), width=int(2.2 * u))
    ish = ish.filter(ImageFilter.GaussianBlur(1.6 * u))
    smask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(smask).rounded_rectangle(scr, radius=3.5 * u, fill=255)
    img.paste(ish, (0, 0), Image.composite(ish.split()[3],
                                           Image.new("L", (size, size), 0), smask))
    # teal glow line at screen top
    d.rounded_rectangle([scr[0] + 2 * u, scr[1] + u, scr[2] - 2 * u, scr[1] + 2.2 * u],
                        radius=u, fill=(38, 110, 108, 255))

    # ---- eyes: soft radial-gradient pills with specular dots ----
    def eye(cx, cy, rx, ry):
        # radial gradient disc, stretched to pill
        n = int(max(rx, ry) * 2) + 2
        yy, xx = np.mgrid[0:n, 0:n].astype(float)
        r_raw = np.sqrt(((xx - n / 2) / rx) ** 2 + ((yy - n / 2) / ry) ** 2)
        r = np.clip(r_raw, 0, 1)
        col = np.zeros((n, n, 4), np.uint8)
        for ch in range(3):
            col[..., ch] = np.clip(
                EYE_HI[ch] + (EYE[ch] - EYE_HI[ch]) * np.clip(r * 1.6, 0, 1)
                + (EYE_LO[ch] - EYE[ch]) * np.clip((r - 0.55) / 0.45, 0, 1) * 0.8,
                0, 255)
        col[..., 3] = np.where(r_raw <= 1.0, 255, 0).astype(np.uint8)
        e = Image.fromarray(col)
        img.alpha_composite(e, (int(cx - n / 2), int(cy - n / 2)))

    eye(37 * u, 38.5 * u, 6.2 * u, 10.5 * u)
    eye(63 * u, 38.5 * u, 6.2 * u, 10.5 * u)
    d = ImageDraw.Draw(img)
    # specular dots
    for ex in (34.6 * u, 60.6 * u):
        d.ellipse([ex, 31 * u, ex + 2.4 * u, 33.4 * u], fill=(255, 255, 248, 245))
    # subtle glow over the screen around each eye
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd2 = ImageDraw.Draw(glow)
    for ex in (37 * u, 63 * u):
        gd2.ellipse([ex - 9 * u, 29.5 * u, ex + 9 * u, 48 * u],
                    fill=(255, 210, 80, 42))
    glow = glow.filter(ImageFilter.GaussianBlur(3 * u))
    img.alpha_composite(glow, (0, 0))

    # ---- controls row: d-pad + two buttons ----
    d.rounded_rectangle([24 * u, 66 * u, 34 * u, 71 * u], radius=1.2 * u,
                        fill=WHITE + (255,))
    d.rounded_rectangle([27.5 * u, 62.5 * u, 32.5 * u, 74.5 * u], radius=1.2 * u,
                        fill=WHITE + (255,))
    d.ellipse([58 * u, 64.5 * u, 65 * u, 71.5 * u], fill=PINK + (255,))
    d.ellipse([69 * u, 64.5 * u, 76 * u, 71.5 * u], fill=TEAL + (255,))
    # power LED
    d.ellipse([15.5 * u, 19 * u, 18 * u, 21.5 * u], fill=PINK + (255,))

    return img


def draw_scissors(size: int) -> Image.Image:
    """Smooth vector scissors, blades pointing down, ~ size px wide."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = size / 100.0
    PV = (50, 58)                               # pivot, in % coords

    def blade(x0, y0, x1, y1, w):
        """Tapered blade with silver gradient + highlight."""
        dx, dy = x1 - x0, y1 - y0
        L = math.hypot(dx, dy)
        px, py = -dy / L, dx / L
        # dark under-outline (slightly wider)
        d.line([(x0 + px * 0.9) * u, (y0 + py * 0.9) * u,
                (x1 + px * 0.9) * u, (y1 + py * 0.9) * u],
               fill=INK + (255,), width=int((w + 2.2) * u))
        d.line([(x0 - px * 0.9) * u, (y0 - py * 0.9) * u,
                (x1 - px * 0.9) * u, (y1 - py * 0.9) * u],
               fill=INK + (255,), width=int((w + 2.2) * u))
        # body: dark edge, then mid silver, then bright core (gradient across)
        d.line([x0 * u, y0 * u, x1 * u, y1 * u], fill=SILVER_LO + (255,),
               width=int(w * u))
        d.line([(x0 + px * w * 0.18) * u, (y0 + py * w * 0.18) * u,
                (x1 + px * w * 0.18) * u, (y1 + py * w * 0.18) * u],
               fill=SILVER + (255,), width=int(w * 0.62 * u))
        # highlight streak
        d.line([(x0 - px * w * 0.2) * u, (y0 - py * w * 0.2) * u,
                (x1 - px * w * 0.2) * u, (y1 - py * w * 0.2) * u],
               fill=SILVER_HI + (230,), width=max(1, int(0.8 * u)))

    blade(46, 54, 30, 96, 5.2)
    blade(54, 54, 70, 96, 5.2)

    # ring handles (thick pink rings with inner shadow)
    def ring(cx, cy, r):
        d.ellipse([(cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u],
                  outline=INK + (255,), width=int(7.4 * u))
        d.ellipse([(cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u],
                  outline=PINK + (255,), width=int(5.6 * u))
        # top-left light on the ring
        d.arc([(cx - r) * u, (cy - r) * u, (cx + r) * u, (cy + r) * u],
              start=150, end=250, fill=(255, 160, 205, 255),
              width=int(2.2 * u))

    ring(36, 18, 11)
    ring(64, 18, 11)
    # connectors ring->pivot
    d.line([40 * u, 27 * u, 47 * u, 52 * u], fill=INK + (255,), width=int(4.4 * u))
    d.line([60 * u, 27 * u, 53 * u, 52 * u], fill=INK + (255,), width=int(4.4 * u))
    d.line([40 * u, 27 * u, 47 * u, 52 * u], fill=PINK + (255,), width=int(2.8 * u))
    d.line([60 * u, 27 * u, 53 * u, 52 * u], fill=PINK + (255,), width=int(2.8 * u))

    # gold rivet pivot
    d.ellipse([45 * u, 53 * u, 55 * u, 63 * u], fill=INK + (255,))
    d.ellipse([46 * u, 54 * u, 54 * u, 62 * u], fill=GOLD + (255,))
    d.ellipse([47.6 * u, 55.6 * u, 50.6 * u, 58.6 * u], fill=EYE_HI + (230,))
    d.ellipse([50.5 * u, 58 * u, 52.8 * u, 60.3 * u], fill=GOLD_LO + (255,))
    return img


# --------------------------------------------------------------------------
def make_pin(base_size: int) -> Image.Image:
    S = base_size * SS
    cx = cy = S / 2
    R = S * 0.47
    r_in = S * 0.392
    u = S / 100.0

    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # ---- 1. ambient drop shadow ----
    sh = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse([S * 0.075, S * 0.095, S * 0.925, S * 0.945],
                               fill=(0, 0, 0, 200))
    sh = sh.filter(ImageFilter.GaussianBlur(S * 0.02))
    img.alpha_composite(sh)

    # ---- 2. gold rim: metal shading ----
    yy, xx = np.mgrid[0:S, 0:S].astype(float)
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    ang = np.arctan2(yy - cy, xx - cx)
    # primary key light from top-left (-135°)
    lam = np.clip(np.cos(ang - math.atan2(-0.8, -0.6)), -1, 1)
    # torus bevel: brightest at 35% out from inner edge
    band = np.clip((dist - r_in) / (R - r_in), 0, 1)
    torus = 0.62 + 0.38 * np.sin(np.pi * np.clip(band * 1.25, 0, 1)) ** 0.8
    shade = 0.42 + 0.58 * ((lam + 1) / 2)
    t = np.clip(torus * shade, 0, 1)[..., None]
    rim = np.zeros((S, S, 4), np.uint8)
    for ch, (hi, lo) in enumerate(zip(GOLD_HI, GOLD_LO)):
        rim[..., ch] = np.clip(lo + (hi - lo) * t[..., 0], 0, 255)
    rim[..., 3] = np.where(dist <= R, 255, 0).astype(np.uint8)
    img.alpha_composite(Image.fromarray(rim))

    # secondary specular streak (anisotropic highlight, upper-left)
    spec = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sd = ImageDraw.Draw(spec)
    sd.arc([cx - R + 2 * u, cy - R + 2 * u, cx + R - 2 * u, cy + R - 2 * u],
           start=196, end=248, fill=(255, 255, 250, 240), width=int(3.4 * u))
    spec2 = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(spec2).arc(
        [cx - R + 7 * u, cy - R + 7 * u, cx + R - 7 * u, cy + R - 7 * u],
        start=200, end=244, fill=(255, 255, 255, 150), width=int(1.4 * u))
    spec = Image.alpha_composite(spec, spec2)
    spec = spec.filter(ImageFilter.GaussianBlur(1.2 * u))
    rmask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(rmask).ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
    img.paste(spec, (0, 0),
              Image.composite(spec.split()[3], Image.new("L", (S, S), 0), rmask))

    d = ImageDraw.Draw(img)

    # ---- 3. space field: diagonal radial gradient ----
    fx = (xx - (cx - r_in * 0.55)) / (r_in * 1.9)
    fy = (yy - (cy - r_in * 0.55)) / (r_in * 1.9)
    ft = np.clip(np.sqrt(fx * fx + fy * fy), 0, 1)
    field = np.zeros((S, S, 4), np.uint8)
    for ch in range(3):
        field[..., ch] = np.clip(FIELD_HI[ch] + (FIELD_LO[ch] - FIELD_HI[ch]) * ft, 0, 255)
    field[..., 3] = np.where(dist <= r_in, 255, 0).astype(np.uint8)
    img.alpha_composite(Image.fromarray(field))

    # (no stars — clean neo-modern field; every speck reads as an artifact
    #  at thumbnail size)

    # metal-to-enamel seam
    d.ellipse([cx - r_in - 1.5 * u, cy - r_in - 1.5 * u,
               cx + r_in + 1.5 * u, cy + r_in + 1.5 * u],
              outline=(60, 42, 10, 255), width=int(1.2 * u))

    # ---- 4. emblem, positioned slightly above center ----
    esz = int(S * 0.60)
    emblem = draw_emblem(esz)
    ex, ey = int(cx - esz / 2), int(cy - esz / 2 - S * 0.012)

    # scissors over the monitor's bottom-right corner, tilted for a dynamic bite
    scz = int(esz * 0.38)
    scissors = draw_scissors(scz).rotate(-16, resample=Image.BICUBIC,
                                        expand=True)
    scx = ex + int(esz * 0.56)
    scy = ey + int(esz * 0.52)

    # emboss: deep soft shadow + rim light on the monitor only (the scissors
    # sprite has baked-in highlights; rim-lighting rotated AA edges spawns
    # slivers), then the art.
    emb_layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    pair = Image.new("RGBA", (int(esz + scz + 40 * u), int(esz + scz + 40 * u)), (0, 0, 0, 0))
    pair.alpha_composite(emblem, (0, 0))
    pair.alpha_composite(scissors, (scx - ex, scy - ey))
    # shadow copy (whole emblem + scissors for a unified drop shadow)
    a = pair.split()[3]
    shadow = Image.new("RGBA", pair.size, INK + (255,))
    shadow.putalpha(a.point(lambda v: int(v * 0.62)))
    shadow = shadow.filter(ImageFilter.GaussianBlur(2.6 * u))
    emb_layer.alpha_composite(shadow, (int(ex + 2.6 * u), int(ey + 3.4 * u)))
    # rim light from the EMBLEM alpha only (hard-edged, no AA fringe)
    ea = np.array(emblem.split()[3])
    hi_off = max(2, int(0.35 * u))
    a_shift = np.zeros_like(ea)
    if hi_off < ea.shape[0] and hi_off < ea.shape[1]:
        a_shift[:-hi_off, :-hi_off] = ea[hi_off:, hi_off:]
    hi = ((a_shift > 235) & (ea < 40)).astype(np.uint8) * 255
    # erase rim light where the scissors sit
    hi_img = Image.fromarray(hi)
    s_mask = Image.new("L", hi_img.size, 0)
    s_mask.paste(scissors.split()[3].point(lambda v: 255 if v > 40 else 0),
                 (scx - ex, scy - ey))
    hi_img = Image.composite(Image.new("L", hi_img.size, 0), hi_img, s_mask)
    rim_light = Image.new("RGBA", hi_img.size, (255, 250, 226, 255))
    rim_light.putalpha(hi_img.point(lambda v: int(v * 0.6)))
    emb_layer.alpha_composite(rim_light, (int(ex), int(ey)))
    emb_layer.alpha_composite(pair, (int(ex), int(ey)))
    img.alpha_composite(emb_layer)

    # ---- 5. eye glow halo spilling onto the field ----
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for exf in (0.37, 0.63):
        px = ex + esz * exf
        py = ey + esz * 0.385
        gd.ellipse([px - S * 0.07, py - S * 0.07, px + S * 0.07, py + S * 0.07],
                   fill=(255, 214, 80, 38))
    glow = glow.filter(ImageFilter.GaussianBlur(S * 0.024))
    fmask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(fmask).ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=255)
    img.paste(glow, (0, 0),
              Image.composite(glow.split()[3], Image.new("L", (S, S), 0), fmask))

    # ---- 6. cabochon dome ----
    # broad gloss sweep, upper-left quadrant of the whole pin
    dome = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dome)
    dd.ellipse([cx - R * 1.35, cy - R * 1.55, cx + R * 0.55, cy + R * 0.35],
               fill=(255, 255, 255, 34))
    dome = dome.filter(ImageFilter.GaussianBlur(S * 0.05))
    img.paste(dome, (0, 0),
              Image.composite(dome.split()[3], Image.new("L", (S, S), 0), rmask))
    # inner shadow ring (depth under the rim)
    ish = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(ish).ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in],
                                outline=(0, 0, 0, 170), width=int(5 * u))
    ish = ish.filter(ImageFilter.GaussianBlur(2.6 * u))
    img.paste(ish, (0, 0),
              Image.composite(ish.split()[3], Image.new("L", (S, S), 0), fmask))
    # bounce light, bottom-right field
    bou = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(bou).ellipse([cx - r_in * 0.4, cy + r_in * 0.15,
                                 cx + r_in * 1.05, cy + r_in * 1.25],
                                fill=(120, 110, 190, 40))
    bou = bou.filter(ImageFilter.GaussianBlur(S * 0.035))
    img.paste(bou, (0, 0),
              Image.composite(bou.split()[3], Image.new("L", (S, S), 0), fmask))

    # ---- 7. rim outer edge dark line (cuts it from the background) ----
    d.ellipse([cx - R, cy - R, cx + R, cy + R], outline=(40, 26, 4, 255),
              width=int(1.4 * u))

    return img.resize((base_size, base_size), Image.LANCZOS)


def make_preview(pin: Image.Image, size: int = 1024) -> Image.Image:
    img = Image.new("RGBA", (size, size), (10, 9, 20, 255))
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([size * 0.16, size * 0.16, size * 0.84, size * 0.84],
                                 fill=(80, 66, 150, 110))
    glow = glow.filter(ImageFilter.GaussianBlur(size * 0.09))
    img.alpha_composite(glow)
    img.alpha_composite(pin.resize((size, size), Image.LANCZOS))
    return img


def main() -> int:
    pin = make_pin(BASE)
    pin.save(OUT / "logo_3d_800.png")
    pin.resize((256, 256), Image.LANCZOS).save(OUT / "logo_3d_256.png")
    make_preview(make_pin(BASE), 1024).save(OUT / "pin_preview.png")
    for f in ("logo_3d_800.png", "logo_3d_256.png", "pin_preview.png"):
        print(f"{f:22s} {(OUT / f).stat().st_size // 1024:5d} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
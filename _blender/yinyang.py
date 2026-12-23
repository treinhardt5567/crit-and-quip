"""Crit & Quip — neon yin-yang on stained glass (Blender / Cycles).

Renders:
  _blender/out/yy_banner_2560x1440.png   channel banner (+ safe area crop)
  _blender/out/yy_banner_1546x423.png    banner safe-area crop
  _blender/out/yy_profile_800.png        profile picture (800x800)

Run:  blender -b -P yinyang.py -- [banner|profile] [samples] [scale%]
"""
from __future__ import annotations

import math
import random
import sys
from pathlib import Path

import bpy
import bmesh
from mathutils import Vector

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
OUT.mkdir(parents=True, exist_ok=True)

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
CAM = argv[0] if len(argv) > 0 else "banner"
SAMPLES = int(argv[1]) if len(argv) > 1 else 96
PERCENT = int(argv[2]) if len(argv) > 2 else 100

# neon colours (linear-ish, driven with AgX punchy)
PINK = (1.0, 0.02, 0.36)
GREEN = (0.03, 1.0, 0.24)
CYAN = (0.05, 0.80, 1.0)
VIOLET = (0.32, 0.10, 1.0)
MAGENTA = (0.85, 0.05, 0.65)
AMBER = (1.0, 0.42, 0.05)
DEEP = (0.015, 0.010, 0.035)

random.seed(11)


# ---------------------------------------------------------------- helpers
def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.engine = "CYCLES"
    sc.cycles.samples = SAMPLES
    sc.cycles.use_denoising = True
    sc.cycles.device = "CPU"
    # GPU acceleration (AMD HIP on this machine, then CUDA / oneAPI, else CPU).
    for dev_type in ("HIP", "CUDA", "ONEAPI"):
        try:
            prefs = bpy.context.preferences.addons["cycles"].preferences
            prefs.compute_device_type = dev_type
            prefs.refresh_devices()
            gpus = [d for d in prefs.devices if d.type == dev_type]
            if not gpus:
                continue
            for d in prefs.devices:
                d.use = d.type == dev_type
            sc.cycles.device = "GPU"
            print("cycles GPU:", dev_type, [d.name for d in gpus])
            break
        except Exception as e:
            print("GPU unavailable:", dev_type, e)
    else:
        print("cycles GPU: none found — falling back to CPU")
    sc.cycles.denoising_use_gpu = False
    sc.cycles.max_bounces = 8
    sc.cycles.glossy_bounces = 6
    sc.cycles.transmission_bounces = 8
    sc.cycles.transparent_max_bounces = 8
    sc.cycles.caustics_reflective = False
    sc.cycles.caustics_refractive = False
    # Standard keeps the neon pink/green fully saturated (AgX washes them to pastel)
    sc.view_settings.view_transform = "Standard"
    sc.view_settings.look = "None"
    sc.view_settings.exposure = 0.0
    sc.render.film_transparent = False
    sc.render.image_settings.file_format = "PNG"
    sc.render.image_settings.color_mode = "RGB"
    sc.render.resolution_percentage = PERCENT
    world = bpy.data.worlds.new("World")
    world.use_nodes = True
    nt = world.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputWorld")
    bg = nt.nodes.new("ShaderNodeBackground")
    # dark nocturnal gradient sky: deep violet up top to black at horizon
    tc = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = 0.30
    ramp.color_ramp.elements[0].color = (0.0, 0.0, 0.0, 1)
    ramp.color_ramp.elements[1].position = 0.85
    ramp.color_ramp.elements[1].color = (0.035, 0.008, 0.075, 1)
    nt.links.new(tc.outputs["Generated"], sep.inputs[0])
    nt.links.new(sep.outputs["Z"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], bg.inputs["Color"])
    bg.inputs["Strength"].default_value = 1.0
    nt.links.new(bg.outputs[0], out.inputs[0])
    sc.world = world
    return sc


def neon_mat(name, color, strength=12.0, core=0.10):
    """Glass-tube neon: white-hot inner core, saturated body, pure emission (no diffuse
    wash from the key lights, so the pink/green stay saturated under AgX)."""
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    em = nt.nodes.new("ShaderNodeEmission")
    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.inputs["Blend"].default_value = 0.30
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = 0.0
    ramp.color_ramp.elements[0].color = (*[min(1.0, c + core) for c in color], 1)
    ramp.color_ramp.elements[1].position = 0.70
    ramp.color_ramp.elements[1].color = (*color, 1)
    nt.links.new(lw.outputs["Facing"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], em.inputs["Color"])
    em.inputs["Strength"].default_value = strength
    nt.links.new(em.outputs[0], out.inputs[0])
    return m


def glass_mat(name, color, rough=0.06, trans=0.75, emit=0.0):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = (*color, 1)
    bsdf.inputs["Roughness"].default_value = rough
    bsdf.inputs["Transmission Weight"].default_value = trans
    bsdf.inputs["IOR"].default_value = 1.46
    bsdf.inputs["Coat Weight"].default_value = 0.8
    bsdf.inputs["Coat Roughness"].default_value = 0.02
    bsdf.inputs["Emission Color"].default_value = (*color, 1)
    bsdf.inputs["Emission Strength"].default_value = emit
    return m


def lead_mat():
    m = bpy.data.materials.new("Lead")
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = (0.008, 0.008, 0.011, 1)
    bsdf.inputs["Metallic"].default_value = 0.85
    bsdf.inputs["Roughness"].default_value = 0.32
    return m


def _P(p):
    """Art-space (u right, v up, d toward viewer) -> Blender world (X, Y depth, Z up).

    The camera sits at -Y looking toward +Y, so larger +Y is *behind* the art plane.
    """
    return (p[0], -p[2], p[1])


def poly_curve(name, pts, radius, mat, resolution=6, cyclic=True):
    cu = bpy.data.curves.new(name, "CURVE")
    cu.dimensions = "3D"
    cu.bevel_depth = radius
    cu.bevel_resolution = resolution
    cu.use_fill_caps = True
    sp = cu.splines.new("POLY")
    sp.points.add(len(pts) - 1)
    for i, p in enumerate(pts):
        x, y, z = _P(p)
        sp.points[i].co = (x, y, z, 1)
    sp.use_cyclic_u = cyclic
    ob = bpy.data.objects.new(name, cu)
    ob.data.materials.append(mat)
    bpy.context.scene.collection.objects.link(ob)
    return ob


def poly_face(name, pts, mat, d):
    bm = bmesh.new()
    vs = [bm.verts.new(_P((u, v, d))) for u, v in pts]
    bm.faces.new(vs)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new(name, me)
    ob.data.materials.append(mat)
    bpy.context.scene.collection.objects.link(ob)
    return ob


def circle(cx, cy, R, n=160):
    return [(cx + R * math.cos(2 * math.pi * i / n), cy + R * math.sin(2 * math.pi * i / n)) for i in range(n)]


def half(cx, cy, R, a0, a1, n=90):
    return [(cx + R * math.cos(a0 + (a1 - a0) * i / n), cy + R * math.sin(a0 + (a1 - a0) * i / n)) for i in range(n + 1)]


def bezier_arc(p0, p1, p2, n=60):
    return [((1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0],
             (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1]) for t in (i / n for i in range(n + 1))]


# ---------------------------------------------------------------- the emblem
def make_yinyang(R=1.0, z=0.0, tube=0.045):
    pink = neon_mat("NeonPink", PINK, strength=1.25, core=0.03)
    green = neon_mat("NeonGreen", GREEN, strength=1.25, core=0.03)
    # faintly glowing tinted-glass bodies (two halves, S-shaped lobes)
    body_p = glass_mat("BodyPink", (0.30, 0.01, 0.10), trans=0.25, emit=0.45)
    body_g = glass_mat("BodyGreen", (0.01, 0.30, 0.08), trans=0.25, emit=0.45)
    N = 120
    # left half of the disc (pink) — outer left arc + S spine
    left_poly = half(0, 0, R, math.pi / 2, 3 * math.pi / 2, 100)          # (0,R) -> (0,-R) along left
    spine = half(0, -R / 2, R / 2, math.pi / 2, 3 * math.pi / 2, 60)      # (0,0) -> (0,-R) along left
    spine += half(0, R / 2, R / 2, -math.pi / 2, math.pi / 2, 60)[1:]     # (0,0) -> (0,R) along right
    poly_face("half_pink", left_poly + list(reversed(spine)), body_p, z - 0.02)
    right_poly = half(0, 0, R, -math.pi / 2, math.pi / 2, 100)
    poly_face("half_green", right_poly + spine, body_g, z - 0.02)
    # lobes: upper (centred at (0,R/2)) → green side extends into the left half;
    # lower (centred at (0,-R/2)) → pink side extends into the right half.
    up = half(0, R / 2, R / 2, 0, 2 * math.pi, 100)
    poly_face("lobe_green", up, body_g, z - 0.015)
    lo = half(0, -R / 2, R / 2, 0, 2 * math.pi, 100)
    poly_face("lobe_pink", lo, body_p, z - 0.015)

    # neon tubes
    poly_curve("rim_left", [(x, y, z) for x, y in half(0, 0, R, math.pi / 2, 3 * math.pi / 2, 140)], tube, pink)
    poly_curve("rim_right", [(x, y, z) for x, y in half(0, 0, R, -math.pi / 2, math.pi / 2, 140)], tube, green)
    poly_curve("spine_up", [(x, y, z) for x, y in half(0, R / 2, R / 2, -math.pi / 2, math.pi / 2, 80)], tube, green)
    poly_curve("spine_lo", [(x, y, z) for x, y in half(0, -R / 2, R / 2, math.pi / 2, 3 * math.pi / 2, 80)], tube, pink)
    poly_curve("dot_up", [(x, y, z) for x, y in circle(0, R / 2, 0.105, 48)], tube * 0.8, pink)
    poly_curve("dot_lo", [(x, y, z) for x, y in circle(0, -R / 2, 0.105, 48)], tube * 0.8, green)
    # outer halo ring floating just outside the emblem (thin, dimmer)
    halo_p = neon_mat("HaloPink", PINK, strength=0.8, core=0.05)
    halo_g = neon_mat("HaloGreen", GREEN, strength=0.8, core=0.05)
    plaque = neon_mat("Plaque", (0.035, 0.018, 0.06), strength=0.10, core=0.0)
    poly_face("plaque", circle(0, 0, R * 1.135, 180), plaque, z - 0.10)
    poly_curve("halo_l", [(x, y, z - 0.14) for x, y in half(0, 0, R * 1.215, math.pi / 2, 3 * math.pi / 2, 140)], tube * 0.40, halo_p)
    poly_curve("halo_r", [(x, y, z - 0.14) for x, y in half(0, 0, R * 1.215, -math.pi / 2, math.pi / 2, 140)], tube * 0.40, halo_g)

    # tilt the emblem in its own plane (about world Y) so it feels staged, not diagrammatic
    pivot = bpy.data.objects.new("EmblemPivot", None)
    bpy.context.scene.collection.objects.link(pivot)
    for ob in list(bpy.context.scene.collection.objects):
        if ob.type in ("CURVE", "MESH") and not ob.name.startswith("wall_") and not ob.name.startswith("Emblem"):
            ob.parent = pivot
    pivot.rotation_euler = (0.0, math.radians(14.0), 0.0)
    bpy.context.view_layer.update()


# ---------------------------------------------------------------- stained glass
def make_glass_wall(width=10.5, height=8.4, z=-0.75, cols=14, rows=11, cx=0.0, cy=0.0, name="wall", rose_r=2.05):
    """A Gothic stained-glass mural: irregular leaded panes in jewel tones,
    behind the emblem, glowing from a backlight."""
    lead = lead_mat()
    pal = [PINK, GREEN, VIOLET, CYAN, MAGENTA, AMBER, (0.25, 0.12, 1.0), (0.9, 0.15, 0.3)]
    xs = [-width / 2 + width * i / cols for i in range(cols + 1)]
    ys = [-height / 2 + height * i / rows for i in range(rows + 1)]
    for i in range(1, len(xs) - 1):
        xs[i] += random.uniform(-0.22, 0.22) * (width / cols)
    for j in range(1, len(ys) - 1):
        ys[j] += random.uniform(-0.22, 0.22) * (height / rows)
    # radial "rose window" focus: a big circular medallion behind the emblem
    R0 = rose_r
    bm = []
    for i in range(cols):
        for j in range(rows):
            x0, x1 = xs[i], xs[i + 1]
            y0, y1 = ys[j], ys[j + 1]
            cx0, cy0 = (x0 + x1) / 2, (y0 + y1) / 2
            rr = math.hypot(cx0, cy0)
            ins = 0.035
            pts = [(x0 + ins, y0 + ins), (x1 - ins, y0 + ins), (x1 - ins, y1 - ins), (x0 + ins, y1 - ins)]
            # is the pane fully inside the medallion? then the medallion disc covers it
            inside = all(math.hypot(px, py) < R0 - 0.05 for px, py in pts)
            if inside:
                poly_face(f"{name}_p{i}_{j}", pts, glass_mat(f"{name}m{i}_{j}", DEEP, trans=0.1, emit=0.0, rough=0.3), z - 0.01)
                continue
            col = pal[random.randrange(len(pal))]
            fade = max(0.24, 1.0 - rr / 7.5)
            col = tuple(c * fade * 0.78 for c in col)
            emit = random.uniform(0.16, 0.44) * (0.50 + 0.85 * fade)
            m = glass_mat(f"{name}m{i}_{j}", col, rough=0.10, trans=0.55, emit=emit)
            poly_face(f"{name}_p{i}_{j}", pts, m, z)
            bm.append(pts)
    # lead cames around every pane (vertical + horizontal bars)
    r = 0.026
    for i, x in enumerate(xs):
        poly_curve(f"{name}_lv{i}", [(x, ys[0] - 0.02, z + 0.04), (x, ys[-1] + 0.02, z + 0.04)], r, lead, cyclic=False)
    for j, y in enumerate(ys):
        poly_curve(f"{name}_lh{j}", [(xs[0] - 0.02, y, z + 0.04), (xs[-1] + 0.02, y, z + 0.04)], r, lead, cyclic=False)
    # rose medallion: dark centre with radial glowing spokes + concentric rings
    disc = circle(0, 0, R0, 160)
    poly_face(f"{name}_medallion", disc, glass_mat(f"{name}_med", (0.02, 0.01, 0.045), trans=0.06, emit=0.012, rough=0.30), z + 0.005)
    spokes_m = neon_mat(f"{name}_spoke", VIOLET, strength=0.75, core=0.04)
    spoke_g = neon_mat(f"{name}_spoke2", CYAN, strength=0.6, core=0.04)
    n_sp = 16
    for k in range(n_sp):
        a = 2 * math.pi * k / n_sp
        r_in, r_out = R0 * 0.47, R0 * 0.97
        pts = [(r_in * math.cos(a), r_in * math.sin(a), z + 0.03), (r_out * math.cos(a), r_out * math.sin(a), z + 0.03)]
        poly_curve(f"{name}_sp{k}", pts, 0.028, spokes_m if k % 2 else spoke_g, cyclic=False)
    for rad, mm, rr in ((R0 * 0.46, spokes_m, 0.034), (R0 * 0.99, spokes_m, 0.05)):
        poly_curve(f"{name}_ring{rad:.2f}", [(x, y, z + 0.025) for x, y in circle(0, 0, rad, 140)], rr, mm)
    # petal ring between the two rings: alternate tiny coloured glass arcs
    for k in range(n_sp):
        a0 = 2 * math.pi * k / n_sp
        a1 = 2 * math.pi * (k + 1) / n_sp
        am = (a0 + a1) / 2
        col = pal[k % len(pal)]
        m = glass_mat(f"{name}_pet_run{k}", tuple(c * 0.45 for c in col), trans=0.3, emit=0.22)
        r_in, r_out = R0 * 0.47, R0 * 0.99
        pts = []
        for t in range(9):
            a = a0 + (a1 - a0) * t / 8
            pts.append((r_in * math.cos(a), r_in * math.sin(a)))
        for t in range(8, -1, -1):
            a = a0 + (a1 - a0) * t / 8
            pts.append((r_out * math.cos(a), r_out * math.sin(a)))
        poly_face(f"{name}_petal{k}", pts, m, z + 0.015)


# ---------------------------------------------------------------- lights
def add_lights(sc, kind):
    def area(name, loc, energy, color, size, target=(0, 0, 0), shape="RECTANGLE"):
        ld = bpy.data.lights.new(name, "AREA")
        ld.energy = energy
        ld.color = color
        ld.size = size
        try:
            ld.shape = shape
        except Exception:
            pass
        ob = bpy.data.objects.new(name, ld)
        ob.location = loc
        d = Vector(target) - Vector(loc)
        ob.rotation_euler = d.to_track_quat("-Z", "Y").to_euler()
        # never let the big softbox reflect in the glass panes as a hot bar
        ob.visible_glossy = False
        ob.visible_camera = False
        ob.visible_transmission = False   # no light-source bars seen through the glass panes
        sc.collection.objects.link(ob)
        return ob

    # Art-space design: the lights are authored for a camera at 7.4 m (banner) or
    # 3.5 m (profile); every position is scaled by k = distance / design distance,
    # energy by k^2 and size by k so the illumination stays identical when the
    # camera backs off for the wide banner.
    design_d = 7.4 if kind == "banner" else 3.5
    k = CAM_DIST[kind] / design_d
    wall_y = 0.75                                   # wall depth in world Y (behind art)

    if kind == "profile":
        spec = [
            ("KeyPink", (-2.6, -4.6, 1.8), 170, (1.0, 0.25, 0.55), 2.4, (0, 0, 0)),
            ("KeyGreen", (2.8, -4.2, 1.6), 170, (0.25, 1.0, 0.45), 2.4, (0, 0, 0)),
            ("RimViolet", (0.2, 2.6, 3.6), 100, (0.45, 0.2, 1.0), 3.4, (0, 0, 0)),
            ("BackWall", (0.0, 2.6, 0.0), 560, (0.55, 0.75, 1.0), 8.0, (0, wall_y, 0)),
        ]
    else:
        spec = [
            ("KeyPink", (-3.6, -6.4, 2.4), 380, (1.0, 0.25, 0.55), 3.0, (0, 0, 0)),
            ("KeyGreen", (3.8, -6.2, 2.4), 380, (0.25, 1.0, 0.45), 3.0, (0, 0, 0)),
            ("TopRim", (0.0, -8.6, 4.2), 260, (1.0, 0.95, 1.0), 3.8, (0, 0, 0)),
            ("RimViolet", (0.0, 3.2, 5.6), 240, (0.45, 0.2, 1.0), 5.5, (0, 0, 0)),
            ("BackWall", (0.0, 3.2, 0.0), 1600, (0.55, 0.75, 1.0), 16.0, (0, wall_y, 0)),
        ]
    for name, loc, energy, color, size, target in spec:
        area(name, tuple(c * k for c in loc), energy * k * k, color, size * k,
             target=tuple(c * k for c in target))
    # dedicated backlight for the rose window so its panes glow from behind
    ld = bpy.data.lights.new("RoseGlow", "POINT")
    ld.energy = (520 if kind == "profile" else 1700) * k * k
    ld.color = (1.0, 0.72, 0.92)
    ld.shadow_soft_size = 0.4 * k
    ob = bpy.data.objects.new("RoseGlow", ld)
    ob.location = (0.0, 1.6 * k, 0.2 * k)
    ob.visible_glossy = False
    ob.visible_camera = False
    ob.visible_transmission = False
    sc.collection.objects.link(ob)


# camera distance to the art plane (Y = 0), metres. Chosen so the emblem diameter
# fills ~79 % of the profile square and ~77 % of the 1546x423 banner safe-area height.
CAM_DIST = {"banner": 21.5, "profile": 3.5}


def add_camera(sc, kind):
    cam_d = bpy.data.cameras.new("Cam")
    cam = bpy.data.objects.new("Cam", cam_d)
    sc.collection.objects.link(cam)
    sc.camera = cam
    cam_d.lens = 50
    if kind == "banner":
        cam.location = (0.0, -CAM_DIST["banner"], 0.9)
        sc.render.resolution_x = 2560
        sc.render.resolution_y = 1440
        tgt = Vector((0, 0, 0.0))
    else:
        cam.location = (0.0, -CAM_DIST["profile"], 0.15)
        sc.render.resolution_x = 800
        sc.render.resolution_y = 800
        tgt = Vector((0, 0, 0.0))
    cam.rotation_euler = (tgt - cam.location).to_track_quat("-Z", "Y").to_euler()
    return cam


def compositor(sc):
    """AgX -> bloom glare -> lens dispersion. Uses the 5.x compositing node group."""
    try:
        nt = bpy.data.node_groups.new("Comp", "CompositorNodeTree")
        sc.compositing_node_group = nt
        nt.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        rl = nt.nodes.new("CompositorNodeRLayers")
        gl = nt.nodes.new("CompositorNodeGlare")
        try:
            gl.inputs["Type"].default_value = "Bloom"
        except Exception as e:
            print("glare type:", e)
        try:
            gl.inputs["Threshold"].default_value = 1.45
            gl.inputs["Smoothness"].default_value = 0.25
            gl.inputs["Strength"].default_value = 0.42
            gl.inputs["Size"].default_value = 0.42
            gl.inputs["Saturation"].default_value = 1.0
        except Exception as e:
            print("glare inputs:", e)
        out = nt.nodes.new("NodeGroupOutput")
        nt.links.new(rl.outputs["Image"], gl.inputs["Image"])
        nt.links.new(gl.outputs["Image"], out.inputs[0])
        print("compositor: bloom attached")
    except Exception as e:
        print("compositor skipped:", e)


def build(kind):
    sc = reset()
    make_yinyang(R=1.0, z=0.0, tube=0.048)
    if kind == "banner":
        # frame at CAM_DIST is ~15.5 x 8.7 — wall overshoots so it fills the frame
        make_glass_wall(width=17.0, height=10.6, z=-0.75, cols=24, rows=15, rose_r=2.75)
    else:
        make_glass_wall(width=11.0, height=8.6, z=-0.75)
    add_lights(sc, kind)
    add_camera(sc, kind)
    compositor(sc)
    return sc


def render(sc, path):
    sc.render.filepath = str(path)
    bpy.ops.render.render(write_still=True)
    print("WROTE", path)


def main():
    sc = build(CAM)
    if CAM == "banner":
        p = OUT / "yy_banner_2560x1440.png"
        render(sc, p)
        try:
            from PIL import Image
            im = Image.open(p)
            w, h = im.size
            cw, ch = 1546, 423
            box = ((w - cw) // 2, (h - ch) // 2, (w - cw) // 2 + cw, (h - ch) // 2 + ch)
            im.crop(box).save(OUT / "yy_banner_1546x423.png")
            print("CROPPED")
        except Exception as e:
            print("crop skipped:", e)
    else:
        render(sc, OUT / "yy_profile_800.png")


if __name__ == "__main__":
    main()

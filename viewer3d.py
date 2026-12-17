"""Lightweight interactive 3D STEP & 2D PCB Footprint renderer for Altium-style preview."""

from __future__ import annotations

import hashlib
import math
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import geometer
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from altium_monkey import AltiumIntLib, AltiumPcbLib, PcbLayer


@dataclass
class PreparedMesh3D:
    """Compact numpy-backed triangle mesh ready for fast interactive orbit rendering."""

    v0: np.ndarray          # (N, 3) float32 centered & normalized around origin
    v1: np.ndarray          # (N, 3) float32
    v2: np.ndarray          # (N, 3) float32
    normals: np.ndarray     # (N, 3) float32 unit face normals
    base_rgb: np.ndarray    # (N, 3) float32 colors in [0..255]
    radius: float           # bounding sphere radius (mm)
    size_mm: tuple[float, float, float]


@dataclass
class PreviewAsset:
    """Combined 3D mesh + 2D footprint primitives loaded from an .IntLib or STEP payload."""

    footprint_name: str
    library_label: str
    mesh_3d: PreparedMesh3D | None
    pads_2d: list[dict[str, Any]]
    tracks_2d: list[dict[str, Any]]
    arcs_2d: list[dict[str, Any]]


# Bounded LRU in-memory cache (max 16 meshes) so re-clicking recent exports is instant without RAM bloat
_MESH_CACHE_MAX = 16
_MESH_CACHE: OrderedDict[str, PreparedMesh3D] = OrderedDict()


def tessellate_step_to_mesh(
    step_bytes: bytes,
    *,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    rot_z_deg: float = 0.0,
    max_triangles: int = 8500,
) -> PreparedMesh3D:
    """Tessellate raw STEP bytes into a compact colored numpy triangle mesh."""
    key = hashlib.sha256(step_bytes).hexdigest() + f":{rot_x_deg:.1f}:{rot_y_deg:.1f}:{rot_z_deg:.1f}"
    cached = _MESH_CACHE.get(key)
    if cached is not None:
        _MESH_CACHE.move_to_end(key)
        return cached

    # Adaptive deflection: start crisp; if too dense, geometer respects max_triangles or we retry coarser
    tess = None
    for deflection in (0.28, 0.55, 1.0):
        req = geometer.ModelTessellationRequestA0(
            schema="geometry.model_tessellation.request.a0",
            linear_deflection_mm=deflection,
            max_triangles=max_triangles,
        )
        try:
            tess = geometer.model_tessellation(step_bytes, options=req, timeout=20.0)
            break
        except Exception:
            continue

    if tess is None:
        # Final fallback with higher triangle cap
        req = geometer.ModelTessellationRequestA0(
            schema="geometry.model_tessellation.request.a0",
            linear_deflection_mm=1.2,
            max_triangles=35000,
        )
        tess = geometer.model_tessellation(step_bytes, options=req, timeout=25.0)

    v0_list: list[np.ndarray] = []
    v1_list: list[np.ndarray] = []
    v2_list: list[np.ndarray] = []
    rgb_list: list[np.ndarray] = []

    default_rgb = np.array([150.0, 155.0, 162.0], dtype=np.float32)

    for mesh in tess.mesh_collection.meshes:
        if not mesh.positions or not mesh.indices:
            continue
        pos = np.asarray(mesh.positions, dtype=np.float32).reshape(-1, 3)
        idx = np.asarray(mesh.indices, dtype=np.int32).reshape(-1, 3)
        tri_count = idx.shape[0]
        if tri_count == 0:
            continue

        t0 = pos[idx[:, 0]]
        t1 = pos[idx[:, 1]]
        t2 = pos[idx[:, 2]]
        v0_list.append(t0)
        v1_list.append(t1)
        v2_list.append(t2)

        # Resolve per-triangle RGB material colors
        mats = mesh.materials or ()
        if mats:
            mat_colors = np.array(
                [
                    [
                        max(0.0, min(1.0, float(m.color[0]))) * 255.0,
                        max(0.0, min(1.0, float(m.color[1]))) * 255.0,
                        max(0.0, min(1.0, float(m.color[2]))) * 255.0,
                    ]
                    if getattr(m, "color", None) is not None
                    else default_rgb
                    for m in mats
                ],
                dtype=np.float32,
            )
            if mesh.triangle_material_indices is not None and len(mesh.triangle_material_indices) == tri_count:
                m_idx = np.asarray(mesh.triangle_material_indices, dtype=np.int32)
                colors = mat_colors[m_idx]
            else:
                colors = np.broadcast_to(mat_colors[0], (tri_count, 3)).copy()
        else:
            colors = np.broadcast_to(default_rgb, (tri_count, 3)).copy()

        # Lift pure-black bodies slightly so shaded facets remain readable (just like Altium 3D)
        luma = colors[:, 0] * 0.299 + colors[:, 1] * 0.587 + colors[:, 2] * 0.114
        too_dark = luma < 28.0
        if np.any(too_dark):
            colors[too_dark] = np.clip(colors[too_dark] + 42.0, 0.0, 255.0)
        rgb_list.append(colors)

    if not v0_list:
        raise ValueError("STEP model contains no renderable triangles.")

    v0 = np.concatenate(v0_list, axis=0)
    v1 = np.concatenate(v1_list, axis=0)
    v2 = np.concatenate(v2_list, axis=0)
    base_rgb = np.concatenate(rgb_list, axis=0)

    # Decimate uniformly only if extremely dense (keeps mouse orbit ultra responsive)
    if v0.shape[0] > 9500:
        step = int(math.ceil(v0.shape[0] / 9000))
        v0 = v0[::step]
        v1 = v1[::step]
        v2 = v2[::step]
        base_rgb = base_rgb[::step]

    # Apply component model placement rotation (Altium order: X, then Y, then Z)
    if any(abs(a) > 1e-3 for a in (rot_x_deg, rot_y_deg, rot_z_deg)):
        rot_m = _euler_xyz_matrix(rot_x_deg, rot_y_deg, rot_z_deg)
        v0 = v0 @ rot_m.T
        v1 = v1 @ rot_m.T
        v2 = v2 @ rot_m.T

    all_v = np.concatenate([v0, v1, v2], axis=0)
    vmin = all_v.min(axis=0)
    vmax = all_v.max(axis=0)
    center = (vmin + vmax) * 0.5
    size = vmax - vmin

    v0 = v0 - center
    v1 = v1 - center
    v2 = v2 - center

    # Face normals
    e1 = v1 - v0
    e2 = v2 - v0
    normals = np.cross(e1, e2)
    lens = np.linalg.norm(normals, axis=1, keepdims=True)
    valid = (lens[:, 0] > 1e-8)
    v0 = v0[valid]
    v1 = v1[valid]
    v2 = v2[valid]
    base_rgb = base_rgb[valid]
    normals = normals[valid] / lens[valid]

    radius = float(np.max(np.linalg.norm(all_v - center, axis=1)))
    if radius < 1e-4:
        radius = 1.0

    prepared = PreparedMesh3D(
        v0=v0,
        v1=v1,
        v2=v2,
        normals=normals,
        base_rgb=base_rgb,
        radius=radius,
        size_mm=(float(size[0]), float(size[1]), float(size[2])),
    )
    _MESH_CACHE[key] = prepared
    _MESH_CACHE.move_to_end(key)
    while len(_MESH_CACHE) > _MESH_CACHE_MAX:
        _MESH_CACHE.popitem(last=False)
    return prepared


def load_preview_from_intlib(intlib_path: Path | str) -> PreviewAsset:
    """Extract footprint 2D primitives and embedded 3D STEP mesh from a compiled .IntLib."""
    p = Path(intlib_path)
    il = AltiumIntLib.from_file(p)
    try:
        with tempfile.TemporaryDirectory(prefix="lcsc_prev_") as td:
            ex = il.extract_sources(td, overwrite=True, use_original_filenames=False, write_libpkg=False)
            pcb_files = [s.output_path for s in ex.sources if s.kind == "PCBLib" and s.output_path]
            if not pcb_files:
                return PreviewAsset(
                    footprint_name=p.stem,
                    library_label=str(p),
                    mesh_3d=None,
                    pads_2d=[],
                    tracks_2d=[],
                    arcs_2d=[],
                )
            pcb = AltiumPcbLib(pcb_files[0])
            if not pcb.footprints:
                return PreviewAsset(
                    footprint_name=p.stem,
                    library_label=str(p),
                    mesh_3d=None,
                    pads_2d=[],
                    tracks_2d=[],
                    arcs_2d=[],
                )
            fp = pcb.footprints[0]
            pads_2d, tracks_2d, arcs_2d = _extract_2d_primitives(fp)

            mesh_3d: PreparedMesh3D | None = None
            models = pcb.embedded_model_summaries()
            if models:
                step_bytes = pcb.get_embedded_model_payload(0)
                rx, ry, rz = 0.0, 0.0, 0.0
                if fp.component_bodies:
                    b0 = fp.component_bodies[0]
                    rx = float(getattr(b0, "model_3d_rotx", 0.0) or 0.0)
                    ry = float(getattr(b0, "model_3d_roty", 0.0) or 0.0)
                    rz = float(getattr(b0, "model_3d_rotz", 0.0) or 0.0)
                try:
                    mesh_3d = tessellate_step_to_mesh(step_bytes, rot_x_deg=rx, rot_y_deg=ry, rot_z_deg=rz)
                except Exception:
                    mesh_3d = None

            return PreviewAsset(
                footprint_name=fp.name,
                library_label=str(p),
                mesh_3d=mesh_3d,
                pads_2d=pads_2d,
                tracks_2d=tracks_2d,
                arcs_2d=arcs_2d,
            )
    finally:
        il.close()


def _extract_2d_primitives(fp: Any) -> tuple[list[dict], list[dict], list[dict]]:
    """Extract mil-space 2D primitives from an AltiumPcbFootprint using exact altium_monkey properties."""
    pads: list[dict] = []
    for pad in getattr(fp, "pads", []) or []:
        x = float(getattr(pad, "x_mils", 0.0) or 0.0)
        y = float(getattr(pad, "y_mils", 0.0) or 0.0)
        raw_w = getattr(pad, "top_width", None)
        raw_h = getattr(pad, "top_height", None)
        if raw_w is not None:
            w = float(raw_w) / 10000.0
        else:
            w = float(getattr(pad, "size_x", 600000)) / 10000.0
        if raw_h is not None:
            h = float(raw_h) / 10000.0
        else:
            h = float(getattr(pad, "size_y", 600000)) / 10000.0
        hole = float(getattr(pad, "hole_size_mils", getattr(pad, "hole_size", 0) / 10000.0) or 0.0)
        rot = float(getattr(pad, "rotation", 0.0) or 0.0)
        layer_raw = getattr(pad, "layer", PcbLayer.TOP)
        layer = int(layer_raw.value) if hasattr(layer_raw, "value") else int(layer_raw or 1)
        shape_raw = getattr(pad, "top_shape", getattr(pad, "shape", 1))
        shape = int(shape_raw.value) if hasattr(shape_raw, "value") else int(shape_raw or 1)
        name = str(getattr(pad, "designator", "") or "").strip()
        pads.append(
            {
                "name": name,
                "x": x,
                "y": y,
                "w": max(w, 4.0),
                "h": max(h, 4.0),
                "hole": max(0.0, hole),
                "rot": rot,
                "layer": layer,
                "shape": shape,
            }
        )

    tracks: list[dict] = []
    for tr in getattr(fp, "tracks", []) or []:
        x1 = float(getattr(tr, "start_x_mils", getattr(tr, "x1_mils", 0.0)) or 0.0)
        y1 = float(getattr(tr, "start_y_mils", getattr(tr, "y1_mils", 0.0)) or 0.0)
        x2 = float(getattr(tr, "end_x_mils", getattr(tr, "x2_mils", 0.0)) or 0.0)
        y2 = float(getattr(tr, "end_y_mils", getattr(tr, "y2_mils", 0.0)) or 0.0)
        w = max(float(getattr(tr, "width_mils", 6.0) or 6.0), 2.0)
        layer_raw = getattr(tr, "layer", PcbLayer.TOP_OVERLAY)
        layer = int(layer_raw.value) if hasattr(layer_raw, "value") else int(layer_raw or int(PcbLayer.TOP_OVERLAY))
        tracks.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": w, "layer": layer})

    arcs: list[dict] = []
    for arc in getattr(fp, "arcs", []) or []:
        cx = float(getattr(arc, "center_x_mils", getattr(arc, "x_mils", 0.0)) or 0.0)
        cy = float(getattr(arc, "center_y_mils", getattr(arc, "y_mils", 0.0)) or 0.0)
        r = float(getattr(arc, "radius_mils", 0.0) or 0.0)
        sa = float(getattr(arc, "start_angle", 0.0) or 0.0)
        ea = float(getattr(arc, "end_angle", 360.0) or 360.0)
        layer_raw = getattr(arc, "layer", PcbLayer.TOP_OVERLAY)
        layer = int(layer_raw.value) if hasattr(layer_raw, "value") else int(layer_raw or int(PcbLayer.TOP_OVERLAY))
        if r > 0.5:
            arcs.append({"cx": cx, "cy": cy, "r": r, "sa": sa, "ea": ea, "layer": layer})

    return pads, tracks, arcs


def _euler_xyz_matrix(rx_deg: float, ry_deg: float, rz_deg: float) -> np.ndarray:
    rx, ry, rz = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    mx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], dtype=np.float32)
    my = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=np.float32)
    mz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], dtype=np.float32)
    return (mz @ my @ mx).astype(np.float32)


def _camera_rotation(yaw_deg: float, pitch_deg: float) -> np.ndarray:
    """View rotation bringing PCB Z-up model into camera space (X right, Y up, Z toward viewer)."""
    # First rotate around Z (yaw/turntable), then tilt around X so Z-up tilts into view
    yaw = math.radians(yaw_deg)
    pitch = math.radians(pitch_deg)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)

    # World Z-up -> camera: start looking from -Y toward +Y with Z up:
    # cam_x = x, cam_y = z, cam_z = -y (before pitch)
    rz = np.array([[cy, -sy, 0.0], [sy, cy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    base = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]], dtype=np.float32)
    rx = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float32)
    return (rx @ base @ rz).astype(np.float32)


def render_3d_preview(
    mesh: PreparedMesh3D,
    width: int,
    height: int,
    *,
    yaw_deg: float = -38.0,
    pitch_deg: float = 32.0,
    zoom: float = 1.0,
    bg_rgb: tuple[int, int, int] = (247, 247, 247),
    supersample: int = 1,
) -> Image.Image:
    """Render a shaded 3D preview image using vectorized numpy projection + Pillow."""
    w = max(64, int(width))
    h = max(64, int(height))
    rw = w * supersample
    rh = h * supersample

    rot = _camera_rotation(yaw_deg, pitch_deg)
    rt = rot.T

    p0 = mesh.v0 @ rt
    p1 = mesh.v1 @ rt
    p2 = mesh.v2 @ rt
    n_cam = mesh.normals @ rt

    # Two-sided shading (STEP shells occasionally have mixed winding) + slight backface culling when safe
    # Using abs(n_cam[:, 2]) ensures zero missing faces even on open STEP shells!
    key_light = np.array([0.40, 0.65, 0.64], dtype=np.float32)
    fill_light = np.array([-0.55, -0.20, 0.81], dtype=np.float32)

    # Flip normal toward camera so every face shades cleanly
    flip = np.where(n_cam[:, 2:3] < 0.0, -1.0, 1.0).astype(np.float32)
    n_vis = n_cam * flip

    d_key = np.clip(n_vis @ key_light, 0.0, 1.0)
    d_fill = np.clip(n_vis @ fill_light, 0.0, 1.0)
    intensity = 0.28 + 0.58 * d_key + 0.22 * d_fill
    # Subtle specular highlight for metallic pins/plastic sheen
    spec = np.power(np.clip(n_vis[:, 2], 0.0, 1.0), 16.0) * 0.14

    shaded = np.clip(mesh.base_rgb * intensity[:, None] + spec[:, None] * 255.0, 0.0, 255.0).astype(np.uint8)

    # Orthographic-perspective blend (gentle perspective looks natural like Altium 3D)
    cam_dist = mesh.radius * 4.2
    scale = (min(rw, rh) * 0.42 * zoom) / mesh.radius

    def _proj(pts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        persp = cam_dist / np.maximum(cam_dist - pts[:, 2], mesh.radius * 0.5)
        sx = rw * 0.5 + pts[:, 0] * scale * persp
        sy = rh * 0.5 - pts[:, 1] * scale * persp
        return sx, sy

    x0, y0 = _proj(p0)
    x1, y1 = _proj(p1)
    x2, y2 = _proj(p2)

    # Painter's algorithm sort: back-to-front by average Z
    z_avg = (p0[:, 2] + p1[:, 2] + p2[:, 2]) * (1.0 / 3.0)
    order = np.argsort(z_avg)

    x0_o = x0[order].tolist()
    y0_o = y0[order].tolist()
    x1_o = x1[order].tolist()
    y1_o = y1[order].tolist()
    x2_o = x2[order].tolist()
    y2_o = y2[order].tolist()
    r_o = shaded[order, 0].tolist()
    g_o = shaded[order, 1].tolist()
    b_o = shaded[order, 2].tolist()

    img = Image.new("RGB", (rw, rh), bg_rgb)
    draw = ImageDraw.Draw(img)
    poly = draw.polygon
    for i in range(len(order)):
        poly(
            (x0_o[i], y0_o[i], x1_o[i], y1_o[i], x2_o[i], y2_o[i]),
            fill=(r_o[i], g_o[i], b_o[i]),
        )

    if supersample > 1:
        img = img.resize((w, h), Image.Resampling.LANCZOS)
    return img


_FONT_CACHE_2D: dict[int, Any] = {}


def _get_2d_font(px_size: int) -> Any:
    sz = max(9, min(36, int(px_size)))
    cached = _FONT_CACHE_2D.get(sz)
    if cached is not None:
        return cached
    try:
        font = ImageFont.truetype("segoeui.ttf", sz)
    except Exception:
        try:
            font = ImageFont.truetype("arial.ttf", sz)
        except Exception:
            font = ImageFont.load_default()
    _FONT_CACHE_2D[sz] = font
    return font


def render_2d_footprint_preview(
    asset: PreviewAsset,
    width: int,
    height: int,
    *,
    zoom: float = 1.0,
) -> Image.Image:
    """Render authentic Altium Designer 2D PCB Footprint preview (jet-black grid, magenta hatch, silver/red pads, teal holes, yellow silkscreen)."""
    w = max(64, int(width))
    h = max(64, int(height))
    ss = 2
    rw, rh = w * ss, h * ss
    img = Image.new("RGB", (rw, rh), (0, 0, 0))
    draw = ImageDraw.Draw(img)

    xs: list[float] = []
    ys: list[float] = []
    body_xs: list[float] = []
    body_ys: list[float] = []
    for p in asset.pads_2d:
        r = max(p["w"], p["h"]) * 0.5
        xs.extend([p["x"] - r, p["x"] + r])
        ys.extend([p["y"] - r, p["y"] + r])
    for tr in asset.tracks_2d:
        xs.extend([tr["x1"], tr["x2"]])
        ys.extend([tr["y1"], tr["y2"]])
        if tr["layer"] in (int(PcbLayer.TOP_OVERLAY), int(PcbLayer.MECHANICAL_13), int(PcbLayer.MECHANICAL_15), int(PcbLayer.MECHANICAL_1)):
            body_xs.extend([tr["x1"], tr["x2"]])
            body_ys.extend([tr["y1"], tr["y2"]])
    for a in asset.arcs_2d:
        xs.extend([a["cx"] - a["r"], a["cx"] + a["r"]])
        ys.extend([a["cy"] - a["r"], a["cy"] + a["r"]])
        if a["layer"] in (int(PcbLayer.TOP_OVERLAY), int(PcbLayer.MECHANICAL_13), int(PcbLayer.MECHANICAL_15), int(PcbLayer.MECHANICAL_1)):
            body_xs.extend([a["cx"] - a["r"], a["cx"] + a["r"]])
            body_ys.extend([a["cy"] - a["r"], a["cy"] + a["r"]])

    if not xs or not ys:
        draw.text((rw // 2 - 42 * ss, rh // 2 - 6 * ss), "No 2D Footprint", fill=(140, 140, 145))
        return img.resize((w, h), Image.Resampling.LANCZOS)

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 20.0)
    span_y = max(max_y - min_y, 20.0)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    scale = min((rw * 0.76) / span_x, (rh * 0.76) / span_y) * zoom

    def to_px(mx: float, my: float) -> tuple[float, float]:
        return (rw * 0.5 + (mx - cx) * scale, rh * 0.5 - (my - cy) * scale)

    # 1. Subtle Altium PCB dot grid
    grid_step_px = 22 * ss
    ox, oy = to_px(0.0, 0.0)
    gx0 = ox % grid_step_px
    gy0 = oy % grid_step_px
    gx = gx0
    while gx < rw:
        gy = gy0
        while gy < rh:
            draw.point((int(gx), int(gy)), fill=(34, 36, 40))
            gy += grid_step_px
        gx += grid_step_px

    # 2. Altium diagonal magenta courtyard / 3D body hatch inside body envelope
    env_xs = body_xs if (body_xs and body_ys) else xs
    env_ys = body_ys if (body_xs and body_ys) else ys
    bx0, by1 = to_px(min(env_xs), min(env_ys))
    bx1, by0 = to_px(max(env_xs), max(env_ys))
    if bx1 > bx0 + 8 and by1 > by0 + 8:
        bw_px = bx1 - bx0
        bh_px = by1 - by0
        hatch_step = 6 * ss
        d_max = bw_px + bh_px
        d = hatch_step
        while d < d_max:
            x_top = bx0 + d
            y_top = by0
            if x_top > bx1:
                y_top = by0 + (x_top - bx1)
                x_top = bx1
            x_bot = bx0
            y_bot = by0 + d
            if y_bot > by1:
                x_bot = bx0 + (y_bot - by1)
                y_bot = by1
            draw.line((x_top, y_top, x_bot, y_bot), fill=(138, 0, 138), width=ss)
            d += hatch_step

    # Layer colors (authentic Altium Designer PCB colors)
    layer_colors = {
        int(PcbLayer.TOP): (212, 34, 34),
        int(PcbLayer.BOTTOM): (48, 110, 225),
        int(PcbLayer.MULTI_LAYER): (188, 188, 192),
        int(PcbLayer.TOP_OVERLAY): (255, 240, 0),
        int(PcbLayer.BOTTOM_OVERLAY): (110, 210, 110),
        int(PcbLayer.MECHANICAL_13): (210, 0, 210),
        int(PcbLayer.MECHANICAL_15): (210, 0, 210),
        int(PcbLayer.MECHANICAL_1): (200, 0, 200),
    }

    # 3. Draw Pads (Altium silver-gray TH w/ teal hole, crimson red Top SMD)
    for p in asset.pads_2d:
        is_th = p["hole"] > 0.1
        col = (188, 188, 192) if is_th else layer_colors.get(p["layer"], (212, 34, 34))
        px, py = to_px(p["x"], p["y"])
        hw = p["w"] * 0.5 * scale
        hh = p["h"] * 0.5 * scale
        if p["shape"] == 1:  # Circle / Oval
            draw.ellipse([px - hw, py - hh, px + hw, py + hh], fill=col)
        else:
            rad = math.radians(p["rot"])
            cr, sr = math.cos(rad), math.sin(rad)
            corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
            pts = [(px + dx * cr + dy * sr, py - dx * sr + dy * cr) for dx, dy in corners]
            draw.polygon(pts, fill=col)

        if is_th:
            hr = max(2.0 * ss, min(min(hw, hh) * 0.85, p["hole"] * 0.5 * scale))
            draw.ellipse([px - hr, py - hr, px + hr, py + hr], fill=(0, 138, 138))

        # Centered Pad Designator (Altium style: legible cream-yellow inside pads)
        pname = str(p.get("name", "") or "").strip()
        if pname and min(hw, hh) >= 7.0 * ss:
            fnt = _get_2d_font(int(max(8 * ss, min(14 * ss, min(hw, hh) * 0.78))))
            try:
                draw.text((px, py), pname, fill=(245, 235, 165), font=fnt, anchor="mm")
            except Exception:
                draw.text((px - 3 * ss, py - 5 * ss), pname, fill=(245, 235, 165), font=fnt)

    # 4. Draw Bright Yellow Silkscreen & Mechanical outlines on top
    for tr in asset.tracks_2d:
        col = layer_colors.get(tr["layer"], (255, 240, 0))
        pw = max(2 * ss, int(round(tr["w"] * scale)))
        p1 = to_px(tr["x1"], tr["y1"])
        p2 = to_px(tr["x2"], tr["y2"])
        draw.line((p1[0], p1[1], p2[0], p2[1]), fill=col, width=pw)

    for a in asset.arcs_2d:
        col = layer_colors.get(a["layer"], (255, 240, 0))
        r_px = a["r"] * scale
        px, py = to_px(a["cx"], a["cy"])
        bbox = [px - r_px, py - r_px, px + r_px, py + r_px]
        aw = max(2 * ss, int(round(0.22 * scale)))
        if abs(a["ea"] - a["sa"]) >= 359.0 or abs(a["ea"] - a["sa"]) < 0.1:
            draw.ellipse(bbox, outline=col, width=aw)
        else:
            # PIL angles are CW from +X; Altium angles are CCW from +X
            draw.arc(bbox, start=-a["ea"], end=-a["sa"], fill=col, width=aw)

    # 5. Origin Crosshair (0, 0)
    draw.line((ox - 7 * ss, oy, ox + 7 * ss, oy), fill=(85, 85, 92), width=ss)
    draw.line((ox, oy - 7 * ss, ox, oy + 7 * ss), fill=(85, 85, 92), width=ss)

    return img.resize((w, h), Image.Resampling.LANCZOS)


def preview_asset_from_parsed_footprint(parsed_fp, *, label: str = "") -> PreviewAsset:
    """Build a 2D PreviewAsset directly from a ParsedFootprint (instant, no .IntLib build needed)."""
    layer_map = {
        1: int(PcbLayer.TOP),
        2: int(PcbLayer.BOTTOM),
        3: int(PcbLayer.TOP_OVERLAY),
        4: int(PcbLayer.BOTTOM_OVERLAY),
        10: int(PcbLayer.MECHANICAL_1),
        11: int(PcbLayer.MULTI_LAYER),
        12: int(PcbLayer.MECHANICAL_13),
        13: int(PcbLayer.MECHANICAL_13),
        15: int(PcbLayer.MECHANICAL_15),
    }

    pads_2d: list[dict[str, Any]] = []
    tracks_2d: list[dict[str, Any]] = []
    arcs_2d: list[dict[str, Any]] = []

    if parsed_fp is not None:
        for p in getattr(parsed_fp, "pads", ()) or ():
            shp = str(getattr(p, "shape", "RECT")).upper()
            shape_code = 1 if shp in ("ELLIPSE", "OVAL", "ROUND", "CIRCLE") else 2
            pads_2d.append(
                {
                    "name": str(getattr(p, "designator", "") or "").strip(),
                    "x": float(p.x_mils),
                    "y": float(p.y_mils),
                    "w": max(4.0, float(p.width_mils)),
                    "h": max(4.0, float(p.height_mils)),
                    "hole": max(0.0, float(getattr(p, "hole_diameter_mils", 0.0) or 0.0)),
                    "rot": float(getattr(p, "rotation_deg", 0.0) or 0.0),
                    "shape": shape_code,
                    "layer": layer_map.get(int(getattr(p, "layer_id", 1) or 1), int(PcbLayer.TOP)),
                }
            )
        for tr in getattr(parsed_fp, "tracks", ()) or ():
            tracks_2d.append(
                {
                    "x1": float(tr.x1_mils),
                    "y1": float(tr.y1_mils),
                    "x2": float(tr.x2_mils),
                    "y2": float(tr.y2_mils),
                    "w": max(2.0, float(getattr(tr, "width_mils", 5.0) or 5.0)),
                    "layer": layer_map.get(int(getattr(tr, "layer_id", 3) or 3), int(PcbLayer.TOP_OVERLAY)),
                }
            )
        for a in getattr(parsed_fp, "arcs", ()) or ():
            arcs_2d.append(
                {
                    "cx": float(a.cx_mils),
                    "cy": float(a.cy_mils),
                    "r": max(1.0, float(a.radius_mils)),
                    "sa": float(a.start_angle_deg),
                    "ea": float(a.end_angle_deg),
                    "layer": layer_map.get(int(getattr(a, "layer_id", 3) or 3), int(PcbLayer.TOP_OVERLAY)),
                }
            )

    fp_name = getattr(parsed_fp, "name", "") if parsed_fp is not None else ""
    return PreviewAsset(
        footprint_name=fp_name or label or "Footprint",
        library_label=label or fp_name or "Footprint",
        mesh_3d=None,
        pads_2d=pads_2d,
        tracks_2d=tracks_2d,
        arcs_2d=arcs_2d,
    )


_RAW_MESH_CACHE: OrderedDict[str, PreparedMesh3D] = OrderedDict()


def _rot_matrix_xyz(rot_x_deg: float, rot_y_deg: float, rot_z_deg: float) -> np.ndarray:
    """Altium 3D body Euler rotation matrix (X -> Y -> Z, degrees)."""
    rx = math.radians(rot_x_deg)
    ry = math.radians(rot_y_deg)
    rz = math.radians(rot_z_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float32)
    Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float32)
    Rz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    return (Rz @ Ry @ Rx).astype(np.float32)


def tessellate_step_raw_mm(step_bytes: bytes, *, max_triangles: int = 8500) -> PreparedMesh3D:
    """Tessellate STEP bytes keeping TRUE original STEP coordinates in mm (uncentered)."""
    key = hashlib.sha256(step_bytes).hexdigest()
    cached = _RAW_MESH_CACHE.get(key)
    if cached is not None:
        _RAW_MESH_CACHE.move_to_end(key)
        return cached

    tess = None
    for deflection in (0.28, 0.55, 1.0):
        req = geometer.ModelTessellationRequestA0(
            schema="geometry.model_tessellation.request.a0",
            linear_deflection_mm=deflection,
            max_triangles=max_triangles,
        )
        try:
            tess = geometer.model_tessellation(step_bytes, options=req, timeout=20.0)
            break
        except Exception:
            continue
    if tess is None:
        req = geometer.ModelTessellationRequestA0(
            schema="geometry.model_tessellation.request.a0",
            linear_deflection_mm=1.2,
            max_triangles=35000,
        )
        tess = geometer.model_tessellation(step_bytes, options=req, timeout=25.0)

    v0_list: list[np.ndarray] = []
    v1_list: list[np.ndarray] = []
    v2_list: list[np.ndarray] = []
    rgb_list: list[np.ndarray] = []
    default_rgb = np.array([150.0, 155.0, 162.0], dtype=np.float32)

    for mesh in tess.mesh_collection.meshes:
        if not mesh.positions or not mesh.indices:
            continue
        pos = np.asarray(mesh.positions, dtype=np.float32).reshape(-1, 3)
        idx = np.asarray(mesh.indices, dtype=np.int32).reshape(-1, 3)
        tri_count = idx.shape[0]
        if tri_count == 0:
            continue

        v0_list.append(pos[idx[:, 0]])
        v1_list.append(pos[idx[:, 1]])
        v2_list.append(pos[idx[:, 2]])

        mats = mesh.materials or ()
        if mats:
            mat_colors = np.array(
                [
                    [
                        max(0.0, min(1.0, float(m.color[0]))) * 255.0,
                        max(0.0, min(1.0, float(m.color[1]))) * 255.0,
                        max(0.0, min(1.0, float(m.color[2]))) * 255.0,
                    ]
                    if getattr(m, "color", None) is not None
                    else default_rgb
                    for m in mats
                ],
                dtype=np.float32,
            )
            if mesh.triangle_material_indices is not None and len(mesh.triangle_material_indices) == tri_count:
                m_idx = np.asarray(mesh.triangle_material_indices, dtype=np.int32)
                colors = mat_colors[m_idx]
            else:
                colors = np.broadcast_to(mat_colors[0], (tri_count, 3)).copy()
        else:
            colors = np.broadcast_to(default_rgb, (tri_count, 3)).copy()

        luma = colors[:, 0] * 0.299 + colors[:, 1] * 0.587 + colors[:, 2] * 0.114
        too_dark = luma < 28.0
        if np.any(too_dark):
            colors[too_dark] = np.clip(colors[too_dark] + 42.0, 0.0, 255.0)
        rgb_list.append(colors)

    if not v0_list:
        raise ValueError("STEP file contains no drawable 3D triangles.")

    v0 = np.concatenate(v0_list, axis=0)
    v1 = np.concatenate(v1_list, axis=0)
    v2 = np.concatenate(v2_list, axis=0)
    base_rgb = np.concatenate(rgb_list, axis=0)

    e1 = v1 - v0
    e2 = v2 - v0
    normals = np.cross(e1, e2)
    lens = np.linalg.norm(normals, axis=1, keepdims=True)
    valid = lens[:, 0] > 1e-8
    v0, v1, v2 = v0[valid], v1[valid], v2[valid]
    base_rgb = base_rgb[valid]
    normals = normals[valid] / lens[valid]

    all_v = np.concatenate([v0, v1, v2], axis=0)
    vmin = all_v.min(axis=0)
    vmax = all_v.max(axis=0)
    size = vmax - vmin
    radius = float(np.max(np.linalg.norm(all_v - (vmin + vmax) * 0.5, axis=1)))
    if radius < 1e-4:
        radius = 1.0

    prepared = PreparedMesh3D(
        v0=v0,
        v1=v1,
        v2=v2,
        normals=normals,
        base_rgb=base_rgb,
        radius=radius,
        size_mm=(float(size[0]), float(size[1]), float(size[2])),
    )
    _RAW_MESH_CACHE[key] = prepared
    _RAW_MESH_CACHE.move_to_end(key)
    while len(_RAW_MESH_CACHE) > 8:
        _RAW_MESH_CACHE.popitem(last=False)
    return prepared


def compute_rotated_mesh_bounds_mm(
    raw_mesh: PreparedMesh3D,
    rot_x_deg: float,
    rot_y_deg: float,
    rot_z_deg: float,
) -> tuple[float, float, float, float, float, float]:
    """Return (xmin, xmax, ymin, ymax, zmin, zmax) in mm after Euler rotation."""
    R = _rot_matrix_xyz(rot_x_deg, rot_y_deg, rot_z_deg)
    all_v = np.concatenate([raw_mesh.v0, raw_mesh.v1, raw_mesh.v2], axis=0) @ R.T
    vmin = all_v.min(axis=0)
    vmax = all_v.max(axis=0)
    return (
        float(vmin[0]),
        float(vmax[0]),
        float(vmin[1]),
        float(vmax[1]),
        float(vmin[2]),
        float(vmax[2]),
    )


def render_3d_with_footprint(
    raw_mesh: PreparedMesh3D | None,
    pads_2d: list[dict[str, Any]],
    tracks_2d: list[dict[str, Any]],
    arcs_2d: list[dict[str, Any]],
    width: int,
    height: int,
    *,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    rot_z_deg: float = 0.0,
    offset_x_mm: float = 0.0,
    offset_y_mm: float = 0.0,
    standoff_z_mm: float = 0.0,
    yaw_deg: float = -38.0,
    pitch_deg: float = 32.0,
    zoom: float = 1.0,
    pan_x_px: float = 0.0,
    pan_y_px: float = 0.0,
    supersample: int = 1,
) -> Image.Image:
    """Render 3D PCB footprint plane (Z=0) together with transformed 3D STEP model."""
    w = max(80, int(width))
    h = max(80, int(height))
    ss = max(1, min(2, int(supersample)))
    rw, rh = w * ss, h * ss

    img = Image.new("RGB", (rw, rh), (34, 36, 40))
    draw = ImageDraw.Draw(img)

    mils_to_mm = 0.0254

    # 1. Transform STEP mesh into PCB world coordinates (mm)
    mv0 = mv1 = mv2 = mnorm = mrgb = None
    pts_for_bounds: list[np.ndarray] = []
    if raw_mesh is not None:
        R_model = _rot_matrix_xyz(rot_x_deg, rot_y_deg, rot_z_deg)
        shift = np.array([offset_x_mm, offset_y_mm, standoff_z_mm], dtype=np.float32)
        mv0 = raw_mesh.v0 @ R_model.T + shift
        mv1 = raw_mesh.v1 @ R_model.T + shift
        mv2 = raw_mesh.v2 @ R_model.T + shift
        mnorm = raw_mesh.normals @ R_model.T
        mrgb = raw_mesh.base_rgb
        pts_for_bounds.extend([mv0, mv1, mv2])

    # Collect footprint bounds in mm
    fp_xs: list[float] = []
    fp_ys: list[float] = []
    for p in pads_2d:
        px, py = p["x"] * mils_to_mm, p["y"] * mils_to_mm
        pr = max(p["w"], p["h"]) * 0.5 * mils_to_mm
        fp_xs.extend([px - pr, px + pr])
        fp_ys.extend([py - pr, py + pr])
    for tr in tracks_2d:
        fp_xs.extend([tr["x1"] * mils_to_mm, tr["x2"] * mils_to_mm])
        fp_ys.extend([tr["y1"] * mils_to_mm, tr["y2"] * mils_to_mm])
    if fp_xs and fp_ys:
        fp_pts = np.array(
            [
                [min(fp_xs), min(fp_ys), 0.0],
                [max(fp_xs), max(fp_ys), 0.0],
            ],
            dtype=np.float32,
        )
        pts_for_bounds.append(fp_pts)

    if not pts_for_bounds:
        draw.text((rw // 2 - 60, rh // 2 - 6), "Load .IntLib & .STEP", fill=(150, 150, 155))
        return img.resize((w, h), Image.Resampling.LANCZOS) if ss > 1 else img

    all_scene = np.concatenate(pts_for_bounds, axis=0)
    smin = all_scene.min(axis=0)
    smax = all_scene.max(axis=0)
    scene_center = (smin + smax) * 0.5
    scene_radius = float(np.max(np.linalg.norm(all_scene - scene_center, axis=1)))
    if scene_radius < 1.0:
        scene_radius = 5.0

    # Camera rotation matrix (same Altium convention as render_3d_preview)
    yaw = math.radians(yaw_deg)
    pitch = math.radians(pitch_deg)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    Rz_cam = np.array([[cy, -sy, 0.0], [sy, cy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    Rx_cam = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float32)
    R_cam = (Rx_cam @ Rz_cam).astype(np.float32)

    scale = (min(rw, rh) * 0.42 * float(zoom)) / scene_radius
    cx_px = rw * 0.5 + float(pan_x_px) * ss
    cy_px = rh * 0.5 + float(pan_y_px) * ss

    def proj(pt3: np.ndarray) -> tuple[float, float, float]:
        q = (pt3 - scene_center) @ R_cam.T
        return (float(cx_px + q[0] * scale), float(cy_px - q[2] * scale), float(q[1]))

    # 2. Build SOLID 1.6 mm thick FR4 PCB board (Z = 0.0 top surface down to Z = -1.6 mm bottom)
    pcb_thick = 1.6
    pad_margin = max(2.8, scene_radius * 0.25)
    bx0 = min(fp_xs) - pad_margin if fp_xs else -5.0
    bx1 = max(fp_xs) + pad_margin if fp_xs else 5.0
    by0 = min(fp_ys) - pad_margin if fp_ys else -5.0
    by1 = max(fp_ys) + pad_margin if fp_ys else 5.0

    # Helper to draw the solid 1.6mm FR4 board + top/bottom pads + silkscreen + pin numbers
    def _draw_pcb_board_and_features() -> None:
        # Subdivide board box faces cleanly into 6 faces (sorted by camera depth!)
        p_t0 = np.array([bx0, by0, 0.0], dtype=np.float32)
        p_t1 = np.array([bx1, by0, 0.0], dtype=np.float32)
        p_t2 = np.array([bx1, by1, 0.0], dtype=np.float32)
        p_t3 = np.array([bx0, by1, 0.0], dtype=np.float32)
        p_b0 = np.array([bx0, by0, -pcb_thick], dtype=np.float32)
        p_b1 = np.array([bx1, by0, -pcb_thick], dtype=np.float32)
        p_b2 = np.array([bx1, by1, -pcb_thick], dtype=np.float32)
        p_b3 = np.array([bx0, by1, -pcb_thick], dtype=np.float32)

        board_faces = [
            # (4 corners, fill RGB, outline RGB, is_top, is_bottom)
            ([p_b0, p_b1, p_b2, p_b3], (20, 56, 34), (42, 92, 58), False, True),
            ([p_t0, p_t1, p_b1, p_b0], (128, 120, 82), (92, 86, 58), False, False),
            ([p_t1, p_t2, p_b2, p_b1], (112, 105, 72), (82, 76, 52), False, False),
            ([p_t2, p_t3, p_b3, p_b2], (120, 112, 76), (88, 82, 55), False, False),
            ([p_t3, p_t0, p_b0, p_b3], (136, 128, 88), (96, 90, 62), False, False),
            ([p_t0, p_t1, p_t2, p_t3], (26, 76, 45), (56, 126, 78), True, False),
        ]
        face_items = []
        for corners, fill_c, out_c, is_top, is_bot in board_faces:
            pr = [proj(c) for c in corners]
            avg_d = sum(q[2] for q in pr) / 4.0
            face_items.append((avg_d, pr, fill_c, out_c, is_top, is_bot))
        # Draw back-to-front by camera depth
        face_items.sort(key=lambda x: x[0], reverse=True)

        viewing_top = pitch_deg >= -2.0
        for _d, pr, fill_c, out_c, is_top, is_bot in face_items:
            draw.polygon([(q[0], q[1]) for q in pr], fill=fill_c, outline=out_c)
            if is_top and viewing_top:
                _draw_pads_and_silk(z_pad=0.02, z_silk=0.03, draw_silk=True, draw_labels=True)
            elif is_bot and not viewing_top:
                _draw_pads_and_silk(z_pad=-pcb_thick - 0.02, z_silk=-pcb_thick - 0.03, draw_silk=False, draw_labels=True)

    def _draw_pads_and_silk(*, z_pad: float, z_silk: float, draw_silk: bool, draw_labels: bool) -> None:
        # Pads
        for p in pads_2d:
            is_th = p["hole"] > 0.1
            if not draw_silk and not is_th and p["layer"] != int(PcbLayer.BOTTOM):
                continue
            px = p["x"] * mils_to_mm
            py = p["y"] * mils_to_mm
            hw = p["w"] * 0.5 * mils_to_mm
            hh = p["h"] * 0.5 * mils_to_mm
            col = (212, 178, 80) if is_th else (210, 72, 62)
            if p["shape"] == 1:
                n_seg = 12
                ring = [
                    proj(np.array([px + hw * math.cos(2 * math.pi * k / n_seg), py + hh * math.sin(2 * math.pi * k / n_seg), z_pad], dtype=np.float32))
                    for k in range(n_seg)
                ]
                draw.polygon([(q[0], q[1]) for q in ring], fill=col)
            else:
                rad = math.radians(p["rot"])
                cr, sr = math.cos(rad), math.sin(rad)
                rect_pts = []
                for dx, dy in [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]:
                    wx = px + dx * cr - dy * sr
                    wy = py + dx * sr + dy * cr
                    rect_pts.append(proj(np.array([wx, wy, z_pad], dtype=np.float32)))
                draw.polygon([(q[0], q[1]) for q in rect_pts], fill=col)
            if is_th:
                hr = p["hole"] * 0.5 * mils_to_mm
                ring_h = [
                    proj(np.array([px + hr * math.cos(2 * math.pi * k / 10), py + hr * math.sin(2 * math.pi * k / 10), z_pad + (0.01 if z_pad > 0 else -0.01)], dtype=np.float32))
                    for k in range(10)
                ]
                draw.polygon([(q[0], q[1]) for q in ring_h], fill=(22, 24, 28))
            if draw_labels:
                pname = str(p.get("name", "") or "").strip()
                if pname:
                    lp = proj(np.array([px, py, z_silk + (0.02 if z_silk > 0 else -0.02)], dtype=np.float32))
                    lbl_col = (255, 240, 120) if pname == "1" else (235, 235, 240)
                    draw.text((lp[0] + 4 * ss, lp[1] - 6 * ss), pname, fill=lbl_col)

        if draw_silk:
            for tr in tracks_2d:
                p1 = proj(np.array([tr["x1"] * mils_to_mm, tr["y1"] * mils_to_mm, z_silk], dtype=np.float32))
                p2 = proj(np.array([tr["x2"] * mils_to_mm, tr["y2"] * mils_to_mm, z_silk], dtype=np.float32))
                draw.line((p1[0], p1[1], p2[0], p2[1]), fill=(238, 212, 74), width=max(1, ss))
            for a in arcs_2d:
                acx = a["cx"] * mils_to_mm
                acy = a["cy"] * mils_to_mm
                ar = a["r"] * mils_to_mm
                sa = float(a["sa"])
                ea = float(a["ea"])
                sweep = (ea - sa) % 360.0
                if sweep < 1.0:
                    sweep = 360.0
                n_steps = max(8, int(sweep / 15.0))
                pts_arc = []
                for k in range(n_steps + 1):
                    ang = math.radians(sa + sweep * (k / n_steps))
                    pts_arc.append(proj(np.array([acx + ar * math.cos(ang), acy + ar * math.sin(ang), z_silk], dtype=np.float32)))
                if len(pts_arc) >= 2:
                    draw.line([(q[0], q[1]) for q in pts_arc], fill=(238, 212, 74), width=max(1, ss))

    # Helper to draw a subset of transformed 3D STEP triangles by mask
    def _draw_mesh_subset(mask: np.ndarray | None) -> None:
        if mv0 is None or mv1 is None or mv2 is None or mnorm is None or mrgb is None:
            return
        if mask is not None:
            if not np.any(mask):
                return
            sv0, sv1, sv2, sn, sc = mv0[mask], mv1[mask], mv2[mask], mnorm[mask], mrgb[mask]
        else:
            sv0, sv1, sv2, sn, sc = mv0, mv1, mv2, mnorm, mrgb

        tv0 = (sv0 - scene_center) @ R_cam.T
        tv1 = (sv1 - scene_center) @ R_cam.T
        tv2 = (sv2 - scene_center) @ R_cam.T
        tn = sn @ R_cam.T

        depths = (tv0[:, 1] + tv1[:, 1] + tv2[:, 1]) / 3.0
        order = np.argsort(depths)[::-1]

        l1 = np.array([0.42, -0.58, 0.70], dtype=np.float32)
        l1 /= np.linalg.norm(l1)
        l2 = np.array([-0.55, -0.35, 0.45], dtype=np.float32)
        l2 /= np.linalg.norm(l2)

        d1 = np.abs(tn @ l1)
        d2 = np.abs(tn @ l2)
        shade = np.clip(0.34 + 0.54 * d1 + 0.18 * d2, 0.24, 1.05)

        px0 = cx_px + tv0[:, 0] * scale
        py0 = cy_px - tv0[:, 2] * scale
        px1 = cx_px + tv1[:, 0] * scale
        py1 = cy_px - tv1[:, 2] * scale
        px2 = cx_px + tv2[:, 0] * scale
        py2 = cy_px - tv2[:, 2] * scale

        lit = np.clip(sc * shade[:, None], 0.0, 255.0).astype(np.uint8)
        for i in order:
            c = (int(lit[i, 0]), int(lit[i, 1]), int(lit[i, 2]))
            draw.polygon(
                ((float(px0[i]), float(py0[i])), (float(px1[i]), float(py1[i])), (float(px2[i]), float(py2[i]))),
                fill=c,
            )

    # 3. True occlusion order relative to the 1.6mm solid PCB plane!
    #    - When viewing from TOP (pitch >= 0): draw below-board pins FIRST, then SOLID 1.6mm PCB, then above-board body!
    #    - When viewing from BOTTOM (pitch < 0): draw above-board body FIRST, then SOLID 1.6mm PCB, then below-board pins!
    if mv0 is not None and mv1 is not None and mv2 is not None:
        tri_z_mid = (mv0[:, 2] + mv1[:, 2] + mv2[:, 2]) / 3.0
        above_mask = tri_z_mid >= -0.05
        below_mask = ~above_mask
        if pitch_deg >= 0.0:
            _draw_mesh_subset(below_mask)
            _draw_pcb_board_and_features()
            _draw_mesh_subset(above_mask)
        else:
            _draw_mesh_subset(above_mask)
            _draw_pcb_board_and_features()
            _draw_mesh_subset(below_mask)
    else:
        _draw_pcb_board_and_features()

    # 4. Crisp labeled XYZ origin gizmo (+X Red, +Y Green, +Z Blue) + TOP/BOTTOM badge
    axis_len = max(1.8, scene_radius * 0.28)
    o_pt = proj(np.array([0.0, 0.0, 0.04], dtype=np.float32))
    for vec, col, lbl in [
        (np.array([axis_len, 0.0, 0.04], dtype=np.float32), (235, 80, 80), "+X"),
        (np.array([0.0, axis_len, 0.04], dtype=np.float32), (80, 220, 100), "+Y"),
        (np.array([0.0, 0.0, axis_len + 0.04], dtype=np.float32), (80, 165, 250), "+Z"),
    ]:
        ep = proj(vec)
        draw.line((o_pt[0], o_pt[1], ep[0], ep[1]), fill=col, width=max(1, ss))
        draw.text((ep[0] + 2 * ss, ep[1] - 5 * ss), lbl, fill=col)

    view_badge = "TOP SIDE (+Z)  •  PCB 1.6 mm" if pitch_deg >= 0.0 else "BOTTOM SIDE (-Z)  •  PCB 1.6 mm"
    draw.text((8 * ss, 6 * ss), view_badge, fill=(195, 200, 210))

    if ss > 1:
        img = img.resize((w, h), Image.Resampling.LANCZOS)
    return img

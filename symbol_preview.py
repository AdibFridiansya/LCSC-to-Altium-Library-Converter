"""Fast, high-DPI schematic symbol preview renderer (Pillow, 2x supersampled).

Renders any ``AltiumSymbol`` (built from EasyEDA or loaded from Celestial Altium Library)
onto an Altium Designer schematic sheet canvas with subtle 100-mil grid and crisp pin labels.
"""

from __future__ import annotations

import math
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# Altium Designer schematic sheet palette
SHEET_BG = (250, 249, 240)       # Classic Altium warm cream-white sheet
GRID_DOT = (214, 212, 200)       # Subtle 100-mil schematic grid dots
PIN_HOTSPOT = (180, 36, 36)      # Tiny electrical hotspot cue at pin outer tip
PIN_NUM_COLOR = (30, 30, 34)
PIN_NAME_COLOR = (25, 25, 90)


def _load_font(px: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        ["segoeuib.ttf", "arialbd.ttf", "consolab.ttf"]
        if bold
        else ["segoeui.ttf", "arial.ttf", "consola.ttf"]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, px)
        except Exception:
            continue
    return ImageFont.load_default()


def _rgb(color_rgb: tuple[int, int, int] | None, fallback: tuple[int, int, int] = (0, 0, 128)) -> tuple[int, int, int]:
    if color_rgb and len(color_rgb) == 3:
        return (int(color_rgb[0]), int(color_rgb[1]), int(color_rgb[2]))
    return fallback


def _pin_dir_unit(orientation: int) -> tuple[float, float]:
    """Altium pin orientation (0=0° right, 1=90° up, 2=180° left, 3=270° down)."""
    o = int(orientation) % 4
    if o == 0:
        return (1.0, 0.0)
    if o == 1:
        return (0.0, 1.0)
    if o == 2:
        return (-1.0, 0.0)
    return (0.0, -1.0)


def _sample_arc_mils(
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    start_deg: float,
    end_deg: float,
) -> list[tuple[float, float]]:
    """Sample an Altium CCW arc from start_deg to end_deg in schematic mils."""
    s = float(start_deg) % 360.0
    e = float(end_deg) % 360.0
    sweep = (e - s) % 360.0
    if sweep <= 1e-4:
        sweep = 360.0
    steps = max(12, int(round(sweep / 6.0)))
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        ang = math.radians(s + sweep * (i / steps))
        pts.append((cx + rx * math.cos(ang), cy + ry * math.sin(ang)))
    return pts


def _sample_bezier_mils(ctrl: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if len(ctrl) < 4:
        return ctrl
    pts: list[tuple[float, float]] = []
    # Cubic Bezier segments (Altium stores 3k+1 control points)
    i = 0
    while i + 3 < len(ctrl):
        p0, p1, p2, p3 = ctrl[i], ctrl[i + 1], ctrl[i + 2], ctrl[i + 3]
        steps = 16
        for k in range(steps + 1):
            t = k / steps
            mt = 1.0 - t
            x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
            y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
            pts.append((x, y))
        i += 3
    return pts or ctrl


def _compute_bounds_mils(symbol: Any) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []

    def add_pt(x: float, y: float) -> None:
        xs.append(float(x))
        ys.append(float(y))

    for r in symbol.rectangles:
        if getattr(r, "owner_part_id", 1) not in (0, 1):
            continue
        p1, p2 = r.location_mils, r.corner_mils
        add_pt(p1.x_mils, p1.y_mils)
        add_pt(p2.x_mils, p2.y_mils)

    for ln in symbol.lines:
        if getattr(ln, "owner_part_id", 1) not in (0, 1):
            continue
        p1, p2 = ln.location_mils, ln.corner_mils
        add_pt(p1.x_mils, p1.y_mils)
        add_pt(p2.x_mils, p2.y_mils)

    for pl in list(symbol.polylines) + list(symbol.polygons) + list(symbol.beziers):
        if getattr(pl, "owner_part_id", 1) not in (0, 1):
            continue
        for pt in pl.points_mils:
            add_pt(pt.x_mils, pt.y_mils)

    for a in symbol.arcs:
        if getattr(a, "owner_part_id", 1) not in (0, 1):
            continue
        c = a.location_mils
        rad = float(a.radius_mils)
        for px, py in _sample_arc_mils(c.x_mils, c.y_mils, rad, rad, a.start_angle, a.end_angle):
            add_pt(px, py)

    for ea in getattr(symbol, "elliptical_arcs", []):
        if getattr(ea, "owner_part_id", 1) not in (0, 1):
            continue
        c = ea.location_mils
        rx = float(ea.radius_mils)
        ry = float(getattr(ea, "secondary_radius_mils", None) or rx)
        for px, py in _sample_arc_mils(c.x_mils, c.y_mils, rx, ry, ea.start_angle, ea.end_angle):
            add_pt(px, py)

    for e in symbol.ellipses:
        if getattr(e, "owner_part_id", 1) not in (0, 1):
            continue
        c = e.location_mils
        rx = float(e.radius_mils)
        ry = float(e.secondary_radius_mils or rx)
        add_pt(c.x_mils - rx, c.y_mils - ry)
        add_pt(c.x_mils + rx, c.y_mils + ry)

    for pin in symbol.pins:
        if getattr(pin, "owner_part_id", 1) not in (0, 1):
            continue
        if getattr(pin, "is_hidden", False):
            continue
        dx, dy = _pin_dir_unit(pin.orientation)
        add_pt(pin.x_mils, pin.y_mils)
        add_pt(pin.x_mils + dx * pin.length_mils, pin.y_mils + dy * pin.length_mils)

    if not xs:
        return (-200.0, -200.0, 200.0, 200.0)
    return (min(xs), min(ys), max(xs), max(ys))


def render_symbol_preview(
    symbol: Any,
    width: int,
    height: int,
    *,
    pin_map: dict[str, str] | None = None,
    badge_text: str | None = None,
    badge_color: tuple[int, int, int] = (0, 122, 204),
    show_pin_numbers: bool = True,
    show_pin_names: bool = True,
    supersample: int = 2,
) -> Image.Image:
    """Render an AltiumSymbol into a crisp RGB PIL Image suitable for Tkinter/CTk display."""
    ss = max(1, int(supersample))
    w_px = max(60, int(width)) * ss
    h_px = max(60, int(height)) * ss

    img = Image.new("RGB", (w_px, h_px), SHEET_BG)
    draw = ImageDraw.Draw(img)

    min_x, min_y, max_x, max_y = _compute_bounds_mils(symbol)
    span_x = max(160.0, max_x - min_x)
    span_y = max(120.0, max_y - min_y)

    # Comfortable padding so pin numbers & badge never clip
    pad_l = w_px * 0.14
    pad_r = w_px * 0.14
    pad_t = h_px * (0.20 if badge_text else 0.14)
    pad_b = h_px * 0.14

    avail_w = max(20.0, w_px - pad_l - pad_r)
    avail_h = max(20.0, h_px - pad_t - pad_b)
    scale = min(avail_w / span_x, avail_h / span_y)

    cx_mils = (min_x + max_x) * 0.5
    cy_mils = (min_y + max_y) * 0.5
    cx_px = pad_l + avail_w * 0.5
    cy_px = pad_t + avail_h * 0.5

    def to_px(xm: float, ym: float) -> tuple[float, float]:
        # Schematic +Y is UP, image +Y is DOWN
        return (cx_px + (xm - cx_mils) * scale, cy_px - (ym - cy_mils) * scale)

    # 1. Subtle 100-mil Altium schematic dot grid
    grid_step = 100.0
    if grid_step * scale < 10.0 * ss:
        grid_step = 200.0
    if grid_step * scale >= 8.0 * ss:
        gx0 = math.floor((cx_mils - (w_px / scale) * 0.55) / grid_step) * grid_step
        gx1 = math.ceil((cx_mils + (w_px / scale) * 0.55) / grid_step) * grid_step
        gy0 = math.floor((cy_mils - (h_px / scale) * 0.55) / grid_step) * grid_step
        gy1 = math.ceil((cy_mils + (h_px / scale) * 0.55) / grid_step) * grid_step
        dot_r = max(1, ss // 2)
        gx = gx0
        while gx <= gx1:
            gy = gy0
            while gy <= gy1:
                px, py = to_px(gx, gy)
                if 0 <= px < w_px and 0 <= py < h_px:
                    draw.rectangle([px - dot_r, py - dot_r, px + dot_r, py + dot_r], fill=GRID_DOT)
                gy += grid_step
            gx += grid_step

    def stroke_w(lw_enum) -> int:
        # Altium LineWidth: SMALLEST=0, SMALL=1, MEDIUM=2, LARGE=3
        val = int(lw_enum) if lw_enum is not None else 1
        base = {0: 1.0, 1: 1.5, 2: 2.4, 3: 3.4}.get(val, 1.5)
        return max(ss, int(round(base * ss)))

    # 2. Filled Rectangles first (e.g. IC yellow body)
    for r in symbol.rectangles:
        if getattr(r, "owner_part_id", 1) not in (0, 1):
            continue
        p1 = to_px(r.location_mils.x_mils, r.location_mils.y_mils)
        p2 = to_px(r.corner_mils.x_mils, r.corner_mils.y_mils)
        x0, x1 = min(p1[0], p2[0]), max(p1[0], p2[0])
        y0, y1 = min(p1[1], p2[1]), max(p1[1], p2[1])
        fill_col = _rgb(r.area_color_rgb, (255, 255, 176)) if getattr(r, "is_solid", False) else None
        out_col = _rgb(r.color_rgb, (128, 0, 0))
        draw.rectangle([x0, y0, x1, y1], fill=fill_col, outline=out_col, width=stroke_w(r.line_width))

    # 3. Polygons (diode triangles, LED arrows, etc.)
    for pg in symbol.polygons:
        if getattr(pg, "owner_part_id", 1) not in (0, 1):
            continue
        pts = [to_px(pt.x_mils, pt.y_mils) for pt in pg.points_mils]
        if len(pts) < 3:
            continue
        fill_col = _rgb(pg.area_color_rgb, _rgb(pg.color_rgb, (0, 0, 255))) if getattr(pg, "is_solid", False) else None
        out_col = _rgb(pg.color_rgb, (0, 0, 255))
        draw.polygon(pts, fill=fill_col, outline=out_col)
        # Re-stroke outline for crisp thickness
        draw.line(pts + [pts[0]], fill=out_col, width=stroke_w(pg.line_width), joint="curve")

    # 4. Ellipses
    for e in symbol.ellipses:
        if getattr(e, "owner_part_id", 1) not in (0, 1):
            continue
        c = e.location_mils
        rx = abs(float(e.radius_mils))
        ry = abs(float(e.secondary_radius_mils or rx))
        p0 = to_px(c.x_mils - rx, c.y_mils + ry)
        p1 = to_px(c.x_mils + rx, c.y_mils - ry)
        ex0, ex1 = min(p0[0], p1[0]), max(p0[0], p1[0])
        ey0, ey1 = min(p0[1], p1[1]), max(p0[1], p1[1])
        if ex1 - ex0 < 0.5 or ey1 - ey0 < 0.5:
            continue
        fill_col = _rgb(e.area_color_rgb, (255, 255, 176)) if getattr(e, "is_solid", False) else None
        out_col = _rgb(e.color_rgb, (0, 0, 255))
        draw.ellipse([ex0, ey0, ex1, ey1], fill=fill_col, outline=out_col, width=stroke_w(e.line_width))

    # 5. Polylines
    for pl in symbol.polylines:
        if getattr(pl, "owner_part_id", 1) not in (0, 1):
            continue
        pts = [to_px(pt.x_mils, pt.y_mils) for pt in pl.points_mils]
        if len(pts) >= 2:
            draw.line(pts, fill=_rgb(pl.color_rgb, (0, 0, 255)), width=stroke_w(pl.line_width), joint="curve")

    # 6. Lines
    for ln in symbol.lines:
        if getattr(ln, "owner_part_id", 1) not in (0, 1):
            continue
        p1 = to_px(ln.location_mils.x_mils, ln.location_mils.y_mils)
        p2 = to_px(ln.corner_mils.x_mils, ln.corner_mils.y_mils)
        draw.line([p1, p2], fill=_rgb(ln.color_rgb, (0, 0, 255)), width=stroke_w(ln.line_width))

    # 7. Arcs & Elliptical Arcs
    for a in symbol.arcs:
        if getattr(a, "owner_part_id", 1) not in (0, 1):
            continue
        c = a.location_mils
        rad = float(a.radius_mils)
        arc_pts = [
            to_px(px, py)
            for px, py in _sample_arc_mils(c.x_mils, c.y_mils, rad, rad, a.start_angle, a.end_angle)
        ]
        if len(arc_pts) >= 2:
            draw.line(arc_pts, fill=_rgb(a.color_rgb, (0, 0, 255)), width=stroke_w(a.line_width), joint="curve")

    for ea in getattr(symbol, "elliptical_arcs", []):
        if getattr(ea, "owner_part_id", 1) not in (0, 1):
            continue
        c = ea.location_mils
        rx = float(ea.radius_mils)
        ry = float(getattr(ea, "secondary_radius_mils", None) or rx)
        arc_pts = [
            to_px(px, py)
            for px, py in _sample_arc_mils(c.x_mils, c.y_mils, rx, ry, ea.start_angle, ea.end_angle)
        ]
        if len(arc_pts) >= 2:
            draw.line(arc_pts, fill=_rgb(ea.color_rgb, (0, 0, 255)), width=stroke_w(ea.line_width), joint="curve")

    # 8. Beziers
    for bz in symbol.beziers:
        if getattr(bz, "owner_part_id", 1) not in (0, 1):
            continue
        ctrl = [(pt.x_mils, pt.y_mils) for pt in bz.points_mils]
        pts = [to_px(px, py) for px, py in _sample_bezier_mils(ctrl)]
        if len(pts) >= 2:
            draw.line(pts, fill=_rgb(bz.color_rgb, (0, 0, 255)), width=stroke_w(bz.line_width), joint="curve")

    # 9. Labels (small text inside symbol body, e.g. '+')
    lbl_font = _load_font(max(9 * ss, int(round(10 * ss))), bold=True)
    for lb in symbol.labels:
        if getattr(lb, "owner_part_id", 1) not in (0, 1) or getattr(lb, "is_hidden", False):
            continue
        txt = (lb.text or "").strip()
        if not txt or len(txt) > 12:
            continue
        px, py = to_px(lb.location_mils.x_mils, lb.location_mils.y_mils)
        draw.text((px, py), txt, fill=_rgb(lb.color_rgb, (0, 0, 128)), font=lbl_font, anchor="mm")

    # 10. Pins + Pin Numbers (showing remapped designators if pin_map provided!)
    visible_pins = [
        p for p in symbol.pins
        if getattr(p, "owner_part_id", 1) in (0, 1) and not getattr(p, "is_hidden", False)
    ]
    n_pins = len(visible_pins)
    pin_w = max(ss, int(round(1.5 * ss)))
    num_font_size = max(8 * ss, int(round((10 if n_pins <= 8 else 8) * ss)))
    num_font = _load_font(num_font_size, bold=True)
    name_font = _load_font(max(7 * ss, int(round(8 * ss))), bold=False)

    for pin in visible_pins:
        dx, dy = _pin_dir_unit(pin.orientation)
        bx, by = pin.x_mils, pin.y_mils
        ex, ey = bx + dx * pin.length_mils, by + dy * pin.length_mils
        p_body = to_px(bx, by)
        p_end = to_px(ex, ey)

        draw.line([p_body, p_end], fill=(20, 20, 24), width=pin_w)

        # Tiny connection dot at outer pin tip
        hr = max(2, int(round(2.0 * ss)))
        draw.ellipse(
            [p_end[0] - hr, p_end[1] - hr, p_end[0] + hr, p_end[1] + hr],
            fill=PIN_HOTSPOT,
        )

        # Remapped pin designator (number)
        orig_des = str(pin.designator or "").strip()
        shown_des = pin_map.get(orig_des, orig_des) if pin_map else orig_des

        # Always show pin numbers for <= 12 pins (essential for verifying polarity / pinout!)
        if show_pin_numbers and shown_des and (n_pins <= 16):
            mid_x = (p_body[0] + p_end[0]) * 0.5
            mid_y = (p_body[1] + p_end[1]) * 0.5
            off = 7 * ss
            if abs(dx) > 0.5:
                tx, ty = mid_x, mid_y - off
                anchor = "mb"
            else:
                tx, ty = mid_x - off, mid_y
                anchor = "rm"
            draw.text((tx, ty), shown_des, fill=PIN_NUM_COLOR, font=num_font, anchor=anchor)

        # Pin name inside body for small discrete/IC previews when non-numeric & meaningful
        pname = str(pin.name or "").strip()
        if (
            show_pin_names
            and pname
            and pname != orig_des
            and pname != shown_des
            and n_pins <= 12
            and getattr(pin, "show_name", True)
        ):
            # Only draw if pin name is short and informative (e.g. G, D, S, B, C, E, VCC, GND)
            if len(pname) <= 6:
                ix = p_body[0] - dx * (8 * ss)
                iy = p_body[1] + dy * (8 * ss)  # remember screen Y is inverted
                draw.text((ix, iy), pname, fill=PIN_NAME_COLOR, font=name_font, anchor="mm")

    # 11. Subtle source badge in top-left corner ("Celestial" or "EasyEDA")
    if badge_text:
        b_font = _load_font(9 * ss, bold=True)
        bbox = draw.textbbox((0, 0), badge_text, font=b_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        bx0, by0 = 5 * ss, 4 * ss
        bx1, by1 = bx0 + tw + 10 * ss, by0 + th + 6 * ss
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=2 * ss, fill=badge_color)
        draw.text((bx0 + 5 * ss, by0 + 2 * ss), badge_text, fill=(255, 255, 255), font=b_font)

    # Crisp 1px inner border
    draw.rectangle([0, 0, w_px - 1, h_px - 1], outline=(185, 184, 174), width=ss)

    if ss > 1:
        return img.resize((width, height), Image.Resampling.LANCZOS)
    return img

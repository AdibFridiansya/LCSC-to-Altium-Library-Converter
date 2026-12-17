"""Build native Altium .SchLib, .PcbLib (with clean embedded STEP), and compiled .IntLib."""

from __future__ import annotations

import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from altium_monkey import (
    AltiumIntLib,
    AltiumPcbLib,
    AltiumSchLib,
    ColorValue,
    IeeeSymbol,
    LineWidth,
    MechanicalLayerKind,
    PadShape,
    PcbBodyProjection,
    PcbLayer,
    PcbRegionKind,
    PinElectrical,
    Rotation90,
    SchPointMils,
    TextOrientation,
    compute_step_model_bounds_mils,
    make_sch_pin,
)

from celestial_symbols import (
    CelestialTemplate,
    PinMappingResult,
    load_celestial_symbol,
)
from easyeda_parser import (
    ParsedFootprint,
    ParsedSymbol,
    parse_easyeda_footprint,
    parse_easyeda_symbol,
)
from lcsc_api import ComponentBundle, download_datasheet_bytes


@dataclass
class Model3DMetrics:
    width_mm: float
    depth_mm: float
    height_mm: float
    min_z_mm: float
    max_z_mm: float
    file_size_kb: float


@dataclass
class BuildResult:
    intlib_path: Path
    symbol_name: str
    footprint_name: str
    pin_count: int
    pad_count: int
    has_3d_step: bool
    model_3d_metrics: Model3DMetrics | None = None
    extra_files: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    symbol_source: str = "EasyEDA"
    datasheet_path: Path | None = None


_LAYER_MAP: dict[int, PcbLayer] = {
    1: PcbLayer.TOP,
    2: PcbLayer.BOTTOM,
    3: PcbLayer.TOP_OVERLAY,
    4: PcbLayer.BOTTOM_OVERLAY,
    5: PcbLayer.TOP_PASTE,
    6: PcbLayer.BOTTOM_PASTE,
    7: PcbLayer.TOP_SOLDER,
    8: PcbLayer.BOTTOM_SOLDER,
    10: PcbLayer.MECHANICAL_1,
    11: PcbLayer.MULTI_LAYER,
    12: PcbLayer.MECHANICAL_1,
    13: PcbLayer.MECHANICAL_13,
    14: PcbLayer.MECHANICAL_14,
    15: PcbLayer.MECHANICAL_15,
}

_ELECTRICAL_MAP: dict[int, PinElectrical] = {
    0: PinElectrical.PASSIVE,
    1: PinElectrical.INPUT,
    2: PinElectrical.OUTPUT,
    3: PinElectrical.IO,
    4: PinElectrical.POWER,
}

_ROTATION_MAP: dict[int, Rotation90] = {
    0: Rotation90.DEG_0,
    90: Rotation90.DEG_90,
    180: Rotation90.DEG_180,
    270: Rotation90.DEG_270,
}

_TEXT_ROTATION_MAP: dict[int, TextOrientation] = {
    0: TextOrientation.DEGREES_0,
    90: TextOrientation.DEGREES_90,
    180: TextOrientation.DEGREES_180,
    270: TextOrientation.DEGREES_270,
}

_RESERVED_OLE_NAMES = frozenset(
    {"fileheader", "fileversioninfo", "library", "sectionkeys", "libadditional", "storage"}
)


def _sanitize_ascii_name(raw: str, fallback: str, max_len: int = 120) -> str:
    """Sanitize a string into clean printable ASCII suitable for Altium library names."""
    text = (raw or "").strip()
    # Replace non-ASCII or OLE-illegal chars with underscore
    cleaned = []
    for ch in text:
        code = ord(ch)
        if 0x20 <= code <= 0x7E and ch not in '\\/:*?"<>|!':
            cleaned.append(ch)
        else:
            cleaned.append("_")
    s = re.sub(r"_+", "_", "".join(cleaned)).strip(" _.")
    if not s:
        s = fallback
    s = s[:max_len].strip(" _.")
    if not s or s.casefold() in _RESERVED_OLE_NAMES:
        s = f"{fallback}_{s}" if s else fallback
        s = s[:max_len]
    return s


def _sanitize_filename(raw: str, fallback: str) -> str:
    """Create a clean Windows filename preserving spaces (e.g. 'HI-LINK HLK-20M05')."""
    text = _sanitize_cp1252(raw, max_len=100)
    # Remove only Windows-illegal filename characters while keeping clean spaces & hyphens
    text = re.sub(r'[\\/:*?"<>|!]+', " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ._-")
    if not text:
        return fallback
    return text[:90].strip(" .")


def suggested_intlib_filename(title: str, fallback_lcsc: str) -> str:
    return f"{_sanitize_filename(title, fallback_lcsc)}.IntLib"


def safe_install_file(
    staged_src: Path,
    target_dst: Path,
    *,
    warnings_out: list[str] | None = None,
) -> Path:
    """Install a newly built file to ``target_dst`` resiliently even if Altium locks it.

    Tries 4 escalating Windows-safe strategies:
      1. Direct write / atomic replace (when unlocked).
      2. Rename locked target aside to a hidden ``.old_*.old`` file (works with FILE_SHARE_DELETE)
         and write fresh file to the exact original name.
      3. In-place binary overwrite (works with FILE_SHARE_WRITE) keeping the exact original name.
      4. Auto-versioned fallback (``<stem>_v2<ext>``, ``_v3``...) ONLY if Windows holds an
         exclusive kernel lock that forbids both write and rename — so the user never hits
         a crash or loses output.
    Also silently cleans up any stale ``.old_*.old`` or ``.*.tmp`` files left from earlier runs.
    """
    target_dst.parent.mkdir(parents=True, exist_ok=True)
    data = staged_src.read_bytes()

    # Best-effort sweep of stale hidden .old / .tmp artifacts from previous locked runs
    for pattern in (".old_*.old", f".{target_dst.name}.*.tmp"):
        for stale in target_dst.parent.glob(pattern):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass

    # Stage 1: If target does not exist, or can be replaced via same-drive temp file
    if not target_dst.exists():
        target_dst.write_bytes(data)
        return target_dst

    tmp_same_dir = target_dst.parent / f".{target_dst.name}.{os.getpid()}_{int(time.time() * 1000) % 100000}.tmp"
    try:
        tmp_same_dir.write_bytes(data)
        os.replace(tmp_same_dir, target_dst)
        return target_dst
    except OSError:
        try:
            tmp_same_dir.unlink(missing_ok=True)
        except OSError:
            pass

    # Stage 2: In-place binary overwrite (succeeds when Altium opened with FILE_SHARE_WRITE)
    try:
        with open(target_dst, "r+b") as fh:
            fh.seek(0)
            fh.write(data)
            fh.truncate()
        return target_dst
    except OSError:
        pass

    # Stage 3: Rename locked file aside (succeeds when Altium opened with FILE_SHARE_DELETE)
    trash = target_dst.parent / f".old_{target_dst.stem}_{int(time.time())}{target_dst.suffix}.old"
    try:
        target_dst.rename(trash)
        try:
            target_dst.write_bytes(data)
            return target_dst
        except OSError:
            # Roll back rename if writing new file failed
            try:
                trash.rename(target_dst)
            except OSError:
                pass
    except OSError:
        pass

    # Stage 4: Exclusive Windows kernel lock — save cleanly as _v2 / _v3 instead of failing!
    for ver in range(2, 100):
        alt = target_dst.with_name(f"{target_dst.stem}_v{ver}{target_dst.suffix}")
        if not alt.exists():
            alt.write_bytes(data)
            if warnings_out is not None:
                warnings_out.append(
                    f"'{target_dst.name}' is locked by Altium — saved as '{alt.name}'."
                )
            return alt
    raise PermissionError(f"'{target_dst.name}' is exclusively locked by another process (Altium Designer).")


# ---------------------------------------------------------------------------
# Smart Component Value Formatter ("<Number> <Unit>", e.g. "100 Ohms", "12 uH", "100 nF")
# ---------------------------------------------------------------------------
# Word-boundary regex so "led" does NOT match "Leaded" and "switch" does NOT match "Switching"!
_NON_PASSIVE_RE = re.compile(
    r"\b(?:"
    r"mosfet|transistor|bjt|igbt|diode|rectifier|tvs|esd|led|"
    r"regulator|ldo|buck|boost|converter|ac/dc|dc-dc|dc/dc|power\s+module|"
    r"opamp|op-amp|amplifier|comparator|mcu|microcontroller|fpga|ic|"
    r"driver|controller|sensor|isolator|optocoupler|optoisolator|transformer|"
    r"connector|header|socket|jack|usb|terminal|switch|button|relay|holder|bracket|clip"
    r")\b",
    re.IGNORECASE,
)

_CAP_VAL_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)?F\b", re.IGNORECASE)
_IND_VAL_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)?H\b")
_RES_OHM_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(m|k|K|M|G)?\s*(?:Ω|Ω|Ohm(?:s)?)\b",
    re.IGNORECASE,
)
_RES_SHORT_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(k|K|M|R)\b")
# Matches bare resistance numbers left behind when 'Ω' (non-CP1252) was stripped from old IntLibs:
# e.g. "125mW 200 150V Thick Film", "100 125mW 150V Thin Film", "125mW 5.1 150V", "125mW 0 150V"
_RES_BARE_AFTER_PWR_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mW|W)\s+(\d+(?:\.\d+)?)(?=\s+(?:\d+(?:\.\d+)?\s*V\b|±|Thick|Thin|Chip|Metal|Carbon|Film|Resistor))",
    re.IGNORECASE,
)
_RES_BARE_LEAD_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)(?=\s+(?:\d+(?:\.\d+)?\s*(?:mW|W|V)\b|±|Thick|Thin|Chip|Metal|Carbon|Film|Resistor))",
    re.IGNORECASE,
)
_FUSE_CUR_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(m)?A\b")
_XTAL_FREQ_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(k|M|G)?Hz\b", re.IGNORECASE)
_PLACEHOLDER_VALUES = frozenset({"", "*", "?", "-", "--", "n/a", "none", "null"})


def _norm_num(num_str: str) -> str:
    if "." in num_str:
        num_str = num_str.rstrip("0").rstrip(".")
    return num_str or "0"


def _strip_manufacturer_prefix(text: str, manufacturer: str) -> str:
    """Strip leading manufacturer brand from a component title, e.g. 'HI-LINK HLK-20M05' -> 'HLK-20M05'."""
    s = _sanitize_cp1252(text)
    mfr = _sanitize_cp1252(manufacturer)
    if not s or not mfr:
        return s
    # Strip exact manufacturer prefix (case-insensitive) followed by whitespace/separator
    if s.casefold().startswith(mfr.casefold()):
        rest = s[len(mfr):].lstrip(" -_/")
        if rest:
            return rest
    # Also handle short brand token (first word of manufacturer, e.g. 'GOODWORK', 'MICROCHIP')
    first_tok = mfr.split()[0] if mfr.split() else ""
    if len(first_tok) >= 2 and s.casefold().startswith(first_tok.casefold()):
        after = s[len(first_tok):]
        if after and after[0] in (" ", "-", "_"):
            rest = after.lstrip(" -_/")
            if rest:
                return rest
    return s


def extract_component_value(
    *,
    description: str = "",
    category: str = "",
    title: str = "",
    mpn: str = "",
    manufacturer: str = "",
    prefix: str = "",
    fallback: str = "",
) -> str:
    """Extract clean '<Number> <Unit>' Value for passives/fuses/crystals, else clean MPN (no brand).

    Examples:
        '100nF ±10% 310V Safety Capacitor' -> '100 nF'
        '1000uF 25V Aluminum Electrolytic' -> '1000 uF'
        '125mW 200 150V Thick Film Res'    -> '200 Ohms'
        '125mW 5.1 150V Thin Film Res'     -> '5.1 Ohms'
        '12uH 2.5A Power Inductor'         -> '12 uH'
        '2A Ceramic Tube Fuse'             -> '2 A'
        'HI-LINK HLK-20M05'                -> 'HLK-20M05'
        'AOS AO3400A'                      -> 'AO3400A'
    """
    raw_fb = fallback if str(fallback or "").strip().casefold() not in _PLACEHOLDER_VALUES else ""
    clean_mpn = _strip_manufacturer_prefix(mpn, manufacturer) if mpn else ""
    fb = (
        clean_mpn
        or _strip_manufacturer_prefix(raw_fb or title, manufacturer)
        or _sanitize_cp1252(raw_fb or title)
    )
    desc = str(description or "")
    cat = str(category or "")
    pfx = (prefix or "").strip().upper().rstrip("?")
    blob = f"{cat} {desc} {title}".lower()

    # Never overwrite active ICs, MOSFETs, diodes, power modules, or connectors
    is_explicit_passive_pfx = pfx in ("R", "RT", "RV", "RN", "C", "L", "FB", "F", "Y", "X")
    if not is_explicit_passive_pfx and _NON_PASSIVE_RE.search(blob):
        return fb

    # 1. Capacitor (e.g. "100 nF", "1000 uF", "22 pF")
    is_cap = (
        pfx == "C"
        or any(w in blob for w in ("capacitor", "mlcc", "tantalum", "electrolytic", "supercapacitor", "safety cap"))
    )
    if is_cap and not re.search(r"\b(?:mosfet|transistor|diode|tvs|esd|crystal)\b", blob):
        m = _CAP_VAL_RE.search(desc) or _CAP_VAL_RE.search(title)
        if m:
            num = _norm_num(m.group(1))
            unit_pfx = (m.group(2) or "").replace("µ", "u").replace("μ", "u").lower()
            return f"{num} {unit_pfx}F"

    # 2. Ferrite Bead (impedance in Ohms, e.g. "600 Ohms")
    is_ferrite = pfx == "FB" or any(w in blob for w in ("ferrite bead", "ferrite chip", "emi bead"))
    if is_ferrite:
        m = _RES_OHM_RE.search(desc) or _RES_OHM_RE.search(title)
        if m:
            num = _norm_num(m.group(1))
            up = m.group(2) or ""
            up_norm = "k" if up in ("k", "K") else up
            return f"{num} {up_norm}Ohms"

    # 3. Inductor / Choke (e.g. "12 uH", "30 mH", "100 nH")
    is_ind = pfx == "L" or any(w in blob for w in ("inductor", "choke", "cmc "))
    if is_ind and not re.search(r"\b(?:mosfet|driver|regulator|converter|transformer)\b", blob):
        m = _IND_VAL_RE.search(desc) or _IND_VAL_RE.search(title)
        if m:
            num = _norm_num(m.group(1))
            unit_pfx = (m.group(2) or "").replace("µ", "u").replace("μ", "u").lower()
            return f"{num} {unit_pfx}H"

    # 4. Resistor / Thermistor / Potentiometer (e.g. "100 Ohms", "4.7 kOhms", "1 MOhms", "0 Ohms")
    is_res = (
        pfx in ("R", "RT", "RV", "RN")
        or any(w in blob for w in ("resistor", "thermistor", "potentiometer", "thick film", "thin film", "current sense"))
    )
    if is_res and not re.search(r"\b(?:mosfet|transistor|driver|regulator|amplifier)\b", blob):
        m = _RES_OHM_RE.search(desc) or _RES_OHM_RE.search(title)
        if m:
            num = _norm_num(m.group(1))
            up = m.group(2) or ""
            up_norm = "k" if up in ("k", "K") else ("M" if up == "M" else ("G" if up == "G" else ("m" if up == "m" else "")))
            return f"{num} {up_norm}Ohms"
        m2 = _RES_SHORT_RE.search(desc)
        if m2:
            num = _norm_num(m2.group(1))
            up = m2.group(2)
            unit = "Ohms" if up == "R" else ("kOhms" if up in ("k", "K") else f"{up}Ohms")
            return f"{num} {unit}"
        # Fallback for old IntLibs where 'Ω' was stripped (e.g. "125mW 200 150V", "100 125mW 150V")
        m3 = _RES_BARE_AFTER_PWR_RE.search(desc) or _RES_BARE_LEAD_RE.search(desc)
        if m3:
            num = _norm_num(m3.group(1))
            return f"{num} Ohms"

    # 5. Fuse (e.g. "2 A", "500 mA") — exclude fuse holders / brackets / clips!
    is_fuse_holder = bool(re.search(r"\b(?:holder|bracket|clip|block|base)\b", blob))
    is_fuse = (pfx == "F" or "fuse" in blob) and not is_fuse_holder and "mosfet" not in blob
    if is_fuse:
        m = _FUSE_CUR_RE.search(desc) or _FUSE_CUR_RE.search(title)
        if m:
            num = _norm_num(m.group(1))
            up = m.group(2) or ""
            return f"{num} {up}A"

    # 6. Crystal / Resonator (e.g. "8 MHz", "8.192 MHz", "32.768 kHz")
    is_xtal = pfx in ("Y", "X") or any(w in blob for w in ("crystal", "resonator", "oscillator"))
    if is_xtal and not re.search(r"\b(?:mcu|microcontroller|driver|regulator|ic)\b", blob):
        m = _XTAL_FREQ_RE.search(desc) or _XTAL_FREQ_RE.search(title)
        if m:
            num = _norm_num(m.group(1))
            up = m.group(2) or ""
            up_norm = "k" if up in ("k", "K") else ("M" if up in ("m", "M") else ("G" if up in ("g", "G") else ""))
            return f"{num} {up_norm}Hz"

    return fb


def _sanitize_cp1252(raw: str, max_len: int = 240) -> str:
    """Keep only CP1252-encodable printable text without Altium '|' record delimiter."""
    if not raw:
        return ""
    # Replace pipe '|' (Altium field delimiter) and control newlines
    src = str(raw).replace("|", "/").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    kept: list[str] = []
    for ch in src:
        if ord(ch) < 0x20:
            continue
        try:
            ch.encode("cp1252")
            kept.append(ch)
        except UnicodeEncodeError:
            pass
    text = "".join(kept)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\[\s*\]", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,;-")
    return text[:max_len]


def inspect_step_metrics(step_bytes: bytes, filename_hint: str = "model.step") -> Model3DMetrics | None:
    """Compute clean STEP 3D bounding dimensions in mm using wn-geometer."""
    try:
        b = compute_step_model_bounds_mils(step_bytes, filename_hint=filename_hint)
        w_mm = (b.bounds_mils[2] - b.bounds_mils[0]) * 0.0254
        d_mm = (b.bounds_mils[3] - b.bounds_mils[1]) * 0.0254
        min_z_mm = b.min_z_mils * 0.0254
        max_z_mm = b.max_z_mils * 0.0254
        h_mm = max(0.0, max_z_mm - min_z_mm)
        return Model3DMetrics(
            width_mm=w_mm,
            depth_mm=d_mm,
            height_mm=h_mm,
            min_z_mm=min_z_mm,
            max_z_mm=max_z_mm,
            file_size_kb=len(step_bytes) / 1024.0,
        )
    except Exception:
        return None


# Classic Altium Designer Win32 colors (0x00BBGGRR)
ALTIUM_IC_FILL = 0xB0FFFF      # #FFFFB0 iconic Altium cream-yellow IC body
ALTIUM_MAROON = 0x000080       # #800000 iconic Altium dark maroon border
ALTIUM_BLUE = 0xFF0000         # #0000FF classic Altium royal blue (passives/discretes)
ALTIUM_NAVY = 0x800000         # #000080 classic Altium dark navy (Designator/Comment)

_DISCRETE_PREFIXES = frozenset(
    {
        "R", "C", "L", "T", "D", "Q", "LED", "SW", "F", "FB",
        "Y", "X", "Z", "VR", "RV", "TH", "B", "K", "S", "BT",
        "LS", "BZ", "TVS", "ESD", "TR",
    }
)

_POWER_PIN_RE = re.compile(
    r"^(?:GND|AGND|DGND|PGND|SGND|VSS|AVSS|DVSS|VSSA|"
    r"VDD|AVDD|DVDD|IOVDD|VDDIO|VDDA|VDD33|VCC|AVCC|DVCC|"
    r"VBUS|VBAT|VREF|VREG|VIN|VOUT|VEE|VS|VP|VN|"
    r"3V3|5V|12V|24V|1V8|1V2|1V1|PWR|POWER)(?:[0-9_+\-].*)?$",
    re.IGNORECASE,
)


def _compute_grid_snap_shift(parsed: ParsedSymbol) -> tuple[float, float]:
    """Compute smallest (dx, dy) in [-50, +50] mils to snap pins onto Altium's 100-mil grid."""
    if not parsed.pins:
        return (0.0, 0.0)
    rem_x_counts: dict[int, int] = {}
    rem_y_counts: dict[int, int] = {}
    for pin in parsed.pins:
        rx = int(round(pin.body_x_mils)) % 100
        ry = int(round(pin.body_y_mils)) % 100
        rem_x_counts[rx] = rem_x_counts.get(rx, 0) + 1
        rem_y_counts[ry] = rem_y_counts.get(ry, 0) + 1
    best_rx = max(rem_x_counts, key=lambda k: rem_x_counts[k])
    best_ry = max(rem_y_counts, key=lambda k: rem_y_counts[k])
    dx = float(-best_rx if best_rx <= 50 else 100 - best_rx)
    dy = float(-best_ry if best_ry <= 50 else 100 - best_ry)
    return (dx, dy)


def _shift_symbol(parsed: ParsedSymbol, dx: float, dy: float) -> None:
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return
    for r in parsed.rects:
        r.x1_mils += dx
        r.x2_mils += dx
        r.y1_mils += dy
        r.y2_mils += dy
    for p in parsed.polys:
        p.points_mils = [(x + dx, y + dy) for x, y in p.points_mils]
    for e in parsed.ellipses:
        e.cx_mils += dx
        e.cy_mils += dy
    for a in parsed.arcs:
        a.cx_mils += dx
        a.cy_mils += dy
    for t in parsed.texts:
        t.x_mils += dx
        t.y_mils += dy
    for pin in parsed.pins:
        pin.body_x_mils += dx
        pin.body_y_mils += dy


def _all_pins_touch_inner_graphics(parsed: ParsedSymbol) -> bool:
    """Return True if every pin body endpoint touches a polyline/arc/ellipse (not just an outer box)."""
    if len(parsed.pins) < 2 or not (parsed.polys or parsed.arcs or parsed.ellipses):
        return False
    # Collect all non-rectangle graphic anchor points
    gfx_pts: list[tuple[float, float]] = []
    for p in parsed.polys:
        gfx_pts.extend(p.points_mils)
    for e in parsed.ellipses:
        gfx_pts.append((e.cx_mils, e.cy_mils))
    for a in parsed.arcs:
        gfx_pts.append((a.cx_mils, a.cy_mils))
    if not gfx_pts:
        return False
    for pin in parsed.pins:
        px, py = pin.body_x_mils, pin.body_y_mils
        if not any(math.hypot(gx - px, gy - py) <= 15.0 for gx, gy in gfx_pts):
            return False
    return True


def _apply_altium_native_style(parsed: ParsedSymbol, meta) -> None:
    """Restyle EasyEDA symbol primitives to match native Altium Designer aesthetics."""
    # 1. Snap entire symbol cleanly to Altium 100-mil grid
    dx, dy = _compute_grid_snap_shift(parsed)
    _shift_symbol(parsed, dx, dy)

    prefix_root = re.sub(r"[^A-Z]", "", (meta.prefix or "").upper())
    pins_touch_inner = _all_pins_touch_inner_graphics(parsed)
    is_discrete = (prefix_root in _DISCRETE_PREFIXES) and (
        not parsed.rects or pins_touch_inner
    )

    # 2. Apply native Altium color scheme
    if is_discrete:
        # Remove redundant EasyEDA decorative outer rectangle when windings already connect to pins
        if parsed.rects and pins_touch_inner:
            parsed.rects = []
        for p in parsed.polys:
            p.stroke_color = ALTIUM_BLUE
            if p.is_solid:
                p.fill_color = ALTIUM_BLUE
        for e in parsed.ellipses:
            e.stroke_color = ALTIUM_BLUE
            if e.is_solid:
                e.fill_color = ALTIUM_BLUE
        for a in parsed.arcs:
            a.stroke_color = ALTIUM_BLUE
        for t in parsed.texts:
            t.color = ALTIUM_NAVY
    else:
        # Boxed IC / Connector / Module: Iconic Altium Cream-Yellow fill + Maroon border
        for r in parsed.rects:
            r.stroke_color = ALTIUM_MAROON
            r.fill_color = ALTIUM_IC_FILL
            r.is_solid = True

        # If no rectangles exist (e.g. Op-Amp / Logic Gate drawn with a closed polygon), fill that polygon
        has_rects = bool(parsed.rects)
        for p in parsed.polys:
            p.stroke_color = ALTIUM_MAROON
            if p.is_closed and (p.is_solid or not has_rects):
                p.fill_color = ALTIUM_IC_FILL
                p.is_solid = True
        for e in parsed.ellipses:
            e.stroke_color = ALTIUM_MAROON
            if e.is_solid:
                e.fill_color = ALTIUM_MAROON
        for a in parsed.arcs:
            a.stroke_color = ALTIUM_MAROON

        # Filter out redundant decorative title/manufacturer text dumped inside IC boxes
        redundant_tokens = {
            _sanitize_cp1252(v).strip().casefold()
            for v in (meta.title, meta.mpn, meta.manufacturer, meta.lcsc_id)
            if v and _sanitize_cp1252(v).strip()
        }
        cleaned_texts = []
        for t in parsed.texts:
            txt_norm = _sanitize_cp1252(t.text).strip().casefold()
            if txt_norm in redundant_tokens:
                continue
            t.color = ALTIUM_MAROON
            cleaned_texts.append(t)
        parsed.texts = cleaned_texts

    # 3. Extend short pins to Altium standard length (200 mil, or 300 mil for >=8-pin ICs)
    target_pin_len = 300.0 if (not is_discrete and len(parsed.pins) >= 8) else 200.0
    for pin in parsed.pins:
        if pin.length_mils < target_pin_len:
            pin.length_mils = target_pin_len
        else:
            # Snap existing longer pins cleanly to 100-mil multiples
            pin.length_mils = max(target_pin_len, round(pin.length_mils / 100.0) * 100.0)


def _apply_symbol_body_spacing(
    parsed: ParsedSymbol,
    *,
    extra_width_mils: float = 0.0,
    extra_height_mils: float = 0.0,
    auto_widen: bool = True,
) -> None:
    """Adjust boxed schematic symbol width & height cleanly on the 100-mil grid.

    Auto-widens horizontally so left/right pin names never collide, and applies user
    width/height adjustments symmetrically without altering pin numbers, names, or types.
    """
    if not parsed.rects or not parsed.pins:
        return

    # Group rectangles by part_id
    part_ids = sorted({r.part_id for r in parsed.rects})
    for pid in part_ids:
        part_rects = [r for r in parsed.rects if r.part_id == pid]
        if not part_rects:
            continue
        # Primary body rectangle = largest area rect for this part
        main_r = max(
            part_rects,
            key=lambda r: abs(r.x2_mils - r.x1_mils) * abs(r.y2_mils - r.y1_mils),
        )
        rx_min = min(main_r.x1_mils, main_r.x2_mils)
        rx_max = max(main_r.x1_mils, main_r.x2_mils)
        ry_min = min(main_r.y1_mils, main_r.y2_mils)
        ry_max = max(main_r.y1_mils, main_r.y2_mils)
        cur_w = rx_max - rx_min
        cur_h = ry_max - ry_min
        if cur_w < 40.0 or cur_h < 40.0:
            continue
        cx = (rx_min + rx_max) * 0.5
        cy = (ry_min + ry_max) * 0.5

        part_pins = [p for p in parsed.pins if p.part_id == pid]
        left_pins = [
            p for p in part_pins
            if abs(p.body_x_mils - rx_min) <= 35.0 or (p.orientation_deg == 180 and p.body_x_mils < cx)
        ]
        right_pins = [
            p for p in part_pins
            if abs(p.body_x_mils - rx_max) <= 35.0 or (p.orientation_deg == 0 and p.body_x_mils > cx)
        ]
        top_pins = [
            p for p in part_pins
            if abs(p.body_y_mils - ry_max) <= 35.0 or (p.orientation_deg == 90 and p.body_y_mils > cy)
        ]
        bottom_pins = [
            p for p in part_pins
            if abs(p.body_y_mils - ry_min) <= 35.0 or (p.orientation_deg == 270 and p.body_y_mils < cy)
        ]

        # 1. Horizontal shift (auto-widen + manual extra_width_mils)
        auto_delta_x = 0.0
        if auto_widen and left_pins and right_pins:
            max_l_ch = max(
                (len((p.name or "").strip()) for p in left_pins if p.name_visible and (p.name or "").strip()),
                default=0,
            )
            max_r_ch = max(
                (len((p.name or "").strip()) for p in right_pins if p.name_visible and (p.name or "").strip()),
                default=0,
            )
            if max_l_ch > 0 and max_r_ch > 0:
                needed_w = (max_l_ch + max_r_ch) * 65.0 + 300.0
                if needed_w > cur_w:
                    auto_delta_x = needed_w - cur_w

        total_dx = auto_delta_x + float(extra_width_mils)
        x_shift = 0.0
        if abs(total_dx) >= 1.0:
            if total_dx > 0:
                x_shift = math.ceil((total_dx * 0.5) / 100.0) * 100.0
            else:
                max_shrink_x = max(0.0, math.floor(((cur_w - 200.0) * 0.5) / 100.0) * 100.0)
                x_shift = -min(max_shrink_x, math.ceil((abs(total_dx) * 0.5) / 100.0) * 100.0)

        # 2. Vertical shift (manual extra_height_mils)
        total_dy = float(extra_height_mils)
        y_shift = 0.0
        if abs(total_dy) >= 1.0:
            if total_dy > 0:
                y_shift = math.ceil((total_dy * 0.5) / 100.0) * 100.0
            else:
                max_shrink_y = max(0.0, math.floor(((cur_h - 200.0) * 0.5) / 100.0) * 100.0)
                y_shift = -min(max_shrink_y, math.ceil((abs(total_dy) * 0.5) / 100.0) * 100.0)

        if abs(x_shift) >= 1.0:
            for r in part_rects:
                if r.x1_mils <= r.x2_mils:
                    r.x1_mils -= x_shift
                    r.x2_mils += x_shift
                else:
                    r.x2_mils -= x_shift
                    r.x1_mils += x_shift

            left_set = {id(p) for p in left_pins}
            right_set = {id(p) for p in right_pins}
            for p in part_pins:
                if id(p) in left_set:
                    p.body_x_mils -= x_shift
                elif id(p) in right_set:
                    p.body_x_mils += x_shift

            for e in parsed.ellipses:
                if e.part_id != pid:
                    continue
                if e.cx_mils < cx - 5.0:
                    e.cx_mils -= x_shift
                elif e.cx_mils > cx + 5.0:
                    e.cx_mils += x_shift
            for a in parsed.arcs:
                if a.part_id != pid:
                    continue
                if a.cx_mils < cx - 5.0:
                    a.cx_mils -= x_shift
                elif a.cx_mils > cx + 5.0:
                    a.cx_mils += x_shift
            for t in parsed.texts:
                if t.part_id != pid:
                    continue
                if t.x_mils < cx - 5.0:
                    t.x_mils -= x_shift
                elif t.x_mils > cx + 5.0:
                    t.x_mils += x_shift
            for pg in parsed.polys:
                if pg.part_id != pid:
                    continue
                pg.points_mils = [
                    ((px - x_shift) if px < cx - 5.0 else ((px + x_shift) if px > cx + 5.0 else px), py)
                    for px, py in pg.points_mils
                ]

        if abs(y_shift) >= 1.0:
            for r in part_rects:
                if r.y1_mils <= r.y2_mils:
                    r.y1_mils -= y_shift
                    r.y2_mils += y_shift
                else:
                    r.y2_mils -= y_shift
                    r.y1_mils += y_shift

            top_set = {id(p) for p in top_pins}
            bot_set = {id(p) for p in bottom_pins}
            for p in part_pins:
                if id(p) in top_set:
                    p.body_y_mils += y_shift
                elif id(p) in bot_set:
                    p.body_y_mils -= y_shift

            for e in parsed.ellipses:
                if e.part_id != pid:
                    continue
                if e.cy_mils > cy + 5.0:
                    e.cy_mils += y_shift
                elif e.cy_mils < cy - 5.0:
                    e.cy_mils -= y_shift
            for a in parsed.arcs:
                if a.part_id != pid:
                    continue
                if a.cy_mils > cy + 5.0:
                    a.cy_mils += y_shift
                elif a.cy_mils < cy - 5.0:
                    a.cy_mils -= y_shift
            for t in parsed.texts:
                if t.part_id != pid:
                    continue
                if t.y_mils > cy + 5.0:
                    t.y_mils += y_shift
                elif t.y_mils < cy - 5.0:
                    t.y_mils -= y_shift
            for pg in parsed.polys:
                if pg.part_id != pid:
                    continue
                pg.points_mils = [
                    (px, (py + y_shift) if py > cy + 5.0 else ((py - y_shift) if py < cy - 5.0 else py))
                    for px, py in pg.points_mils
                ]


def _compute_symbol_bounds(
    parsed: ParsedSymbol, *, include_pin_tips: bool = False
) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for r in parsed.rects:
        xs.extend([r.x1_mils, r.x2_mils])
        ys.extend([r.y1_mils, r.y2_mils])
    for p in parsed.polys:
        for px, py in p.points_mils:
            xs.append(px)
            ys.append(py)
    for e in parsed.ellipses:
        xs.extend([e.cx_mils - e.rx_mils, e.cx_mils + e.rx_mils])
        ys.extend([e.cy_mils - e.ry_mils, e.cy_mils + e.ry_mils])
    for pin in parsed.pins:
        xs.append(pin.body_x_mils)
        ys.append(pin.body_y_mils)
        if include_pin_tips:
            rad = math.radians(pin.orientation_deg)
            xs.append(pin.body_x_mils + pin.length_mils * math.cos(rad))
            ys.append(pin.body_y_mils + pin.length_mils * math.sin(rad))
    if not xs or not ys:
        return (-200.0, -200.0, 200.0, 200.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _build_schlib(
    bundle: ComponentBundle,
    parsed: ParsedSymbol,
    symbol_storage_name: str,
    symbol_display_name: str,
    footprint_name: str,
    *,
    altium_native_style: bool = True,
    extra_sym_width_mils: float = 0.0,
    extra_sym_height_mils: float = 0.0,
) -> AltiumSchLib:
    meta = bundle.meta
    if altium_native_style:
        _apply_altium_native_style(parsed, meta)
    _apply_symbol_body_spacing(
        parsed,
        extra_width_mils=extra_sym_width_mils,
        extra_height_mils=extra_sym_height_mils,
        auto_widen=altium_native_style,
    )

    schlib = AltiumSchLib(show_comments_designators=True)
    desc = _sanitize_cp1252(meta.description) or _sanitize_cp1252(
        f"{meta.mpn} ({meta.package_name}) - LCSC {meta.lcsc_id}"
    )
    symbol = schlib.add_symbol(
        symbol_storage_name,
        description=desc[:240],
        original_name=symbol_display_name,
    )
    if parsed.part_count > 1:
        symbol.set_part_count(parsed.part_count)

    # 1. Rectangles (drawn first as background)
    # Standard Altium Designer symbols use crisp 90-degree corners (RECORD=14),
    # never rounded corners (RECORD=10), when Altium Native Style is enabled.
    for r in parsed.rects:
        x1, y1 = int(round(r.x1_mils)), int(round(r.y1_mils))
        x2, y2 = int(round(r.x2_mils)), int(round(r.y2_mils))
        if x1 == x2 or y1 == y2:
            continue
        if (not altium_native_style) and (r.rx_mils >= 10.0 or r.ry_mils >= 10.0):
            symbol.add_rounded_rectangle(
                x1,
                y1,
                x2,
                y2,
                corner_x_radius=max(10, int(round(r.rx_mils))),
                corner_y_radius=max(10, int(round(r.ry_mils))),
                color=r.stroke_color,
                area_color=r.fill_color,
                line_width=LineWidth.SMALL,
                is_solid=r.is_solid,
                owner_part_id=r.part_id,
            )
        else:
            symbol.add_rectangle(
                x1,
                y1,
                x2,
                y2,
                color=r.stroke_color,
                area_color=r.fill_color,
                line_width=LineWidth.SMALL,
                is_solid=r.is_solid,
                owner_part_id=r.part_id,
            )

    # 2. Polylines & Polygons
    for p in parsed.polys:
        verts = [(int(round(x)), int(round(y))) for x, y in p.points_mils]
        if len(verts) < 2:
            continue
        if p.is_closed and len(verts) >= 3:
            symbol.add_polygon(
                verts,
                color=p.stroke_color,
                area_color=p.fill_color,
                line_width=LineWidth.SMALL,
                is_solid=p.is_solid,
                owner_part_id=p.part_id,
            )
        else:
            symbol.add_polyline(
                verts,
                color=p.stroke_color,
                line_width=LineWidth.SMALL,
                owner_part_id=p.part_id,
            )

    # 3. Ellipses / Circles
    for e in parsed.ellipses:
        rx = max(10, int(round(e.rx_mils)))
        ry = max(10, int(round(e.ry_mils)))
        symbol.add_ellipse(
            int(round(e.cx_mils)),
            int(round(e.cy_mils)),
            rx,
            ry,
            color=e.stroke_color,
            area_color=e.fill_color,
            line_width=LineWidth.SMALL,
            is_solid=e.is_solid,
            owner_part_id=e.part_id,
        )

    # 4. Arcs
    for a in parsed.arcs:
        r_val = max(10, int(round(a.radius_mils)))
        symbol.add_arc(
            int(round(a.cx_mils)),
            int(round(a.cy_mils)),
            r_val,
            start_angle=a.start_angle_deg,
            end_angle=a.end_angle_deg,
            color=a.stroke_color,
            line_width=LineWidth.SMALL,
            owner_part_id=a.part_id,
        )

    # 5. Text labels
    for t in parsed.texts:
        clean_t = _sanitize_cp1252(t.text, max_len=120)
        if not clean_t:
            continue
        rot_snapped = (round(t.rotation_deg / 90.0) * 90) % 360
        symbol.add_label(
            clean_t,
            int(round(t.x_mils)),
            int(round(t.y_mils)),
            color=t.color,
            orientation=_TEXT_ROTATION_MAP.get(rot_snapped, TextOrientation.DEGREES_0),
            owner_part_id=t.part_id,
        )

    # 6. Pins
    for pin in parsed.pins:
        orient = _ROTATION_MAP.get(pin.orientation_deg, Rotation90.DEG_0)
        p_desig = _sanitize_cp1252(pin.number, max_len=32) or "1"
        p_name = _sanitize_cp1252(pin.name, max_len=64) or p_desig

        if altium_native_style:
            # Clean native Altium pins (POWER for power rails, PASSIVE for signal pins -> no <> clutter)
            if _POWER_PIN_RE.match(p_name.strip()):
                elec = PinElectrical.POWER
            else:
                elec = PinElectrical.PASSIVE
        else:
            elec = _ELECTRICAL_MAP.get(pin.electrical_type, PinElectrical.PASSIVE)

        sch_pin = make_sch_pin(
            designator=p_desig,
            name=p_name,
            location_mils=SchPointMils(
                int(round(pin.body_x_mils)),
                int(round(pin.body_y_mils)),
            ),
            orientation=orient,
            length_mils=max(10.0, float(round(pin.length_mils))),
            electrical_type=elec,
            pin_color=ColorValue.from_hex("#000000"),
            hidden=pin.hidden,
            name_visible=pin.name_visible,
            designator_visible=pin.number_visible,
            owner_part_id=pin.part_id,
            symbol_outer=IeeeSymbol.DOT if pin.has_dot else IeeeSymbol.NONE,
            symbol_inner_edge=IeeeSymbol.CLOCK if pin.has_clock else IeeeSymbol.NONE,
        )
        symbol.add_pin(sch_pin)

    # 7. Designator & Comment + BOM Parameters + Footprint Link
    body_min_x, body_min_y, body_max_x, body_max_y = _compute_symbol_bounds(
        parsed, include_pin_tips=False
    )
    _, full_min_y, _, full_max_y = _compute_symbol_bounds(
        parsed, include_pin_tips=True
    )
    has_top_pins = any(pin.orientation_deg == 90 for pin in parsed.pins)
    has_bottom_pins = any(pin.orientation_deg == 270 for pin in parsed.pins)

    label_x = int(round(body_min_x / 100.0) * 100)
    desig_y = int(round(((full_max_y if has_top_pins else body_max_y) + 80.0) / 100.0) * 100)
    comment_y = int(round(((full_min_y if has_bottom_pins else body_min_y) - 160.0) / 100.0) * 100)

    _attach_symbol_metadata(
        symbol,
        bundle=bundle,
        symbol_display_name=symbol_display_name,
        footprint_name=footprint_name,
        label_x=label_x,
        desig_y=desig_y,
        comment_y=comment_y,
        altium_native_style=altium_native_style,
        prefix_override=None,
        symbol_source_label="EasyEDA",
    )

    return schlib


def _attach_symbol_metadata(
    symbol,
    *,
    bundle: ComponentBundle,
    symbol_display_name: str,
    footprint_name: str,
    label_x: int,
    desig_y: int,
    comment_y: int,
    altium_native_style: bool,
    prefix_override: str | None = None,
    symbol_source_label: str = "EasyEDA",
) -> None:
    """Attach Designator, Comment, ActiveBOM Supplier Links, ComponentLinks, and Footprint."""
    meta = bundle.meta
    prefix_clean = _sanitize_cp1252(prefix_override or meta.prefix, max_len=16) or "U?"
    symbol.add_designator(
        prefix_clean,
        x=label_x,
        y=desig_y,
        color=ALTIUM_NAVY if altium_native_style else 0x000000,
    )
    comment_param = symbol.add_parameter(
        "Comment",
        "=Value",
        x=label_x,
        y=comment_y,
        is_hidden=False,
    )
    if altium_native_style:
        comment_param.color = ALTIUM_NAVY

    clean_mfr = _sanitize_cp1252(meta.manufacturer)
    clean_mpn = _sanitize_cp1252(meta.mpn)
    clean_lcsc_url = _sanitize_cp1252(meta.lcsc_url, max_len=500)
    clean_ds_url = _sanitize_cp1252(meta.datasheet_url, max_len=500)

    smart_value = extract_component_value(
        description=meta.description,
        category=meta.category,
        title=symbol_display_name,
        mpn=clean_mpn,
        manufacturer=clean_mfr,
        prefix=prefix_clean,
        fallback=symbol_display_name,
    )

    is_real_lcsc = bool(re.fullmatch(r"C\d{4,10}", str(meta.lcsc_id or ""), re.IGNORECASE))
    bom_params: list[tuple[str, str]] = [
        ("Value", _sanitize_cp1252(smart_value)),
        ("Manufacturer", clean_mfr),
        ("Manufacturer Part Number", clean_mpn),
    ]
    if is_real_lcsc:
        bom_params.extend(
            [
                # Standard BOM / JLCPCB columns
                ("LCSC Part #", meta.lcsc_id),
                # Altium ActiveBOM & Native Supplier Link parameters
                ("Manufacturer 1", clean_mfr),
                ("Manufacturer Part Number 1", clean_mpn),
                ("Supplier 1", "LCSC"),
                ("Supplier Part Number 1", meta.lcsc_id),
            ]
        )
        if meta.unit_price_usd is not None:
            bom_params.append(("Supplier Currency 1", "USD"))
            bom_params.append(("Supplier Unit Price 1", f"{meta.unit_price_usd:.4f}"))
        if meta.stock_qty is not None:
            bom_params.append(("Supplier Stock 1", str(meta.stock_qty)))
    if getattr(meta, "source", "lcsc") == "user_contributed":
        if getattr(meta, "contributor", ""):
            bom_params.append(("EasyEDA Contributor", _sanitize_cp1252(meta.contributor)))
        if getattr(meta, "easyeda_uuid", ""):
            bom_params.append(("EasyEDA UUID", _sanitize_cp1252(meta.easyeda_uuid)))

    bom_params.extend(
        [
            ("Package", _sanitize_cp1252(meta.packaging or meta.package_name)),
            ("Category", _sanitize_cp1252(meta.category)),
            ("JLCPCB Part Class", _sanitize_cp1252(meta.jlcpcb_class)),
            ("Symbol Source", _sanitize_cp1252(symbol_source_label)),
            ("Datasheet", clean_ds_url),
            ("LCSC URL" if is_real_lcsc else "EasyEDA URL", clean_lcsc_url),
        ]
    )

    # Native Altium ComponentLinks (Right-click -> References & F1 Datasheet shortcut!)
    link_idx = 1
    if clean_ds_url:
        bom_params.append((f"ComponentLink{link_idx}Description", "Datasheet"))
        bom_params.append((f"ComponentLink{link_idx}URL", clean_ds_url))
        link_idx += 1
    if clean_lcsc_url:
        link_desc = (
            f"LCSC Product ({meta.lcsc_id})"
            if is_real_lcsc
            else f"EasyEDA User Contributed ({meta.contributor or 'Community'})"
        )
        bom_params.append((f"ComponentLink{link_idx}Description", _sanitize_cp1252(link_desc)))
        bom_params.append((f"ComponentLink{link_idx}URL", clean_lcsc_url))
        link_idx += 1

    for pname, pval in bom_params:
        if pval:
            symbol.add_parameter(pname, pval, x=label_x, y=comment_y, is_hidden=True)

    # Footprint Implementation Link
    symbol.add_footprint(
        footprint_name,
        description=_sanitize_cp1252(meta.package_name, max_len=200),
        is_current=True,
    )


def _build_celestial_schlib(
    bundle: ComponentBundle,
    template: CelestialTemplate,
    pin_mapping: PinMappingResult,
    symbol_storage_name: str,
    symbol_display_name: str,
    footprint_name: str,
) -> AltiumSchLib:
    """Clone a Celestial Altium Library symbol, remap its pins safely, and attach LCSC metadata."""
    meta = bundle.meta
    src_sym = load_celestial_symbol(template)

    schlib = AltiumSchLib(show_comments_designators=True)
    desc = _sanitize_cp1252(meta.description) or _sanitize_cp1252(
        f"{meta.mpn} ({meta.package_name}) - LCSC {meta.lcsc_id}"
    )
    symbol = schlib.add_symbol(
        symbol_storage_name,
        description=desc[:240],
        original_name=symbol_display_name,
    )

    # Preserve multi-part count if Celestial symbol has multiple parts (e.g. Dual MOSFET / OpAmp)
    src_part_ids = {int(getattr(p, "owner_part_id", 1) or 1) for p in src_sym.pins}
    src_part_count = max([int(getattr(src_sym, "part_count", 1) or 1)] + list(src_part_ids))
    if src_part_count > 1:
        symbol.set_part_count(src_part_count)

    def _keep_obj(obj) -> bool:
        return int(getattr(obj, "owner_part_display_mode", 0) or 0) == 0

    def _part_id(obj) -> int:
        pid = int(getattr(obj, "owner_part_id", 1) or 1)
        return max(1, min(pid, src_part_count))

    # 1. Clone all graphic primitives (1:1 exact mils, colors, fills, line widths, multi-part IDs)
    for r in src_sym.rectangles:
        if not _keep_obj(r):
            continue
        symbol.add_rectangle(
            int(round(r.location_mils.x_mils)),
            int(round(r.location_mils.y_mils)),
            int(round(r.corner_mils.x_mils)),
            int(round(r.corner_mils.y_mils)),
            color=r.color,
            area_color=r.area_color,
            line_width=r.line_width or LineWidth.SMALL,
            is_solid=bool(getattr(r, "is_solid", False)),
            owner_part_id=_part_id(r),
        )

    for pg in src_sym.polygons:
        if not _keep_obj(pg):
            continue
        verts = [(int(round(pt.x_mils)), int(round(pt.y_mils))) for pt in pg.points_mils]
        if len(verts) >= 3:
            symbol.add_polygon(
                verts,
                color=pg.color,
                area_color=pg.area_color,
                line_width=pg.line_width or LineWidth.SMALL,
                is_solid=bool(getattr(pg, "is_solid", True)),
                owner_part_id=_part_id(pg),
            )

    for pl in src_sym.polylines:
        if not _keep_obj(pl):
            continue
        verts = [(int(round(pt.x_mils)), int(round(pt.y_mils))) for pt in pl.points_mils]
        if len(verts) >= 2:
            symbol.add_polyline(
                verts,
                color=pl.color,
                line_width=pl.line_width or LineWidth.SMALL,
                owner_part_id=_part_id(pl),
            )

    for ln in src_sym.lines:
        if not _keep_obj(ln):
            continue
        symbol.add_line(
            int(round(ln.location_mils.x_mils)),
            int(round(ln.location_mils.y_mils)),
            int(round(ln.corner_mils.x_mils)),
            int(round(ln.corner_mils.y_mils)),
            color=ln.color,
            line_width=ln.line_width or LineWidth.SMALL,
            owner_part_id=_part_id(ln),
        )

    for a in src_sym.arcs:
        if not _keep_obj(a):
            continue
        symbol.add_arc(
            int(round(a.location_mils.x_mils)),
            int(round(a.location_mils.y_mils)),
            max(1, int(round(a.radius_mils))),
            start_angle=float(a.start_angle),
            end_angle=float(a.end_angle),
            color=a.color,
            line_width=a.line_width or LineWidth.SMALL,
            owner_part_id=_part_id(a),
        )

    for ea in getattr(src_sym, "elliptical_arcs", []):
        if not _keep_obj(ea):
            continue
        rx = max(1, int(round(ea.radius_mils)))
        ry = max(1, int(round(getattr(ea, "secondary_radius_mils", None) or ea.radius_mils)))
        symbol.add_elliptical_arc(
            int(round(ea.location_mils.x_mils)),
            int(round(ea.location_mils.y_mils)),
            rx,
            ry,
            start_angle=float(ea.start_angle),
            end_angle=float(ea.end_angle),
            color=ea.color,
            line_width=ea.line_width or LineWidth.SMALL,
            owner_part_id=_part_id(ea),
        )

    for e in src_sym.ellipses:
        if not _keep_obj(e):
            continue
        rx = max(1, int(round(e.radius_mils)))
        ry = max(1, int(round(e.secondary_radius_mils or e.radius_mils)))
        symbol.add_ellipse(
            int(round(e.location_mils.x_mils)),
            int(round(e.location_mils.y_mils)),
            rx,
            ry,
            color=e.color,
            area_color=e.area_color,
            line_width=e.line_width or LineWidth.SMALL,
            is_solid=bool(getattr(e, "is_solid", False)),
            owner_part_id=_part_id(e),
        )

    for bz in src_sym.beziers:
        if not _keep_obj(bz):
            continue
        verts = [(int(round(pt.x_mils)), int(round(pt.y_mils))) for pt in bz.points_mils]
        if len(verts) >= 4:
            symbol.add_bezier(
                verts,
                color=bz.color,
                line_width=bz.line_width or LineWidth.SMALL,
                owner_part_id=_part_id(bz),
            )

    for lb in src_sym.labels:
        if not _keep_obj(lb) or getattr(lb, "is_hidden", False):
            continue
        clean_t = _sanitize_cp1252(lb.text, max_len=120)
        if clean_t:
            symbol.add_label(
                clean_t,
                int(round(lb.location_mils.x_mils)),
                int(round(lb.location_mils.y_mils)),
                color=lb.color,
                owner_part_id=_part_id(lb),
            )

    # 2. Clone pins with SAFE REMAPPED designators matching the LCSC footprint pads!
    orient_enum_map = {
        0: Rotation90.DEG_0,
        1: Rotation90.DEG_90,
        2: Rotation90.DEG_180,
        3: Rotation90.DEG_270,
    }
    for src_pin in src_sym.pins:
        if not _keep_obj(src_pin):
            continue
        orig_des = str(src_pin.designator or "").strip()
        mapped_des = _sanitize_cp1252(pin_mapping.pin_map.get(orig_des, orig_des), max_len=32) or "1"

        orig_name = str(src_pin.name or "").strip()
        # Keep semantic names (G, D, S, B, C, E, VIN, GND, etc.); for numeric passive pins, mirror mapped designator
        if orig_name and not orig_name.isdigit() and orig_name != orig_des:
            pin_name = _sanitize_cp1252(orig_name, max_len=64)
        else:
            pin_name = mapped_des

        orient = orient_enum_map.get(int(src_pin.orientation) % 4, Rotation90.DEG_0)
        sch_pin = make_sch_pin(
            designator=mapped_des,
            name=pin_name,
            location_mils=SchPointMils(
                int(round(src_pin.x_mils)),
                int(round(src_pin.y_mils)),
            ),
            orientation=orient,
            length_mils=max(10.0, float(round(src_pin.length_mils))),
            electrical_type=PinElectrical.PASSIVE,
            pin_color=ColorValue.from_hex("#000000"),
            hidden=bool(getattr(src_pin, "is_hidden", False)),
            name_visible=bool(getattr(src_pin, "show_name", False)),
            designator_visible=bool(getattr(src_pin, "show_designator", False)),
            owner_part_id=_part_id(src_pin),
        )
        symbol.add_pin(sch_pin)

    # 3. Position Designator & Comment cleanly around Celestial symbol bounds
    min_x, min_y, max_x, max_y = src_sym.get_bounds()  # DXP units (1 = 10 mil)
    label_x = int(round((min_x * 10.0) / 100.0) * 100)
    desig_y = int(round(((max_y * 10.0) + 100.0) / 100.0) * 100)
    comment_y = int(round(((min_y * 10.0) - 140.0) / 100.0) * 100)

    prefix_to_use = template.default_prefix or meta.prefix
    _attach_symbol_metadata(
        symbol,
        bundle=bundle,
        symbol_display_name=symbol_display_name,
        footprint_name=footprint_name,
        label_x=label_x,
        desig_y=desig_y,
        comment_y=comment_y,
        altium_native_style=True,
        prefix_override=prefix_to_use,
        symbol_source_label=f"Celestial Altium Library ({template.label})",
    )

    return schlib


def build_preview_symbol(
    bundle: ComponentBundle,
    *,
    altium_native_style: bool = True,
    extra_sym_width_mils: float = 0.0,
    extra_sym_height_mils: float = 0.0,
):
    """Build an in-memory EasyEDA AltiumSymbol for live schematic preview in the UI."""
    meta = bundle.meta
    parsed_sym = parse_easyeda_symbol(bundle.raw_result)
    sym_name = _sanitize_ascii_name(meta.title or meta.mpn, meta.lcsc_id, max_len=31)
    schlib = _build_schlib(
        bundle,
        parsed_sym,
        symbol_storage_name=sym_name,
        symbol_display_name=meta.title or meta.mpn or meta.lcsc_id,
        footprint_name="PREVIEW_FP",
        altium_native_style=altium_native_style,
        extra_sym_width_mils=extra_sym_width_mils,
        extra_sym_height_mils=extra_sym_height_mils,
    )
    return schlib.symbols[0], parsed_sym


def _build_pcblib(
    bundle: ComponentBundle,
    parsed: ParsedFootprint,
    footprint_name: str,
    *,
    extra_rot_z_deg: float = 0.0,
    extra_z_offset_mm: float = 0.0,
    warnings_out: list[str],
) -> tuple[AltiumPcbLib, Model3DMetrics | None]:
    meta = bundle.meta
    pcblib = AltiumPcbLib()

    # Standard Altium Designer mechanical layer semantics
    try:
        pcblib.set_mechanical_layer_kind(PcbLayer.MECHANICAL_13, MechanicalLayerKind.BODY_3D_TOP)
        pcblib.set_mechanical_layer_kind(PcbLayer.MECHANICAL_15, MechanicalLayerKind.COURTYARD_TOP)
    except Exception:
        pass

    fp = pcblib.add_footprint(
        footprint_name,
        description=_sanitize_cp1252(meta.description or meta.package_name, max_len=200),
    )

    # 1. Pads (SMT, THT, Slotted, Custom Polygon, NPTH Holes)
    for pad in parsed.pads:
        layer = _LAYER_MAP.get(pad.layer_id, PcbLayer.TOP)
        if pad.hole_diameter_mils > 0.1:
            layer = PcbLayer.MULTI_LAYER

        if pad.shape == "POLYGON" and len(pad.polygon_points_mils) >= 3 and pad.hole_diameter_mils <= 0.1:
            # Clean duplicate vertices
            clean_pts: list[tuple[float, float]] = []
            for pt in pad.polygon_points_mils:
                if not clean_pts or math.hypot(pt[0] - clean_pts[-1][0], pt[1] - clean_pts[-1][1]) > 0.05:
                    clean_pts.append(pt)
            if len(clean_pts) >= 3 and math.hypot(clean_pts[0][0] - clean_pts[-1][0], clean_pts[0][1] - clean_pts[-1][1]) < 0.05:
                clean_pts.pop()
            if len(clean_pts) >= 3:
                try:
                    anchor_d = max(1.0, min(pad.width_mils, pad.height_mils) * 0.4)
                    fp.add_custom_pad(
                        designator=pad.designator,
                        position_mils=(pad.x_mils, pad.y_mils),
                        outline_points_mils=clean_pts,
                        layer=layer,
                        anchor_diameter_mils=anchor_d,
                        outline_points_are_local=True,
                    )
                    continue
                except Exception:
                    pass  # Fall back to standard rectangular pad below

        shape_enum = {
            "RECT": PadShape.RECTANGLE,
            "RECTANGLE": PadShape.RECTANGLE,
            "ELLIPSE": PadShape.CIRCLE,
            "OVAL": PadShape.CIRCLE,
            "POLYGON": PadShape.RECTANGLE,
        }.get(pad.shape, PadShape.RECTANGLE)

        pad_kwargs: dict = dict(
            designator=pad.designator,
            position_mils=(pad.x_mils, pad.y_mils),
            width_mils=pad.width_mils,
            height_mils=pad.height_mils,
            layer=layer,
            shape=shape_enum,
            rotation_degrees=pad.rotation_deg,
            hole_size_mils=pad.hole_diameter_mils,
            plated=pad.plated,
        )
        if pad.hole_diameter_mils > 0.1 and pad.slot_length_mils > pad.hole_diameter_mils + 0.5:
            pad_kwargs["hole_shape"] = "slot"
            pad_kwargs["slot_length_mils"] = pad.slot_length_mils
            pad_kwargs["slot_rotation_degrees"] = pad.rotation_deg

        fp.add_pad(**pad_kwargs)

    # 2. Tracks
    for tr in parsed.tracks:
        layer = _LAYER_MAP.get(tr.layer_id)
        if layer is None:
            continue
        fp.add_track(
            (tr.x1_mils, tr.y1_mils),
            (tr.x2_mils, tr.y2_mils),
            width_mils=tr.width_mils,
            layer=layer,
        )

    # 3. Arcs & Circles
    for arc in parsed.arcs:
        layer = _LAYER_MAP.get(arc.layer_id)
        if layer is None:
            continue
        fp.add_arc(
            center_mils=(arc.cx_mils, arc.cy_mils),
            radius_mils=arc.radius_mils,
            start_angle_degrees=arc.start_angle_deg,
            end_angle_degrees=arc.end_angle_deg,
            width_mils=arc.width_mils,
            layer=layer,
        )

    # 4. Solid Regions (Copper fills, solder/paste mask openings, board cutouts)
    for reg in parsed.regions:
        layer = _LAYER_MAP.get(reg.layer_id)
        if layer is None:
            continue
        try:
            fp.add_region(
                outline_points_mils=reg.points_mils,
                layer=PcbLayer.MULTI_LAYER if reg.is_cutout else layer,
                kind=PcbRegionKind.BOARD_CUTOUT if reg.is_cutout else PcbRegionKind.COPPER,
                is_board_cutout=reg.is_cutout,
            )
        except Exception:
            pass

    # 5. Silkscreen / Assembly Text
    for txt in parsed.texts:
        layer = _LAYER_MAP.get(txt.layer_id)
        if layer is None:
            continue
        try:
            fp.add_text(
                text=txt.text,
                position_mils=(txt.x_mils, txt.y_mils),
                height_mils=txt.height_mils,
                stroke_width_mils=txt.stroke_width_mils,
                rotation_degrees=txt.rotation_deg,
                layer=layer,
            )
        except Exception:
            pass

    # 6. Clean Embedded 3D STEP Model (PURE component geometry, ZERO PCB board slab!)
    metrics: Model3DMetrics | None = None
    if bundle.step_bytes:
        step_name = bundle.step_filename or f"{meta.lcsc_id}.step"
        m3d = parsed.model_3d

        rx = (m3d.rot_x_deg % 360.0) if m3d else 0.0
        ry = (m3d.rot_y_deg % 360.0) if m3d else 0.0
        # EasyEDA c_rotation Z vs Altium CCW Z + optional user override
        rz_base = (m3d.rot_z_deg % 360.0) if m3d else 0.0
        rz = (rz_base + extra_rot_z_deg) % 360.0

        loc_x, loc_y = 0.0, 0.0
        dz_mils = extra_z_offset_mm / 0.0254

        try:
            # Compute rotated STEP bounding box using wn-geometer for pixel-perfect alignment
            step_bounds = compute_step_model_bounds_mils(
                bundle.step_bytes,
                filename_hint=step_name,
                rotation_x_degrees=rx,
                rotation_y_degrees=ry,
                rotation_z_degrees=rz,
            )

            # Auto-check 90/270 Z-sign against EasyEDA 3D outline aspect ratio if no manual override
            if m3d and m3d.outline_bounds_mils and extra_rot_z_deg == 0.0 and rz_base in (90.0, 270.0):
                ol = m3d.outline_bounds_mils
                ol_w = ol[2] - ol[0]
                ol_h = ol[3] - ol[1]
                st_w = step_bounds.bounds_mils[2] - step_bounds.bounds_mils[0]
                st_h = step_bounds.bounds_mils[3] - step_bounds.bounds_mils[1]
                # Compare width/height match; if inverted, try negated Z rotation
                err_pos = abs(st_w - ol_w) + abs(st_h - ol_h)
                rz_alt = (-rz_base) % 360.0
                alt_bounds = compute_step_model_bounds_mils(
                    bundle.step_bytes,
                    filename_hint=step_name,
                    rotation_x_degrees=rx,
                    rotation_y_degrees=ry,
                    rotation_z_degrees=rz_alt,
                )
                err_alt = abs((alt_bounds.bounds_mils[2] - alt_bounds.bounds_mils[0]) - ol_w) + abs(
                    (alt_bounds.bounds_mils[3] - alt_bounds.bounds_mils[1]) - ol_h
                )
                if err_alt + 1.0 < err_pos:
                    rz = rz_alt
                    step_bounds = alt_bounds

            step_cx = (step_bounds.bounds_mils[0] + step_bounds.bounds_mils[2]) / 2.0
            step_cy = (step_bounds.bounds_mils[1] + step_bounds.bounds_mils[3]) / 2.0
            step_zmin = step_bounds.min_z_mils

            target_cx = m3d.origin_x_mils if m3d else 0.0
            target_cy = m3d.origin_y_mils if m3d else 0.0
            target_zmin = m3d.z_bottom_mils if m3d else 0.0

            loc_x = target_cx - step_cx
            loc_y = target_cy - step_cy
            dz_mils = (target_zmin - step_zmin) + (extra_z_offset_mm / 0.0254)

            final_min_z_mm = (step_zmin + dz_mils) * 0.0254
            final_max_z_mm = (step_bounds.max_z_mils + dz_mils) * 0.0254
            metrics = Model3DMetrics(
                width_mm=(step_bounds.bounds_mils[2] - step_bounds.bounds_mils[0]) * 0.0254,
                depth_mm=(step_bounds.bounds_mils[3] - step_bounds.bounds_mils[1]) * 0.0254,
                height_mm=max(0.0, final_max_z_mm - final_min_z_mm),
                min_z_mm=final_min_z_mm,
                max_z_mm=final_max_z_mm,
                file_size_kb=len(bundle.step_bytes) / 1024.0,
            )
            fp.parameters["HEIGHT"] = f"{max(0.0, step_bounds.max_z_mils + dz_mils):.2f}mil"
        except Exception as exc:
            warnings_out.append(f"Auto-align 3D STEP memakai fallback origin (detail: {exc})")

        embedded_model = pcblib.add_embedded_model(
            name=step_name,
            model_data=bundle.step_bytes,
            rotation_x_degrees=rx,
            rotation_y_degrees=ry,
            rotation_z_degrees=rz,
            z_offset_mils=dz_mils,
        )
        fp.add_embedded_3d_model(
            embedded_model,
            layer=PcbLayer.MECHANICAL_13,
            side=PcbBodyProjection.TOP,
            location_mils=(loc_x, loc_y),
            rotation_x_degrees=rx,
            rotation_y_degrees=ry,
            rotation_z_degrees=rz,
            standoff_height_mils=dz_mils,
            name=step_name,
        )

    return pcblib, metrics


def build_intlib(
    bundle: ComponentBundle,
    output_dir: Path | str,
    *,
    save_sources: bool = False,
    altium_native_style: bool = True,
    extra_rot_z_deg: float = 0.0,
    extra_z_offset_mm: float = 0.0,
    extra_sym_width_mils: float = 0.0,
    extra_sym_height_mils: float = 0.0,
    celestial_template: CelestialTemplate | None = None,
    celestial_pin_map: PinMappingResult | None = None,
    datasheet_output_dir: Path | str | None = None,
) -> BuildResult:
    """Convert a fetched ComponentBundle directly into a standalone Altium .IntLib."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    meta = bundle.meta
    warnings_list = list(bundle.warnings)

    parsed_sym = parse_easyeda_symbol(bundle.raw_result)
    parsed_fp = parse_easyeda_footprint(bundle.raw_result, fallback_name=f"{meta.lcsc_id}_FP")

    symbol_display_name = _sanitize_ascii_name(meta.title or meta.mpn, meta.lcsc_id, max_len=80)
    symbol_storage_name = _sanitize_ascii_name(meta.title or meta.mpn, meta.lcsc_id, max_len=31)
    footprint_name = _sanitize_ascii_name(parsed_fp.name or meta.package_name, f"{meta.lcsc_id}_FP", max_len=100)

    file_stem = _sanitize_filename(meta.title or meta.mpn, meta.lcsc_id)
    intlib_path = out_dir / f"{file_stem}.IntLib"

    symbol_source = "EasyEDA"
    if celestial_template is not None and celestial_pin_map is not None and celestial_pin_map.ok:
        schlib = _build_celestial_schlib(
            bundle,
            celestial_template,
            celestial_pin_map,
            symbol_storage_name=symbol_storage_name,
            symbol_display_name=symbol_display_name,
            footprint_name=footprint_name,
        )
        symbol_source = f"Celestial: {celestial_template.label}"
    else:
        schlib = _build_schlib(
            bundle,
            parsed_sym,
            symbol_storage_name=symbol_storage_name,
            symbol_display_name=symbol_display_name,
            footprint_name=footprint_name,
            altium_native_style=altium_native_style,
            extra_sym_width_mils=extra_sym_width_mils,
            extra_sym_height_mils=extra_sym_height_mils,
        )
    pcblib, metrics = _build_pcblib(
        bundle,
        parsed_fp,
        footprint_name=footprint_name,
        extra_rot_z_deg=extra_rot_z_deg,
        extra_z_offset_mm=extra_z_offset_mm,
        warnings_out=warnings_list,
    )

    extra_files: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="lcsc_intlib_") as tmp:
        tmp_dir = Path(tmp)
        staged_sch = tmp_dir / f"{file_stem}.SchLib"
        staged_pcb = tmp_dir / f"{file_stem}.PcbLib"
        staged_intlib = tmp_dir / f"{file_stem}.IntLib"
        schlib.save(staged_sch, sync_pin_text_data=True)
        pcblib.save(staged_pcb)
        AltiumIntLib.create_from_libraries(
            staged_intlib,
            schlib_paths=[staged_sch],
            pcblib_paths=[staged_pcb],
            overwrite=True,
        )
        intlib_path = safe_install_file(staged_intlib, intlib_path, warnings_out=warnings_list)

        if save_sources:
            src_dir = out_dir / f"{file_stem}_sources"
            src_dir.mkdir(parents=True, exist_ok=True)
            schlib_path = safe_install_file(staged_sch, src_dir / f"{file_stem}.SchLib", warnings_out=warnings_list)
            pcblib_path = safe_install_file(staged_pcb, src_dir / f"{file_stem}.PcbLib", warnings_out=warnings_list)
            extra_files.extend([schlib_path, pcblib_path])
            if bundle.step_bytes:
                step_path = src_dir / (bundle.step_filename or f"{file_stem}.step")
                step_path.write_bytes(bundle.step_bytes)
                extra_files.append(step_path)

        datasheet_saved: Path | None = None
        if datasheet_output_dir is not None:
            if meta.datasheet_url:
                try:
                    pdf_bytes = download_datasheet_bytes(meta.datasheet_url)
                    ds_dir = Path(datasheet_output_dir)
                    ds_dir.mkdir(parents=True, exist_ok=True)
                    staged_pdf = tmp_dir / f"{file_stem}.pdf"
                    staged_pdf.write_bytes(pdf_bytes)
                    datasheet_saved = safe_install_file(
                        staged_pdf, ds_dir / f"{file_stem}.pdf", warnings_out=warnings_list
                    )
                    extra_files.append(datasheet_saved)
                except Exception as exc:
                    warnings_list.append(f"Datasheet PDF download failed: {exc}")
            else:
                warnings_list.append("No datasheet URL available for this component.")

    return BuildResult(
        intlib_path=intlib_path,
        symbol_name=symbol_display_name,
        footprint_name=footprint_name,
        pin_count=len(parsed_sym.pins),
        pad_count=len(parsed_fp.pads),
        has_3d_step=bundle.step_bytes is not None,
        model_3d_metrics=metrics,
        extra_files=extra_files,
        warnings=warnings_list,
        symbol_source=symbol_source,
        datasheet_path=datasheet_saved,
    )

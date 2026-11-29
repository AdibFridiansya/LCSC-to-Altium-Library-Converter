"""Celestial Altium Library symbol catalog, on-demand GitHub fetcher/cache, and pin-safe mapper.

Symbols are downloaded on demand from the official public Celestial Altium Library repository
(https://github.com/issus/altium-library) and cached locally under ``assets/celestial_cache/``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from altium_monkey import AltiumSchLib

from easyeda_parser import ParsedFootprint, ParsedSymbol
from lcsc_api import ComponentMetadata

CELESTIAL_RAW_BASE = "https://raw.githubusercontent.com/issus/altium-library/master/symbols/"
CACHE_DIR = Path(__file__).resolve().parent / "assets" / "celestial_cache"

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "LCSC-to-Altium-Library-Converter/1.0"})


@dataclass(frozen=True)
class CelestialTemplate:
    key: str
    label: str
    rel_path: str
    pin_count: int
    kind: str  # "nonpolar2" | "polar2" | "mosfet3" | "bjt3" | "generic3"
    # Maps semantic role -> pin designator inside the source Celestial .SchLib
    # For nonpolar2: {"1": "1", "2": "2"}
    # For polar2:    {"A": "1", "K": "2"} (A = Anode / Positive, K = Cathode / Negative)
    # For mosfet3:   {"G": ..., "D": ..., "S": ...}
    # For bjt3:      {"B": "1", "E": "2", "C": "3"}
    role_to_celestial_pin: dict[str, str]
    default_prefix: str
    auto_safe: bool = True


CELESTIAL_TEMPLATES: tuple[CelestialTemplate, ...] = (
    CelestialTemplate(
        key="resistor",
        label="Resistor",
        rel_path="Passives/SCH - PASSIVES - RESISTOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="R?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="capacitor",
        label="Capacitor",
        rel_path="Passives/SCH - PASSIVES - CAPACITOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="C?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="cap_pol",
        label="Polarised Capacitor",
        rel_path="Passives/SCH - PASSIVES - POLARISED CAPACITOR.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="C?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="inductor",
        label="Inductor",
        rel_path="Passives/SCH - PASSIVES - INDUCTOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="L?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="ferrite",
        label="Ferrite Bead",
        rel_path="Passives/SCH - PASSIVES - FERRITE CHIP.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="FB?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="fuse",
        label="Fuse",
        rel_path="Fuse/SCH - FUSE - MOUNTED FUSE.Schlib",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="F?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="thermistor",
        label="Thermistor",
        rel_path="Passives/SCH - PASSIVES - THERMISTOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="RT?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="photoresistor",
        label="Photoresistor (LDR)",
        rel_path="Passives/SCH - PASSIVES - PHOTORESISTOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="R?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="diode",
        label="Diode",
        rel_path="Diodes/SCH - DIODES - DIODE.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="D?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="zener",
        label="Zener Diode",
        rel_path="Diodes/SCH - DIODES - DIODE ZENER.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="D?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="tvs_uni",
        label="TVS Diode (Uni)",
        rel_path="Diodes/SCH - DIODES - DIODE TVS UNI.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="D?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="tvs_bi",
        label="TVS Diode (Bi)",
        rel_path="Diodes/SCH - DIODES - DIODE TVS.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="D?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="led",
        label="LED",
        rel_path="Diodes/SCH - DIODES - LED.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="LED?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="photodiode",
        label="Photodiode",
        rel_path="Diodes/SCH - DIODES - PHOTODIODE.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="D?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="nmos",
        label="MOSFET N-CH",
        rel_path="FET - N-CH/SCH - FET - N-CH - INFINEON MOSFET N-CH SOT-23-3 GDS.SCHLIB",
        pin_count=3,
        kind="mosfet3",
        role_to_celestial_pin={"G": "1", "D": "2", "S": "3"},
        default_prefix="Q?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="pmos",
        label="MOSFET P-CH",
        rel_path="FET - P-CH/SCH - FET - P-CH - MOSFET P-CH GDS.SCHLIB",
        pin_count=3,
        kind="mosfet3",
        role_to_celestial_pin={"G": "G", "D": "D", "S": "S"},
        default_prefix="Q?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="npn",
        label="BJT NPN",
        rel_path="BJT/SCH - BJT - DIODES NPN SOT23-3 BEC.SchLib",
        pin_count=3,
        kind="bjt3",
        role_to_celestial_pin={"B": "1", "E": "2", "C": "3"},
        default_prefix="Q?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="potentiometer",
        label="Potentiometer",
        rel_path="Passives/SCH - PASSIVES - POTENTIOMETER.SCHLIB",
        pin_count=3,
        kind="generic3",
        role_to_celestial_pin={"1": "1", "2": "2", "3": "3"},
        default_prefix="RV?",
        auto_safe=False,
    ),
    CelestialTemplate(
        key="button_2p",
        label="Button (2-Pin)",
        rel_path="Button/SCH - BUTTON - SPST-NO 2 PIN.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="SW?",
        auto_safe=True,
    ),
    CelestialTemplate(
        key="switch_2p",
        label="Switch (2-Pin)",
        rel_path="Switch/SCH - SWITCH - SPST 2PIN.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="SW?",
        auto_safe=True,
    ),
)

TEMPLATES_BY_KEY: dict[str, CelestialTemplate] = {t.key: t for t in CELESTIAL_TEMPLATES}
TEMPLATES_BY_LABEL: dict[str, CelestialTemplate] = {t.label: t for t in CELESTIAL_TEMPLATES}

# In-memory cache of loaded raw Celestial AltiumSchLib bytes by template key
_MEMORY_SCHLIB_CACHE: dict[str, Path] = {}


@dataclass
class PinMappingResult:
    ok: bool
    safe_for_auto: bool
    # Maps Celestial original pin designator -> EasyEDA footprint pin designator
    pin_map: dict[str, str]
    # Optional semantic role map for display, e.g. {"A": "2", "K": "1"}
    role_map: dict[str, str]
    summary: str
    severity: str  # "ok" | "warn" | "error"


def get_celestial_cache_path(template: CelestialTemplate) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{template.key}.SchLib"


def fetch_celestial_schlib_path(template: CelestialTemplate, timeout: float = 15.0) -> Path:
    """Download Celestial .SchLib from official GitHub (or return cached local file)."""
    cached = _MEMORY_SCHLIB_CACHE.get(template.key)
    if cached and cached.exists() and cached.stat().st_size > 256:
        return cached

    local_path = get_celestial_cache_path(template)
    if local_path.exists() and local_path.stat().st_size > 256:
        _MEMORY_SCHLIB_CACHE[template.key] = local_path
        return local_path

    url = CELESTIAL_RAW_BASE + quote(template.rel_path)
    resp = _SESSION.get(url, timeout=timeout)
    resp.raise_for_status()
    if len(resp.content) < 256:
        raise ValueError(f"Downloaded Celestial symbol '{template.label}' is empty or invalid.")
    local_path.write_bytes(resp.content)
    _MEMORY_SCHLIB_CACHE[template.key] = local_path
    return local_path


def load_celestial_symbol(template: CelestialTemplate) -> Any:
    """Load the source AltiumSymbol from Celestial (cached locally after first download)."""
    path = fetch_celestial_schlib_path(template)
    lib = AltiumSchLib(path)
    if not lib.symbols:
        raise ValueError(f"Celestial library '{template.label}' contains no symbols.")
    return lib.symbols[0]


# ---------------------------------------------------------------------------
# Pin Polarity & Role Detection (Pin Safety Guard)
# ---------------------------------------------------------------------------
_ANODE_RE = re.compile(r"^(A|ANODE|\+|POS|POSITIVE|P|VIN\+|\+V)$", re.IGNORECASE)
_CATHODE_RE = re.compile(r"^(K|C|CAT|CATHODE|\-|NEG|NEGATIVE|N)$", re.IGNORECASE)

_GATE_RE = re.compile(r"^(G|GATE|G1)$", re.IGNORECASE)
_DRAIN_RE = re.compile(r"^(D|DRAIN|D1)$", re.IGNORECASE)
_SOURCE_RE = re.compile(r"^(S|SOURCE|S1)$", re.IGNORECASE)

_BASE_RE = re.compile(r"^(B|BASE|B1)$", re.IGNORECASE)
_COLLECTOR_RE = re.compile(r"^(C|COL|COLLECTOR|C1)$", re.IGNORECASE)
_EMITTER_RE = re.compile(r"^(E|EMIT|EMITTER|E1)$", re.IGNORECASE)


def _detect_easyeda_polarity_2pin(parsed_sym: ParsedSymbol) -> tuple[str | None, str | None, str]:
    """Detect (anode_pin_num, cathode_pin_num, source_note) from an EasyEDA 2-pin symbol.

    Checks pin names first, then falls back to symbol graphics ('+' label or diode triangle).
    Returns (None, None, reason) if polarity cannot be determined reliably.
    """
    if len(parsed_sym.pins) != 2:
        return None, None, "pin count != 2"

    p0, p1 = parsed_sym.pins[0], parsed_sym.pins[1]
    n0 = (p0.name or "").strip()
    n1 = (p1.name or "").strip()
    num0 = (p0.number or "").strip()
    num1 = (p1.number or "").strip()

    # 1. Explicit pin name match (most reliable)
    if _ANODE_RE.match(n0) and _CATHODE_RE.match(n1):
        return num0, num1, "pin names"
    if _CATHODE_RE.match(n0) and _ANODE_RE.match(n1):
        return num1, num0, "pin names"
    if _ANODE_RE.match(n0) and not _ANODE_RE.match(n1):
        return num0, num1, "anode pin name"
    if _ANODE_RE.match(n1) and not _ANODE_RE.match(n0):
        return num1, num0, "anode pin name"
    if _CATHODE_RE.match(n0) and not _CATHODE_RE.match(n1):
        return num1, num0, "cathode pin name"
    if _CATHODE_RE.match(n1) and not _CATHODE_RE.match(n0):
        return num0, num1, "cathode pin name"

    # 2. Check '+' or '-' text markers in EasyEDA schematic symbol
    plus_pts = [(t.x_mils, t.y_mils) for t in parsed_sym.texts if t.text.strip() == "+"]
    minus_pts = [(t.x_mils, t.y_mils) for t in parsed_sym.texts if t.text.strip() == "-"]
    if plus_pts:
        px, py = plus_pts[0]
        d0 = math.hypot(p0.body_x_mils - px, p0.body_y_mils - py)
        d1 = math.hypot(p1.body_x_mils - px, p1.body_y_mils - py)
        if abs(d0 - d1) > 15.0:
            return (num0, num1, "'+' graphic") if d0 < d1 else (num1, num0, "'+' graphic")
    if minus_pts:
        mx, my = minus_pts[0]
        d0 = math.hypot(p0.body_x_mils - mx, p0.body_y_mils - my)
        d1 = math.hypot(p1.body_x_mils - mx, p1.body_y_mils - my)
        if abs(d0 - d1) > 15.0:
            return (num1, num0, "'-' graphic") if d0 < d1 else (num0, num1, "'-' graphic")

    # 3. Check diode triangle polygon orientation (base = Anode, apex pointing toward Cathode)
    triangles: list[list[tuple[float, float]]] = []
    for pl in parsed_sym.polys:
        pts = list(pl.points_mils)
        if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 2.0:
            pts = pts[:-1]
        if len(pts) == 3:
            # Skip tiny LED arrow heads by requiring reasonable triangle area
            area = abs(
                (pts[1][0] - pts[0][0]) * (pts[2][1] - pts[0][1])
                - (pts[2][0] - pts[0][0]) * (pts[1][1] - pts[0][1])
            ) * 0.5
            if area >= 250.0:
                triangles.append(pts)

    if len(triangles) == 1:
        tri = triangles[0]
        # Axis from p0 to p1
        vx = p1.body_x_mils - p0.body_x_mils
        vy = p1.body_y_mils - p0.body_y_mils
        vlen = math.hypot(vx, vy)
        if vlen > 10.0:
            ux, uy = vx / vlen, vy / vlen
            # Project each vertex onto pin0->pin1 axis
            projs = [((pt[0] - p0.body_x_mils) * ux + (pt[1] - p0.body_y_mils) * uy) for pt in tri]
            projs_sorted = sorted(projs)
            # In a diode triangle aligned with pin axis: 2 vertices share base projection, 1 is apex!
            span = projs_sorted[2] - projs_sorted[0]
            if span > 15.0:
                d_low = projs_sorted[1] - projs_sorted[0]
                d_high = projs_sorted[2] - projs_sorted[1]
                if d_low < span * 0.25 and d_high > span * 0.65:
                    # Base near p0 (Anode), apex pointing to p1 (Cathode)
                    return num0, num1, "diode graphic"
                if d_high < span * 0.25 and d_low > span * 0.65:
                    # Base near p1 (Anode), apex pointing to p0 (Cathode)
                    return num1, num0, "diode graphic"

    return None, None, "polarity ambiguous"


def resolve_pin_mapping(
    template: CelestialTemplate,
    parsed_sym: ParsedSymbol,
    parsed_fp: ParsedFootprint | None = None,
) -> PinMappingResult:
    """Validate pin count and compute a pin-safe Celestial -> EasyEDA pin number mapping."""
    sym_pins = parsed_sym.pins
    sym_nums = [(p.number or "").strip() for p in sym_pins]

    if len(sym_pins) != template.pin_count:
        return PinMappingResult(
            ok=False,
            safe_for_auto=False,
            pin_map={},
            role_map={},
            summary=f"Pin mismatch: part has {len(sym_pins)} pins, {template.label} has {template.pin_count}",
            severity="error",
        )

    # Check unique footprint pads if available (allow extra mechanical/NC pads? Warn if fewer)
    if parsed_fp is not None:
        fp_pad_nums = {(pad.designator or "").strip() for pad in parsed_fp.pads if pad.plated}
        missing_in_fp = [n for n in sym_nums if n and fp_pad_nums and n not in fp_pad_nums]
        if missing_in_fp:
            return PinMappingResult(
                ok=False,
                safe_for_auto=False,
                pin_map={},
                role_map={},
                summary=f"Pad mismatch for pin(s): {', '.join(missing_in_fp)}",
                severity="error",
            )

    # Case 1: 2-pin symmetric non-polar passives (100% safe!)
    if template.kind == "nonpolar2":
        pin_map = {
            template.role_to_celestial_pin["1"]: sym_nums[0],
            template.role_to_celestial_pin["2"]: sym_nums[1],
        }
        return PinMappingResult(
            ok=True,
            safe_for_auto=template.auto_safe,
            pin_map=pin_map,
            role_map={"1": sym_nums[0], "2": sym_nums[1]},
            summary=f"Pins {sym_nums[0]}, {sym_nums[1]} OK",
            severity="ok",
        )

    # Case 2: 2-pin polarized components (Elko, Diode, Zener, LED, Uni-TVS)
    if template.kind == "polar2":
        anode_num, cathode_num, note = _detect_easyeda_polarity_2pin(parsed_sym)
        if anode_num and cathode_num and anode_num != cathode_num:
            pin_map = {
                template.role_to_celestial_pin["A"]: anode_num,
                template.role_to_celestial_pin["K"]: cathode_num,
            }
            if template.key == "cap_pol":
                lbl = f"Pin Map: +={anode_num}, -={cathode_num} ✓"
            else:
                lbl = f"Pin Map: A={anode_num}, K={cathode_num} ✓"
            return PinMappingResult(
                ok=True,
                safe_for_auto=template.auto_safe,
                pin_map=pin_map,
                role_map={"A": anode_num, "K": cathode_num},
                summary=lbl,
                severity="ok",
            )
        # Ambiguous polarity: do NOT auto-apply; allow manual override with explicit warning
        fallback_map = {
            template.role_to_celestial_pin["A"]: sym_nums[0],
            template.role_to_celestial_pin["K"]: sym_nums[1],
        }
        return PinMappingResult(
            ok=True,
            safe_for_auto=False,
            pin_map=fallback_map,
            role_map={"A": sym_nums[0], "K": sym_nums[1]},
            summary=f"Polarity unclear (assumed A={sym_nums[0]}, K={sym_nums[1]}) — verify!",
            severity="warn",
        )

    # Case 3: 3-pin MOSFET (G, D, S)
    if template.kind == "mosfet3":
        role_found: dict[str, str] = {}
        for p in sym_pins:
            pname = (p.name or "").strip()
            pnum = (p.number or "").strip()
            if _GATE_RE.match(pname) and "G" not in role_found:
                role_found["G"] = pnum
            elif _DRAIN_RE.match(pname) and "D" not in role_found:
                role_found["D"] = pnum
            elif _SOURCE_RE.match(pname) and "S" not in role_found:
                role_found["S"] = pnum
        if set(role_found.keys()) == {"G", "D", "S"}:
            pin_map = {
                template.role_to_celestial_pin["G"]: role_found["G"],
                template.role_to_celestial_pin["D"]: role_found["D"],
                template.role_to_celestial_pin["S"]: role_found["S"],
            }
            return PinMappingResult(
                ok=True,
                safe_for_auto=template.auto_safe,
                pin_map=pin_map,
                role_map=role_found,
                summary=f"Pin Map: G={role_found['G']}, D={role_found['D']}, S={role_found['S']} ✓",
                severity="ok",
            )
        return PinMappingResult(
            ok=False,
            safe_for_auto=False,
            pin_map={},
            role_map={},
            summary="Cannot verify G/D/S pin names — use EasyEDA symbol",
            severity="error",
        )

    # Case 4: 3-pin BJT (B, C, E)
    if template.kind == "bjt3":
        role_found = {}
        for p in sym_pins:
            pname = (p.name or "").strip()
            pnum = (p.number or "").strip()
            if _BASE_RE.match(pname) and "B" not in role_found:
                role_found["B"] = pnum
            elif _COLLECTOR_RE.match(pname) and "C" not in role_found:
                role_found["C"] = pnum
            elif _EMITTER_RE.match(pname) and "E" not in role_found:
                role_found["E"] = pnum
        if set(role_found.keys()) == {"B", "C", "E"}:
            pin_map = {
                template.role_to_celestial_pin["B"]: role_found["B"],
                template.role_to_celestial_pin["C"]: role_found["C"],
                template.role_to_celestial_pin["E"]: role_found["E"],
            }
            return PinMappingResult(
                ok=True,
                safe_for_auto=template.auto_safe,
                pin_map=pin_map,
                role_map=role_found,
                summary=f"Pin Map: B={role_found['B']}, C={role_found['C']}, E={role_found['E']} ✓",
                severity="ok",
            )
        return PinMappingResult(
            ok=False,
            safe_for_auto=False,
            pin_map={},
            role_map={},
            summary="Cannot verify B/C/E pin names — use EasyEDA symbol",
            severity="error",
        )

    # Case 5: Generic 3-pin (e.g. Potentiometer 1-2-3)
    pin_map = {
        template.role_to_celestial_pin["1"]: sym_nums[0],
        template.role_to_celestial_pin["2"]: sym_nums[1],
        template.role_to_celestial_pin["3"]: sym_nums[2],
    }
    return PinMappingResult(
        ok=True,
        safe_for_auto=False,
        pin_map=pin_map,
        role_map={"1": sym_nums[0], "2": sym_nums[1], "3": sym_nums[2]},
        summary=f"Pins {', '.join(sym_nums)} — verify wiper pin #",
        severity="warn",
    )


# ---------------------------------------------------------------------------
# Smart Auto-Classifier (LCSC Category + Description + Pin Count -> Celestial)
# ---------------------------------------------------------------------------
def suggest_celestial_template(
    meta: ComponentMetadata,
    parsed_sym: ParsedSymbol,
    parsed_fp: ParsedFootprint | None = None,
) -> tuple[CelestialTemplate | None, PinMappingResult | None]:
    """Suggest a matching pin-safe Celestial template for common standard parts.

    Returns (template, pin_mapping) if a safe match exists, else (None, None).
    """
    n_pins = len(parsed_sym.pins)
    if n_pins not in (2, 3):
        return None, None

    blob = " ".join(
        [
            meta.category or "",
            meta.description or "",
            meta.title or "",
            meta.mpn or "",
        ]
    ).lower()
    prefix = (meta.prefix or "").upper().rstrip("?")

    candidate_key: str | None = None

    if n_pins == 2:
        # 1. Resistors / Thermistors / LDRs
        if any(w in blob for w in ("photoresistor", "ldr", "light dependent resistor")):
            candidate_key = "photoresistor"
        elif any(w in blob for w in ("thermistor", "ntc ", "ptc ", "resettable fuse")):
            if "resettable fuse" in blob or "pptc" in blob:
                candidate_key = "fuse"
            else:
                candidate_key = "thermistor"
        elif any(w in blob for w in ("resistor", "chip resistor", "thick film", "thin film", "current sense")):
            if "array" not in blob and "network" not in blob and "potentiometer" not in blob:
                candidate_key = "resistor"
        # 2. Capacitors
        elif any(w in blob for w in ("capacitor", "mlcc", "tantalum", "electrolytic", "supercapacitor")):
            if any(
                w in blob
                for w in (
                    "electrolytic",
                    "tantalum",
                    "polymer",
                    "polarized",
                    "polarised",
                    "niobium",
                    "supercapacitor",
                    "aluminum",
                    "aluminium",
                )
            ):
                candidate_key = "cap_pol"
            else:
                candidate_key = "capacitor"
        # 3. Inductors & Ferrite Beads
        elif any(w in blob for w in ("ferrite bead", "ferrite chip", "emi bead")):
            candidate_key = "ferrite"
        elif any(w in blob for w in ("inductor", "power inductor", "chip inductor", "wirewound inductor")):
            if "common mode" not in blob and "coupled" not in blob and "transformer" not in blob:
                candidate_key = "inductor"
        # 4. Fuses
        elif "fuse" in blob and "holder" not in blob:
            candidate_key = "fuse"
        # 5. Diodes / LEDs / TVS / Zener
        elif any(w in blob for w in ("photodiode", "photo diode")):
            candidate_key = "photodiode"
        elif any(w in blob for w in ("light emitting diode", "led ", " led", "smd led", "chip led", "led-")):
            if "driver" not in blob and "rgb" not in blob and "controller" not in blob:
                candidate_key = "led"
        elif "tvs" in blob or "esd" in blob or "transient voltage" in blob:
            if any(w in blob for w in ("bidirectional", "bi-directional", "bidir", "bi directional")):
                candidate_key = "tvs_bi"
            elif any(w in blob for w in ("unidirectional", "uni-directional", "unidir", "uni directional")):
                candidate_key = "tvs_uni"
        elif "zener" in blob:
            candidate_key = "zener"
        elif any(w in blob for w in ("diode", "schottky", "rectifier", "switching diode", "fast recovery")):
            if "bridge" not in blob and "array" not in blob and "dual" not in blob:
                candidate_key = "diode"
        # 6. Switches / Buttons (2-pin)
        elif any(w in blob for w in ("tactile switch", "push button", "pushbutton", "tact switch")):
            candidate_key = "button_2p"
        elif "slide switch" in blob or "toggle switch" in blob or "spst" in blob:
            candidate_key = "switch_2p"
        # Prefix-only fallback for minimal metadata
        elif prefix == "R":
            candidate_key = "resistor"
        elif prefix == "C":
            candidate_key = "capacitor"
        elif prefix == "L":
            candidate_key = "inductor"
        elif prefix == "FB":
            candidate_key = "ferrite"
        elif prefix == "F":
            candidate_key = "fuse"

    elif n_pins == 3:
        if any(w in blob for w in ("mosfet", "n-channel", "p-channel", "n-ch", "p-ch", "nmos", "pmos")):
            if any(w in blob for w in ("p-channel", "p-ch", "pmos", "p channel")):
                candidate_key = "pmos"
            elif any(w in blob for w in ("n-channel", "n-ch", "nmos", "n channel")):
                candidate_key = "nmos"
        elif any(w in blob for w in ("bipolar", "bjt", "transistor")) and "npn" in blob and "pnp" not in blob:
            candidate_key = "npn"
        elif any(w in blob for w in ("potentiometer", "trimmer resistor", "variable resistor")):
            candidate_key = "potentiometer"

    if not candidate_key:
        return None, None

    tpl = TEMPLATES_BY_KEY[candidate_key]
    mapping = resolve_pin_mapping(tpl, parsed_sym, parsed_fp)
    if mapping.ok and mapping.safe_for_auto:
        return tpl, mapping
    return None, None

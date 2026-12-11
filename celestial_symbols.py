"""Celestial Altium Library full catalog (7,800+ symbols), on-demand fetcher/cache,
OLE compatibility repair, and pin-safe mapper.

Symbols are downloaded on demand from the official public Celestial Altium Library repository
(https://github.com/issus/altium-library) and cached locally under ``assets/celestial_cache/``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from altium_monkey import AltiumSchLib
from altium_monkey.altium_ole import AltiumOleFile, AltiumOleWriter

from easyeda_parser import ParsedFootprint, ParsedSymbol
from lcsc_api import ComponentMetadata

CELESTIAL_RAW_BASE = "https://raw.githubusercontent.com/issus/altium-library/master/symbols/"
CELESTIAL_TREE_API = "https://api.github.com/repos/issus/altium-library/git/trees/master?recursive=1"
CACHE_DIR = Path(__file__).resolve().parent / "assets" / "celestial_cache"
INDEX_CACHE_PATH = CACHE_DIR / "catalog_index.json"
INDEX_TTL_SECONDS = 7 * 24 * 3600  # Refresh full catalog index weekly

_HTTP_HEADERS = {"User-Agent": "LCSC-to-Altium-Library-Converter/1.1"}


def _http_get_with_retry(url: str, *, timeout: tuple[float, float] = (5.0, 12.0), attempts: int = 2) -> requests.Response:
    """Thread-safe HTTP GET using a fresh Session per call (prevents stale keep-alive hangs)."""
    last_exc: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            with requests.Session() as sess:
                sess.headers.update(_HTTP_HEADERS)
                resp = sess.get(url, timeout=timeout)
                if resp.status_code >= 500 and i + 1 < attempts:
                    time.sleep(0.35)
                    continue
                resp.raise_for_status()
                return resp
        except Exception as exc:
            last_exc = exc
            if i + 1 < attempts:
                time.sleep(0.35)
                continue
            raise
    raise last_exc or RuntimeError(f"Failed to GET {url}")


@dataclass(frozen=True)
class CelestialTemplate:
    key: str
    label: str
    rel_path: str          # Path relative to symbols/, e.g. "Passives/SCH - PASSIVES - RESISTOR.SCHLIB"
    pin_count: int         # 0 means dynamic (inspect actual loaded symbol)
    kind: str              # "nonpolar2" | "polar2" | "mosfet3" | "bjt3" | "generic"
    role_to_celestial_pin: dict[str, str]
    default_prefix: str = ""
    auto_safe: bool = True
    category: str = "Passives"
    is_dynamic: bool = False


@dataclass(frozen=True)
class CelestialCatalogEntry:
    category: str
    display_name: str
    rel_path: str  # Relative to symbols/


# Curated quick-access templates (verified against official issus/altium-library)
CELESTIAL_TEMPLATES: tuple[CelestialTemplate, ...] = (
    # --- Passives ---
    CelestialTemplate(
        key="resistor",
        label="Resistor",
        rel_path="Passives/SCH - PASSIVES - RESISTOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="R?",
        auto_safe=True,
        category="Passives",
    ),
    CelestialTemplate(
        key="res_array_2",
        label="Resistor Array (2x)",
        rel_path="Passives/SCH - PASSIVES - RESISTOR ARRAY (2 CIRCUIT).SCHLIB",
        pin_count=4,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="RN?",
        auto_safe=False,
        category="Passives",
    ),
    CelestialTemplate(
        key="res_array_4",
        label="Resistor Array (4x)",
        rel_path="Passives/SCH - PASSIVES - RESISTOR ARRAY (4 CIRCUIT).SCHLIB",
        pin_count=8,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="RN?",
        auto_safe=False,
        category="Passives",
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
        category="Passives",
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
        category="Passives",
    ),
    CelestialTemplate(
        key="cap_trimmer",
        label="Trimmer Capacitor",
        rel_path="Passives/SCH - PASSIVES - TRIMMER CAPACITOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="C?",
        auto_safe=True,
        category="Passives",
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
        category="Passives",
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
        category="Passives",
    ),
    CelestialTemplate(
        key="choke_cm",
        label="Common Mode Choke",
        rel_path="Choke/SCH - CHOKE - WURTH WE-LF.SchLib",
        pin_count=4,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="L?",
        auto_safe=False,
        category="Choke",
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
        category="Fuse",
    ),
    CelestialTemplate(
        key="thermistor",
        label="Thermistor (NTC)",
        rel_path="Passives/SCH - PASSIVES - THERMISTOR.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="RT?",
        auto_safe=True,
        category="Passives",
    ),
    CelestialTemplate(
        key="thermistor_ptc",
        label="Thermistor (PTC)",
        rel_path="Passives/SCH - PASSIVES - THERMISTOR PTC.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="RT?",
        auto_safe=True,
        category="Passives",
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
        category="Passives",
    ),
    CelestialTemplate(
        key="potentiometer",
        label="Potentiometer",
        rel_path="Passives/SCH - PASSIVES - POTENTIOMETER.SCHLIB",
        pin_count=3,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="RV?",
        auto_safe=False,
        category="Passives",
    ),
    # --- Diodes & LEDs ---
    CelestialTemplate(
        key="diode",
        label="Diode",
        rel_path="Diodes/SCH - DIODES - DIODE.SCHLIB",
        pin_count=2,
        kind="polar2",
        role_to_celestial_pin={"A": "1", "K": "2"},
        default_prefix="D?",
        auto_safe=True,
        category="Diodes",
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
        category="Diodes",
    ),
    CelestialTemplate(
        key="zener_bi",
        label="Zener Diode (Bi)",
        rel_path="Diodes/SCH - DIODES - DIODE ZENER BIDIRECTIONAL.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="D?",
        auto_safe=True,
        category="Diodes",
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
        category="Diodes",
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
        category="Diodes",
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
        category="Diodes",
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
        category="Diodes",
    ),
    CelestialTemplate(
        key="bridge_rect",
        label="Bridge Rectifier",
        rel_path="Bridge Rectifier/SCH - BRIDGE RECTIFIER - BOURNS CD-MBL1XXS.SCHLIB",
        pin_count=4,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="BR?",
        auto_safe=False,
        category="Bridge Rectifier",
    ),
    # --- Transistors (MOSFET / BJT) ---
    CelestialTemplate(
        key="nmos",
        label="MOSFET N-CH",
        rel_path="FET - N-CH/SCH - FET - N-CH - INFINEON MOSFET N-CH SOT-23-3 GDS.SCHLIB",
        pin_count=3,
        kind="mosfet3",
        role_to_celestial_pin={"G": "1", "D": "2", "S": "3"},
        default_prefix="Q?",
        auto_safe=True,
        category="FET - N-CH",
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
        category="FET - P-CH",
    ),
    CelestialTemplate(
        key="dual_nmos_6",
        label="Dual MOSFET N-CH (6P)",
        rel_path="FET - N-CH/SCH - FET - N-CH - FAIRCHILD DUAL MOSFET N-CH SOT-23-6.SCHLIB",
        pin_count=6,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="Q?",
        auto_safe=False,
        category="FET - N-CH",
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
        category="BJT",
    ),
    # --- Electromechanical & Common ---
    CelestialTemplate(
        key="crystal_2p",
        label="Crystal (2-Pin)",
        rel_path="Crystals/SCH - CRYSTALS - ABRACON CRYSTAL ABLS.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="Y?",
        auto_safe=True,
        category="Crystals",
    ),
    CelestialTemplate(
        key="crystal_4p",
        label="Crystal (4-Pin)",
        rel_path="Crystals/SCH - CRYSTALS - ABRACON CRYSTAL ABM8G.SCHLIB",
        pin_count=4,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="Y?",
        auto_safe=False,
        category="Crystals",
    ),
    CelestialTemplate(
        key="optoisolator",
        label="Optoisolator (4-Pin)",
        rel_path="Optoisolators/SCH - OPTOISOLATORS - OPTOISOLATOR.SCHLIB",
        pin_count=4,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="U?",
        auto_safe=False,
        category="Optoisolators",
    ),
    CelestialTemplate(
        key="buzzer_2p",
        label="Buzzer (2-Pin)",
        rel_path="Buzzer/SCH - BUZZER - Buzzer 2 pin.SCHLIB",
        pin_count=2,
        kind="nonpolar2",
        role_to_celestial_pin={"1": "1", "2": "2"},
        default_prefix="BZ?",
        auto_safe=False,
        category="Buzzer",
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
        category="Button",
    ),
    CelestialTemplate(
        key="button_4p",
        label="Button (4-Pin)",
        rel_path="Button/SCH - BUTTON - SPST-NO 4 PIN.SCHLIB",
        pin_count=4,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="SW?",
        auto_safe=False,
        category="Button",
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
        category="Switch",
    ),
)

TEMPLATES_BY_KEY: dict[str, CelestialTemplate] = {t.key: t for t in CELESTIAL_TEMPLATES}
TEMPLATES_BY_LABEL: dict[str, CelestialTemplate] = {t.label: t for t in CELESTIAL_TEMPLATES}
TEMPLATES_BY_RELPATH: dict[str, CelestialTemplate] = {t.rel_path.lower(): t for t in CELESTIAL_TEMPLATES}

# In-memory caches
_MEMORY_SCHLIB_CACHE: dict[str, Path] = {}
_CATALOG_INDEX_MEM: list[CelestialCatalogEntry] | None = None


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


def _clean_celestial_filename(rel_path: str) -> str:
    """Turn 'Passives/SCH - PASSIVES - RESISTOR.SCHLIB' -> 'RESISTOR'."""
    fname = rel_path.rsplit("/", 1)[-1]
    stem = re.sub(r"\.schlib$", "", fname, flags=re.IGNORECASE).strip()
    parts = [p.strip() for p in stem.split(" - ") if p.strip()]
    if len(parts) >= 3 and parts[0].upper() == "SCH":
        return " - ".join(parts[2:])
    if len(parts) >= 2 and parts[0].upper() == "SCH":
        return " - ".join(parts[1:])
    return stem


def make_dynamic_template(rel_path: str, *, category: str = "", label: str = "") -> CelestialTemplate:
    """Wrap any Celestial symbol rel_path (from the 7,869-symbol index) as a CelestialTemplate."""
    norm = rel_path.strip().lstrip("/")
    if norm.lower().startswith("symbols/"):
        norm = norm[8:]
    existing = TEMPLATES_BY_RELPATH.get(norm.lower())
    if existing is not None:
        return existing
    cat = category or (norm.split("/", 1)[0] if "/" in norm else "Other")
    disp = label or _clean_celestial_filename(norm)
    key = "dyn_" + hashlib.sha1(norm.lower().encode("utf-8")).hexdigest()[:12]
    return CelestialTemplate(
        key=key,
        label=disp,
        rel_path=norm,
        pin_count=0,
        kind="generic",
        role_to_celestial_pin={},
        default_prefix="",
        auto_safe=False,
        category=cat,
        is_dynamic=True,
    )


def load_celestial_catalog_index(force_refresh: bool = False, timeout: float = 20.0) -> list[CelestialCatalogEntry]:
    """Load the full Celestial Altium Library symbol index (~7,869 symbols) with local disk cache."""
    global _CATALOG_INDEX_MEM
    if not force_refresh and _CATALOG_INDEX_MEM is not None:
        return _CATALOG_INDEX_MEM

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if not force_refresh and INDEX_CACHE_PATH.exists():
        try:
            age = time.time() - INDEX_CACHE_PATH.stat().st_mtime
            raw = json.loads(INDEX_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list) and len(raw) > 50 and age < INDEX_TTL_SECONDS:
                entries = [
                    CelestialCatalogEntry(
                        category=item[0],
                        display_name=item[1],
                        rel_path=item[2],
                    )
                    for item in raw
                    if isinstance(item, list) and len(item) == 3
                ]
                _CATALOG_INDEX_MEM = entries
                return entries
        except Exception:
            pass

    # Fetch full repository tree in 1 GitHub API call
    try:
        resp = _http_get_with_retry(CELESTIAL_TREE_API, timeout=(6.0, timeout), attempts=2)
        tree = resp.json().get("tree", [])
        entries: list[CelestialCatalogEntry] = []
        for node in tree:
            if node.get("type") != "blob":
                continue
            path = str(node.get("path") or "")
            if not path.startswith("symbols/") or not path.lower().endswith(".schlib"):
                continue
            rel = path[8:]  # strip "symbols/"
            if "/" not in rel:
                continue
            cat = rel.split("/", 1)[0]
            disp = _clean_celestial_filename(rel)
            entries.append(CelestialCatalogEntry(category=cat, display_name=disp, rel_path=rel))
        entries.sort(key=lambda e: (e.category.lower(), e.display_name.lower()))
        if entries:
            INDEX_CACHE_PATH.write_text(
                json.dumps([[e.category, e.display_name, e.rel_path] for e in entries]),
                encoding="utf-8",
            )
            _CATALOG_INDEX_MEM = entries
            return entries
    except Exception:
        # Offline fallback: use stale disk cache if available, else curated templates
        if INDEX_CACHE_PATH.exists():
            try:
                raw = json.loads(INDEX_CACHE_PATH.read_text(encoding="utf-8"))
                entries = [
                    CelestialCatalogEntry(category=i[0], display_name=i[1], rel_path=i[2])
                    for i in raw
                    if isinstance(i, list) and len(i) == 3
                ]
                if entries:
                    _CATALOG_INDEX_MEM = entries
                    return entries
            except Exception:
                pass

    fallback = [
        CelestialCatalogEntry(category=t.category, display_name=t.label, rel_path=t.rel_path)
        for t in CELESTIAL_TEMPLATES
    ]
    _CATALOG_INDEX_MEM = fallback
    return fallback


def get_catalog_categories(entries: list[CelestialCatalogEntry]) -> list[tuple[str, int]]:
    """Return sorted [(category_name, count), ...] for UI category filter."""
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.category] = counts.get(e.category, 0) + 1
    return sorted(counts.items(), key=lambda kv: kv[0].lower())


def search_celestial_catalog(
    entries: list[CelestialCatalogEntry],
    query: str = "",
    category: str = "All",
    limit: int = 120,
) -> list[CelestialCatalogEntry]:
    """Filter full Celestial catalog by category and multi-token keyword query."""
    tokens = [tok for tok in query.strip().lower().split() if tok]
    cat_filter = "" if (not category or category.startswith("All")) else category.lower()
    out: list[CelestialCatalogEntry] = []
    for e in entries:
        if cat_filter and e.category.lower() != cat_filter:
            continue
        if tokens:
            hay = f"{e.category} {e.display_name} {e.rel_path}".lower()
            if not all(tok in hay for tok in tokens):
                continue
        out.append(e)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Cache, Fetch & OLE FileHeader Compatibility Repair
# ---------------------------------------------------------------------------
def get_celestial_cache_path(template: CelestialTemplate) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{template.key}.SchLib"


def prune_celestial_cache(*, max_files: int = 80) -> int:
    """Remove leftover .tmp / corrupted files and keep disk cache bounded by mtime."""
    if not CACHE_DIR.exists():
        return 0
    removed = 0
    schlibs: list[Path] = []
    for p in CACHE_DIR.iterdir():
        if not p.is_file():
            continue
        if p.name == INDEX_CACHE_PATH.name:
            continue
        if p.suffix.lower() == ".tmp" or p.stat().st_size < 256:
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        elif p.suffix.lower() == ".schlib":
            schlibs.append(p)
    if len(schlibs) > max_files:
        schlibs.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        for stale in schlibs[max_files:]:
            try:
                stale.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def _repair_schlib_fileheader(path: Path) -> bool:
    """Repair Altium SchLib files whose FileHeader has trailing binary component table bytes.

    Some Celestial symbols (generated by UltraLibrarian / older Altium exporters) include a
    trailing binary component table after the NUL-terminated text header record in ``FileHeader``,
    which triggers ``text record must end with a terminal NUL`` in strict parsers. Truncating
    ``FileHeader`` cleanly to the exact first text record makes 100% of them loadable.
    """
    changed = False
    with AltiumOleFile(path) as ole:
        writer = AltiumOleWriter()
        for entry in ole.listdir():
            key = "/".join(entry)
            raw = ole.openstream(entry)
            if key == "FileHeader" and len(raw) >= 4:
                rlen = struct.unpack_from("<I", raw, 0)[0] & 0x00FFFFFF
                if 4 + rlen < len(raw) and raw[4:5] == b"|":
                    raw = raw[: 4 + rlen]
                    changed = True
            writer.add_stream(key, raw)
    if changed:
        tmp_path = path.with_suffix(".SchLib.tmp")
        writer.write(tmp_path)
        tmp_path.replace(path)
    return changed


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
    resp = _http_get_with_retry(url, timeout=(5.0, timeout), attempts=2)
    if len(resp.content) < 256:
        raise ValueError(f"Downloaded Celestial symbol '{template.label}' is empty or invalid.")
    # Atomic write so concurrent or interrupted downloads never corrupt the cache file
    tmp_path = local_path.with_suffix(f".SchLib.{time.time_ns() % 1000000}.tmp")
    tmp_path.write_bytes(resp.content)
    tmp_path.replace(local_path)
    _MEMORY_SCHLIB_CACHE[template.key] = local_path
    return local_path


def load_celestial_symbol(template: CelestialTemplate) -> Any:
    """Load the source AltiumSymbol from Celestial (cached locally, auto-repaired if needed)."""
    path = fetch_celestial_schlib_path(template)
    try:
        lib = AltiumSchLib(path)
    except Exception as exc:
        if "terminal NUL" in str(exc) or "FileHeader" in str(exc):
            if _repair_schlib_fileheader(path):
                lib = AltiumSchLib(path)
            else:
                raise
        else:
            raise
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


def _norm_pin_token(text: str) -> str:
    return re.sub(r"[^A-Z0-9+-]+", "", (text or "").strip().upper())


def _detect_easyeda_polarity_2pin(parsed_sym: ParsedSymbol) -> tuple[str | None, str | None, str]:
    """Detect (anode_pin_num, cathode_pin_num, source_note) from an EasyEDA 2-pin symbol."""
    if len(parsed_sym.pins) != 2:
        return None, None, "pin count != 2"

    p0, p1 = parsed_sym.pins[0], parsed_sym.pins[1]
    n0 = (p0.name or "").strip()
    n1 = (p1.name or "").strip()
    num0 = (p0.number or "").strip()
    num1 = (p1.number or "").strip()

    # 1. Explicit pin name match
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
            area = abs(
                (pts[1][0] - pts[0][0]) * (pts[2][1] - pts[0][1])
                - (pts[2][0] - pts[0][0]) * (pts[1][1] - pts[0][1])
            ) * 0.5
            if area >= 250.0:
                triangles.append(pts)

    if len(triangles) == 1:
        tri = triangles[0]
        vx = p1.body_x_mils - p0.body_x_mils
        vy = p1.body_y_mils - p0.body_y_mils
        vlen = math.hypot(vx, vy)
        if vlen > 10.0:
            ux, uy = vx / vlen, vy / vlen
            projs = [((pt[0] - p0.body_x_mils) * ux + (pt[1] - p0.body_y_mils) * uy) for pt in tri]
            projs_sorted = sorted(projs)
            span = projs_sorted[2] - projs_sorted[0]
            if span > 15.0:
                d_low = projs_sorted[1] - projs_sorted[0]
                d_high = projs_sorted[2] - projs_sorted[1]
                if d_low < span * 0.25 and d_high > span * 0.65:
                    return num0, num1, "diode graphic"
                if d_high < span * 0.25 and d_low > span * 0.65:
                    return num1, num0, "diode graphic"

    return None, None, "polarity ambiguous"


def resolve_pin_mapping(
    template: CelestialTemplate,
    parsed_sym: ParsedSymbol,
    parsed_fp: ParsedFootprint | None = None,
    *,
    cel_sym: Any | None = None,
) -> PinMappingResult:
    """Validate pin count and compute a pin-safe Celestial -> EasyEDA pin number mapping.

    Supports both curated templates AND any arbitrary dynamic Celestial symbol (when ``cel_sym``
    is provided or loaded).
    """
    sym_pins = parsed_sym.pins
    sym_nums = [(p.number or "").strip() for p in sym_pins]

    # Determine expected pin count from template or actual loaded Celestial symbol
    cel_pins = list(cel_sym.pins) if cel_sym is not None else []
    expected_pins = len(cel_pins) if cel_pins else template.pin_count

    if expected_pins > 0 and len(sym_pins) != expected_pins:
        return PinMappingResult(
            ok=False,
            safe_for_auto=False,
            pin_map={},
            role_map={},
            summary=f"Pin mismatch: part has {len(sym_pins)} pins, {template.label} has {expected_pins}",
            severity="error",
        )

    # Check unique footprint pads if available
    if parsed_fp is not None:
        fp_pad_nums = {(pad.designator or "").strip() for pad in parsed_fp.pads if pad.plated}
        missing_in_fp = [n for n in sym_nums if n and fp_pad_nums and n not in fp_pad_nums]
        if missing_in_fp:
            return PinMappingResult(
                ok=False,
                safe_for_auto=False,
                pin_map={},
                role_map={},
                summary=f"Pad mismatch for pin(s): {', '.join(missing_in_fp[:4])}",
                severity="error",
            )

    # Case 1: 2-pin symmetric non-polar passives (100% safe!)
    if template.kind == "nonpolar2" and len(sym_nums) == 2:
        p1_key = template.role_to_celestial_pin.get("1", "1")
        p2_key = template.role_to_celestial_pin.get("2", "2")
        pin_map = {p1_key: sym_nums[0], p2_key: sym_nums[1]}
        return PinMappingResult(
            ok=True,
            safe_for_auto=template.auto_safe,
            pin_map=pin_map,
            role_map={"1": sym_nums[0], "2": sym_nums[1]},
            summary=f"Pins {sym_nums[0]}, {sym_nums[1]} OK",
            severity="ok",
        )

    # Case 2: 2-pin polarized components (Elko, Diode, Zener, LED, Uni-TVS)
    if template.kind == "polar2" and len(sym_nums) == 2:
        anode_num, cathode_num, _note = _detect_easyeda_polarity_2pin(parsed_sym)
        a_key = template.role_to_celestial_pin.get("A", "1")
        k_key = template.role_to_celestial_pin.get("K", "2")
        if anode_num and cathode_num and anode_num != cathode_num:
            pin_map = {a_key: anode_num, k_key: cathode_num}
            lbl = (
                f"Pin Map: +={anode_num}, -={cathode_num} ✓"
                if template.key == "cap_pol"
                else f"Pin Map: A={anode_num}, K={cathode_num} ✓"
            )
            return PinMappingResult(
                ok=True,
                safe_for_auto=template.auto_safe,
                pin_map=pin_map,
                role_map={"A": anode_num, "K": cathode_num},
                summary=lbl,
                severity="ok",
            )
        fallback_map = {a_key: sym_nums[0], k_key: sym_nums[1]}
        return PinMappingResult(
            ok=True,
            safe_for_auto=False,
            pin_map=fallback_map,
            role_map={"A": sym_nums[0], "K": sym_nums[1]},
            summary=f"Polarity unclear (assumed A={sym_nums[0]}, K={sym_nums[1]}) — verify!",
            severity="warn",
        )

    # Case 3: 3-pin MOSFET (G, D, S)
    if template.kind == "mosfet3" and len(sym_pins) == 3:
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
    if template.kind == "bjt3" and len(sym_pins) == 3:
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

    # Case 5: Generic / Dynamic Celestial symbol (4-pin arrays, chokes, opamps, MCUs, etc.)
    if not cel_pins:
        # Caller hasn't loaded cel_sym yet; allow provisional check if pin_count matches
        return PinMappingResult(
            ok=True,
            safe_for_auto=False,
            pin_map={n: n for n in sym_nums},
            role_map={},
            summary=f"{len(sym_nums)} pins — loading Celestial pinout...",
            severity="warn",
        )

    cel_des_list = [str(p.designator or "").strip() for p in cel_pins]
    cel_name_list = [_norm_pin_token(str(p.name or "")) for p in cel_pins]
    easy_name_to_nums: dict[str, list[str]] = {}
    for p in sym_pins:
        tok = _norm_pin_token(p.name or "")
        if tok:
            easy_name_to_nums.setdefault(tok, []).append((p.number or "").strip())

    # 5a. Try exact 1-to-1 semantic pin-name matching (e.g. G/D/S, B/C/E, VIN/VOUT/GND/EN)
    non_numeric_names = [n for n in cel_name_list if n and not n.isdigit()]
    if len(non_numeric_names) == len(cel_pins) and len(set(cel_name_list)) == len(cel_pins):
        if all(len(easy_name_to_nums.get(nm, [])) == 1 for nm in cel_name_list):
            pin_map = {
                cel_des_list[i]: easy_name_to_nums[cel_name_list[i]][0]
                for i in range(len(cel_pins))
            }
            preview_pairs = ", ".join(f"{cel_name_list[i]}={pin_map[cel_des_list[i]]}" for i in range(min(4, len(cel_pins))))
            if len(cel_pins) > 4:
                preview_pairs += ", ..."
            return PinMappingResult(
                ok=True,
                safe_for_auto=False,
                pin_map=pin_map,
                role_map={},
                summary=f"Pin Names Matched ({preview_pairs}) ✓",
                severity="ok",
            )

    # 5b. Try exact pin-designator set match (e.g. {1,2,3,4} == {1,2,3,4})
    if set(cel_des_list) == set(sym_nums) and len(set(cel_des_list)) == len(sym_nums):
        pin_map = {d: d for d in cel_des_list}
        return PinMappingResult(
            ok=True,
            safe_for_auto=False,
            pin_map=pin_map,
            role_map={},
            summary=f"{len(cel_pins)} pins match by # — verify pinout!",
            severity="warn",
        )

    # 5c. Same pin count, positional fallback with strong warning
    pin_map = {cel_des_list[i]: sym_nums[i] for i in range(len(cel_pins))}
    return PinMappingResult(
        ok=True,
        safe_for_auto=False,
        pin_map=pin_map,
        role_map={},
        summary=f"{len(cel_pins)} pins (different labels) — verify carefully!",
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
    """Suggest a matching pin-safe Celestial template for common standard parts."""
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
        if any(w in blob for w in ("photoresistor", "ldr", "light dependent resistor")):
            candidate_key = "photoresistor"
        elif any(w in blob for w in ("resettable fuse", "pptc", "ptc resettable")):
            candidate_key = "fuse"
        elif "ptc" in blob and "thermistor" in blob:
            candidate_key = "thermistor_ptc"
        elif any(w in blob for w in ("thermistor", "ntc ")):
            candidate_key = "thermistor"
        elif any(w in blob for w in ("resistor", "chip resistor", "thick film", "thin film", "current sense")):
            if "array" not in blob and "network" not in blob and "potentiometer" not in blob:
                candidate_key = "resistor"
        elif any(w in blob for w in ("trimmer capacitor", "variable capacitor")):
            candidate_key = "cap_trimmer"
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
        elif any(w in blob for w in ("ferrite bead", "ferrite chip", "emi bead")):
            candidate_key = "ferrite"
        elif any(w in blob for w in ("inductor", "power inductor", "chip inductor", "wirewound inductor")):
            if "common mode" not in blob and "coupled" not in blob and "transformer" not in blob:
                candidate_key = "inductor"
        elif "fuse" in blob and "holder" not in blob:
            candidate_key = "fuse"
        elif any(w in blob for w in ("crystal", "mhz", "khz", "resonator")) and "oscillator" not in blob:
            candidate_key = "crystal_2p"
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
            if any(w in blob for w in ("bidirectional", "bi-directional", "bidir")):
                candidate_key = "zener_bi"
            else:
                candidate_key = "zener"
        elif any(w in blob for w in ("diode", "schottky", "rectifier", "switching diode", "fast recovery")):
            if "bridge" not in blob and "array" not in blob and "dual" not in blob:
                candidate_key = "diode"
        elif any(w in blob for w in ("tactile switch", "push button", "pushbutton", "tact switch")):
            candidate_key = "button_2p"
        elif "slide switch" in blob or "toggle switch" in blob or "spst" in blob:
            candidate_key = "switch_2p"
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

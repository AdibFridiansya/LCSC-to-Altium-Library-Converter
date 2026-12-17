"""Attach or replace a 3D STEP model inside an existing Altium .IntLib library."""

from __future__ import annotations

import math
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from altium_monkey import (
    AltiumIntLib,
    AltiumPcbLib,
    PcbBodyProjection,
    PcbLayer,
)

from altium_builder import safe_install_file

MM_TO_MILS = 1000.0 / 25.4
MILS_TO_MM = 25.4 / 1000.0


@dataclass
class IntLibFootprintSummary:
    footprint_name: str
    pad_count: int
    existing_3d_count: int
    pads_2d: list[dict[str, Any]] = field(default_factory=list)
    tracks_2d: list[dict[str, Any]] = field(default_factory=list)
    arcs_2d: list[dict[str, Any]] = field(default_factory=list)
    pad_center_mm: tuple[float, float] = (0.0, 0.0)


@dataclass
class AttachStepResult:
    output_path: Path
    footprint_name: str
    step_name: str
    file_size_kb: float
    warnings: list[str] = field(default_factory=list)


def _extract_fp_2d(fp) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], tuple[float, float]]:
    pads_2d: list[dict[str, Any]] = []
    tracks_2d: list[dict[str, Any]] = []
    arcs_2d: list[dict[str, Any]] = []

    for pad in getattr(fp, "pads", ()) or ():
        x = float(getattr(pad, "x_mils", 0.0) or 0.0)
        y = float(getattr(pad, "y_mils", 0.0) or 0.0)
        raw_w = getattr(pad, "top_width", None)
        raw_h = getattr(pad, "top_height", None)
        if raw_w is not None:
            w = float(raw_w) / 10000.0
        else:
            w = float(getattr(pad, "size_x", 400000)) / 10000.0
        if raw_h is not None:
            h = float(raw_h) / 10000.0
        else:
            h = float(getattr(pad, "size_y", 400000)) / 10000.0
        hole = float(getattr(pad, "hole_size_mils", 0.0) or 0.0)
        rot = float(getattr(pad, "rotation", 0.0) or 0.0)
        shape_raw = getattr(pad, "top_shape", getattr(pad, "shape", 1))
        shape_val = int(shape_raw.value) if hasattr(shape_raw, "value") else int(shape_raw or 1)
        layer_raw = getattr(pad, "layer", PcbLayer.TOP)
        layer_val = int(layer_raw.value) if hasattr(layer_raw, "value") else int(layer_raw or 1)
        pads_2d.append(
            {
                "name": str(getattr(pad, "designator", "") or ""),
                "x": x,
                "y": y,
                "w": max(4.0, w),
                "h": max(4.0, h),
                "hole": max(0.0, hole),
                "rot": rot,
                "shape": shape_val,
                "layer": layer_val,
            }
        )

    for tr in getattr(fp, "tracks", ()) or ():
        layer_raw = getattr(tr, "layer", PcbLayer.TOP_OVERLAY)
        layer_val = int(layer_raw.value) if hasattr(layer_raw, "value") else int(layer_raw or 33)
        tracks_2d.append(
            {
                "x1": float(getattr(tr, "start_x_mils", getattr(tr, "x1_mils", 0.0)) or 0.0),
                "y1": float(getattr(tr, "start_y_mils", getattr(tr, "y1_mils", 0.0)) or 0.0),
                "x2": float(getattr(tr, "end_x_mils", getattr(tr, "x2_mils", 0.0)) or 0.0),
                "y2": float(getattr(tr, "end_y_mils", getattr(tr, "y2_mils", 0.0)) or 0.0),
                "w": max(2.0, float(getattr(tr, "width_mils", 5.0) or 5.0)),
                "layer": layer_val,
            }
        )

    for arc in getattr(fp, "arcs", ()) or ():
        layer_raw = getattr(arc, "layer", PcbLayer.TOP_OVERLAY)
        layer_val = int(layer_raw.value) if hasattr(layer_raw, "value") else int(layer_raw or 33)
        arcs_2d.append(
            {
                "cx": float(getattr(arc, "center_x_mils", getattr(arc, "x_mils", 0.0)) or 0.0),
                "cy": float(getattr(arc, "center_y_mils", getattr(arc, "y_mils", 0.0)) or 0.0),
                "r": max(1.0, float(getattr(arc, "radius_mils", 10.0) or 10.0)),
                "sa": float(getattr(arc, "start_angle", 0.0) or 0.0),
                "ea": float(getattr(arc, "end_angle", 360.0) or 360.0),
                "layer": layer_val,
            }
        )

    if pads_2d:
        cx_mil = sum(p["x"] for p in pads_2d) / len(pads_2d)
        cy_mil = sum(p["y"] for p in pads_2d) / len(pads_2d)
        pad_center_mm = (cx_mil * MILS_TO_MM, cy_mil * MILS_TO_MM)
    else:
        pad_center_mm = (0.0, 0.0)

    return pads_2d, tracks_2d, arcs_2d, pad_center_mm


def inspect_intlib_for_3d(intlib_path: Path | str) -> list[IntLibFootprintSummary]:
    """Extract and summarize all PCB footprints inside an .IntLib for 3D STEP attachment."""
    src = Path(intlib_path)
    if not src.is_file():
        raise FileNotFoundError(f".IntLib file not found: {src}")

    summaries: list[IntLibFootprintSummary] = []
    with tempfile.TemporaryDirectory(prefix="intlib_3d_inspect_") as td:
        il = AltiumIntLib.from_file(src)
        try:
            ext = il.extract_sources(
                Path(td),
                overwrite=True,
                use_original_filenames=False,
                write_libpkg=False,
            )
        finally:
            il.close()

        pcb_paths = [s.output_path for s in ext.sources if s.kind == "PCBLib" and s.output_path]
        for pcb_p in pcb_paths:
            plib = AltiumPcbLib(pcb_p)
            for fp in plib.footprints:
                pads_2d, tracks_2d, arcs_2d, pad_center_mm = _extract_fp_2d(fp)
                bodies = list(getattr(fp, "component_bodies", ()) or ())
                summaries.append(
                    IntLibFootprintSummary(
                        footprint_name=fp.name,
                        pad_count=len(pads_2d),
                        existing_3d_count=len(bodies),
                        pads_2d=pads_2d,
                        tracks_2d=tracks_2d,
                        arcs_2d=arcs_2d,
                        pad_center_mm=pad_center_mm,
                    )
                )
    if not summaries:
        raise ValueError(f"No PCB footprints found inside {src.name}")
    return summaries


def attach_step_to_intlib(
    intlib_path: Path | str,
    step_path: Path | str,
    output_path: Path | str,
    *,
    footprint_name: str | None = None,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    rot_z_deg: float = 0.0,
    offset_x_mm: float = 0.0,
    offset_y_mm: float = 0.0,
    standoff_z_mm: float = 0.0,
    replace_existing: bool = True,
) -> AttachStepResult:
    """Embed a 3D STEP model into an existing .IntLib with exact transform and recompile."""
    src_il = Path(intlib_path)
    src_step = Path(step_path)
    out_il = Path(output_path)

    if not src_il.is_file():
        raise FileNotFoundError(f".IntLib file not found: {src_il}")
    if not src_step.is_file():
        raise FileNotFoundError(f".STEP file not found: {src_step}")

    step_bytes = src_step.read_bytes()
    if len(step_bytes) < 64 or b"ISO-10303-21" not in step_bytes[:1024]:
        raise ValueError(f"'{src_step.name}' is not a valid STEP (ISO-10303-21) file.")

    warnings: list[str] = []
    step_name = src_step.name

    with tempfile.TemporaryDirectory(prefix="intlib_attach3d_") as td:
        tmp_dir = Path(td)
        il = AltiumIntLib.from_file(src_il)
        try:
            ext = il.extract_sources(
                tmp_dir / "extracted",
                overwrite=True,
                use_original_filenames=False,
                write_libpkg=False,
            )
        finally:
            il.close()

        sch_paths = [s.output_path for s in ext.sources if s.kind == "SchLib" and s.output_path]
        pcb_paths = [s.output_path for s in ext.sources if s.kind == "PCBLib" and s.output_path]
        if not sch_paths or not pcb_paths:
            raise RuntimeError("Source .IntLib is missing SchLib or PcbLib stream.")

        target_fp_name: str | None = None
        modified = False
        for pcb_p in pcb_paths:
            plib = AltiumPcbLib(pcb_p)
            builder = plib._ensure_authoring_builder()
            fp = None
            if footprint_name:
                for cand in plib.footprints:
                    if cand.name == footprint_name:
                        fp = cand
                        break
            elif plib.footprints:
                fp = plib.footprints[0]
            if fp is None:
                continue

            target_fp_name = fp.name
            if replace_existing:
                old_bodies = list(getattr(fp, "component_bodies", ()) or ())
                old_body_ptrs = {id(b) for b in old_bodies}
                old_model_ids = {
                    str(getattr(b, "model_id", "") or "").strip().upper()
                    for b in old_bodies
                    if getattr(b, "model_id", None)
                }
                if old_body_ptrs:
                    if hasattr(fp, "component_bodies") and isinstance(fp.component_bodies, list):
                        fp.component_bodies[:] = [
                            b for b in fp.component_bodies if id(b) not in old_body_ptrs
                        ]
                    if hasattr(fp, "_record_order") and isinstance(fp._record_order, list):
                        fp._record_order[:] = [
                            rec for rec in fp._record_order if id(rec) not in old_body_ptrs
                        ]
                if old_model_ids and hasattr(builder, "_embedded_models"):
                    still_used = {
                        str(getattr(b, "model_id", "") or "").strip().upper()
                        for other_fp in plib.footprints
                        for b in getattr(other_fp, "component_bodies", ()) or ()
                        if getattr(b, "model_id", None)
                    }
                    unused_ids = old_model_ids - still_used
                    builder._embedded_models[:] = [
                        spec
                        for spec in builder._embedded_models
                        if str(getattr(spec.model, "id", "") or "").strip().upper() not in unused_ids
                    ]

            loc_x_mils = float(offset_x_mm) * MM_TO_MILS
            loc_y_mils = float(offset_y_mm) * MM_TO_MILS
            dz_mils = float(standoff_z_mm) * MM_TO_MILS
            rx = float(rot_x_deg) % 360.0
            ry = float(rot_y_deg) % 360.0
            rz = float(rot_z_deg) % 360.0

            embedded_model = plib.add_embedded_model(
                name=step_name,
                model_data=step_bytes,
                rotation_x_degrees=rx,
                rotation_y_degrees=ry,
                rotation_z_degrees=rz,
                z_offset_mils=dz_mils,
            )
            fp.add_embedded_3d_model(
                embedded_model,
                layer=PcbLayer.MECHANICAL_13,
                side=PcbBodyProjection.TOP,
                location_mils=(loc_x_mils, loc_y_mils),
                rotation_x_degrees=rx,
                rotation_y_degrees=ry,
                rotation_z_degrees=rz,
                standoff_height_mils=dz_mils,
                name=step_name,
            )
            plib.save(pcb_p)
            modified = True
            break

        if not modified or target_fp_name is None:
            raise ValueError(f"Footprint '{footprint_name}' not found inside {src_il.name}.")

        staged_out = tmp_dir / out_il.name
        build_res = AltiumIntLib.create_from_libraries(
            staged_out,
            schlib_paths=sch_paths,
            pcblib_paths=pcb_paths,
            overwrite=True,
        )
        for w in build_res.warnings:
            warnings.append(f"{w.subject}: {w.message}")

        out_il.parent.mkdir(parents=True, exist_ok=True)
        final_path = safe_install_file(staged_out, out_il, warnings_out=warnings)

    return AttachStepResult(
        output_path=final_path,
        footprint_name=target_fp_name,
        step_name=step_name,
        file_size_kb=final_path.stat().st_size / 1024.0,
        warnings=warnings,
    )

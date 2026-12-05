"""Technical Pilot Harness, Single-Source Artifact Emitter & Zoom Renderer.

Enforces the 5-Gate workflow contract (C01-C10, Tier-2 Profile P_*, Tier-3 Vessel Rules):
- Consumes validated `VESSEL_SPEC` v1 (`load_and_validate_vessel_spec`) and a Tier-2 profile.
- Builds a 5-zone engineer-style pilot DXF covering transverse frame geometry
  (floor interrupted at girder faces, plate-thickness-adjusted beam height,
  CENTER2/DASHED2 datums, carved concave R8/R50 notches), continuous longitudinal
  strip on shared station axis, standalone 4-DIM T-profile + LEADER + isolated
  SOURCE_GAP item on REVIEW_WITNESS, 1:1 extracted plate with outer L arrow (`hits==0`),
  and title/zone frame.
- Refuses to mask missing fabrication parts with X1=X2=0 (restricted strictly to witness).
- Refuses to overwrite locked DWG silently (`PermissionError`, zero `_R2.dwg` fallback).
- Generates `SOURCE_MAP.json`, `PART_REGISTRY.json`, `BOM.json`, and `HANDOFF.md` from
  one canonical `PilotBuildModel` + `gate_report` (never hand-typed counts).
"""
from __future__ import annotations

import collections
import ctypes
import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import ezdxf

from .cad_production_gates import (
    ACCORE_DEFAULT,
    DEFAULT_THK_COLORS,
    add_uniform_linear_dim,
    compute_geometry_fingerprint,
    create_clean_cad_doc,
    load_profile,
    run_universal_cad_gates,
    sample_lwpolyline_bulge_safe,
    save_and_audit_dwg_autocad,
    sha256_file,
)
from .marine_primitives import (
    carve_concave_arc_notches,
    interp_x_at_y,
    interp_y_at_x,
    offset_polyline_inward,
    place_outer_margin_anchor,
)
from .vessel_spec import load_and_validate_vessel_spec


@dataclass
class PilotPartRecord:
    part_code: str
    panel: str
    layer: str
    thickness_tag: str
    thickness_mm: float
    x1_qty: int
    x2_qty: int
    handle: str
    geometry_fingerprint: str
    authority_status: str
    role: str
    dwg_handle: str = ""
    open_gaps: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class PilotWitnessRecord:
    item_id: str
    panel: str
    layer: str
    handle: str
    geometry_fingerprint: str
    open_gap_id: str
    x1_qty: int = 0
    x2_qty: int = 0
    authority_status: str = "REVIEW_WITNESS"
    note: str = ""


@dataclass
class PilotBuildModel:
    vessel_id: str
    profile_id: str
    spec_sha256: str
    fabrication_parts: list[PilotPartRecord] = field(default_factory=list)
    witness_items: list[PilotWitnessRecord] = field(default_factory=list)
    carved_notches: list[dict[str, Any]] = field(default_factory=list)
    presentation_checks: dict[str, Any] = field(default_factory=dict)

    def add_fabrication_part(self, part: PilotPartRecord) -> None:
        if part.x1_qty == 0 and part.x2_qty == 0:
            raise ValueError(
                f"Forbidden X1=X2=0 masking on fabrication part {part.part_code!r}; "
                "X1=X2=0 is permitted only for REVIEW_WITNESS items."
            )
        self.fabrication_parts.append(part)

    def add_witness_item(self, item: PilotWitnessRecord) -> None:
        self.witness_items.append(item)

    def build_bom_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for p in self.fabrication_parts:
            rows.append({
                "part_code": p.part_code,
                "panel": p.panel,
                "layer": p.layer,
                "thickness_tag": p.thickness_tag,
                "thickness_mm": p.thickness_mm,
                "X1": p.x1_qty,
                "X2": p.x2_qty,
                "total_qty": p.x1_qty + p.x2_qty,
                "authority_status": p.authority_status,
            })
        for w in self.witness_items:
            rows.append({
                "part_code": w.item_id,
                "panel": w.panel,
                "layer": w.layer,
                "thickness_tag": "WITNESS",
                "thickness_mm": 0.0,
                "X1": w.x1_qty,
                "X2": w.x2_qty,
                "total_qty": w.x1_qty + w.x2_qty,
                "authority_status": w.authority_status,
                "open_gap_id": w.open_gap_id,
            })
        return rows


def check_dwg_lock_or_fail(dwg_path: Path) -> None:
    """Fail immediately with PermissionError if `dwg_path` has AutoCAD lock markers or exclusive handle lock.

    Never emits silent `_R2.dwg` fallback copies that create split-brain hashes.
    """
    parent = dwg_path.parent
    stem = dwg_path.stem
    for suffix in (".dwl", ".dwl2"):
        lock_file = parent / f"{stem}{suffix}"
        if lock_file.exists():
            raise PermissionError(f"AutoCAD lock file present ({lock_file.name}); refusing split-brain _R2 write")

    if not dwg_path.exists():
        return

    if os.name == "nt":
        GENERIC_READ = 0x80000000
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x80
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = ctypes.c_void_p
        h = k32.CreateFileW(
            str(dwg_path),
            GENERIC_READ,
            0,  # FILE_SHARE_NONE
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if h == INVALID_HANDLE_VALUE or h is None:
            raise PermissionError(f"DWG file is locked by another process: {dwg_path}")
        k32.CloseHandle(ctypes.c_void_p(h))


def sync_dwg_handles_from_dxfout(dxfout_path: Path, source_map_data: dict[str, Any]) -> int:
    """Populate `dwg_handle` in `source_map_data['suon_parts']` from an AutoCAD _DXFOUT file by fingerprint."""
    rt_doc = ezdxf.readfile(dxfout_path)
    fp_queue: dict[str, collections.deque[str]] = collections.defaultdict(collections.deque)
    for ent in rt_doc.modelspace():
        fp = compute_geometry_fingerprint(ent)
        fp_queue[fp].append(ent.dxf.handle)

    synced = 0
    for rec in source_map_data.get("suon_parts", []):
        fp = rec.get("geometry_fingerprint", "")
        if fp and fp_queue.get(fp):
            rec["dwg_handle"] = fp_queue[fp].popleft()
            synced += 1
    return synced


def _dxfout_via_accore(dwg_path: Path, out_dxf: Path, accore_exe: Path = ACCORE_DEFAULT) -> bool:
    if not accore_exe.exists() or not dwg_path.exists():
        return False
    out_dxf.parent.mkdir(parents=True, exist_ok=True)
    if out_dxf.exists():
        out_dxf.unlink()
    with tempfile.TemporaryDirectory() as td:
        scr = Path(td) / "dxfout_sync.scr"
        scr.write_text(
            "\n".join([
                "_.DXFOUT",
                f'"{out_dxf}"',
                "16",
                "_.QUIT",
                "_No",
                "",
            ]),
            encoding="utf-8",
        )
        subprocess.run(
            [str(accore_exe), "/i", str(dwg_path), "/s", str(scr), "/l", "en-US"],
            capture_output=True,
            text=True,
            timeout=180,
        )
    return out_dxf.exists()


def _resolve_profile_layers(prof: dict[str, Any]) -> dict[str, Any]:
    fab_layers = list(prof.get("closed_fabrication_contour_layers") or ["SUON"])
    open_layers = list(prof.get("open_structural_profile_layers") or ["CURVES"])
    datum_layers = list(prof.get("centerline_or_datum_layers") or ["CHUAN"])
    ref_layers = list(prof.get("reference_graphic_layers") or ["DOTHI"])
    witness_layers = list(prof.get("source_witness_layers") or ["REVIEW_WITNESS"])
    used_dimstyles = list(prof.get("expected_used_dimstyles") or ["1-50"])
    hdr = prof.get("header_expectations") or {}
    thk_colors = dict(prof.get("thk_colors") or DEFAULT_THK_COLORS)
    if not thk_colors:
        thk_colors = dict(DEFAULT_THK_COLORS)
    return {
        "fab_layer": fab_layers[0],
        "open_layer": open_layers[0],
        "datum_layer": datum_layers[0],
        "ref_layer": ref_layers[0],
        "witness_layer": witness_layers[0],
        "dimstyle": used_dimstyles[0],
        "dim_layer": str(hdr.get("$CLAYER", "Dim")),
        "text_style": str(hdr.get("$DIMTXSTY", "MHH_REVIEW")),
        "thk_colors": thk_colors,
    }


def _add_t_profile_with_4_dims(
    msp: Any,
    origin: tuple[float, float],
    flange_w: float,
    flange_t: float,
    web_h: float,
    web_t: float,
    fab_layer: str,
    fab_color: int,
    dimstyle: str,
    dim_layer: str,
    text_style: str,
    label: str,
) -> tuple[Any, list[tuple[float, float]]]:
    """Emit standalone T-profile contour with 4 separate DIMs (flange_w, flange_t, web_h, web_t) + leader."""
    ox, oy = float(origin[0]), float(origin[1])
    total_h = web_h + flange_t
    hw = 0.5 * web_t
    hf = 0.5 * flange_w
    pts = [
        (ox - hw, oy),
        (ox + hw, oy),
        (ox + hw, oy + web_h),
        (ox + hf, oy + web_h),
        (ox + hf, oy + total_h),
        (ox - hf, oy + total_h),
        (ox - hf, oy + web_h),
        (ox - hw, oy + web_h),
    ]
    ent = msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": fab_layer, "color": fab_color})
    # 1) Flange width (top horizontal)
    add_uniform_linear_dim(msp, (ox - hf, oy + total_h), (ox + hf, oy + total_h), (ox, oy + total_h + 110.0), angle=0.0, dimstyle=dimstyle, layer=dim_layer)
    # 2) Flange thickness (right vertical on flange lip)
    add_uniform_linear_dim(msp, (ox + hf, oy + web_h), (ox + hf, oy + total_h), (ox + hf + 120.0, oy + web_h + 0.5 * flange_t), angle=90.0, dimstyle=dimstyle, layer=dim_layer)
    # 3) Web height (left vertical)
    add_uniform_linear_dim(msp, (ox - hw, oy), (ox - hf, oy + web_h), (ox - hf - 140.0, oy + 0.5 * web_h), angle=90.0, dimstyle=dimstyle, layer=dim_layer)
    # 4) Web thickness (bottom horizontal)
    add_uniform_linear_dim(msp, (ox - hw, oy), (ox + hw, oy), (ox, oy - 110.0), angle=0.0, dimstyle=dimstyle, layer=dim_layer)
    # Leader callout
    msp.add_leader(
        [(ox + hw, oy + 0.4 * web_h), (ox + hf + 240.0, oy + 0.4 * web_h)],
        dxfattribs={"layer": "CHU", "color": 7, "dimstyle": dimstyle},
    )
    msp.add_text(
        label,
        dxfattribs={"layer": "CHU", "color": 7, "height": 75.0, "style": text_style, "insert": (ox + hf + 260.0, oy + 0.4 * web_h - 35.0)},
    )
    return ent, pts


def emit_synchronized_artifacts(
    model: PilotBuildModel,
    gate_report: dict[str, Any],
    out_dir: Path,
) -> dict[str, Path]:
    """Write SOURCE_MAP.json, PART_REGISTRY.json, BOM.json, and HANDOFF.md from one canonical state."""
    out_dir.mkdir(parents=True, exist_ok=True)
    open_gaps = sorted({
        *(g for p in model.fabrication_parts for g in p.open_gaps),
        *(w.open_gap_id for w in model.witness_items if w.open_gap_id),
        *[
            str(item.get("path", ""))
            for item in (gate_report.get("gates", {}).get("G09_CLAIM_LEVEL_MATRIX", {}).get("open_gap_samples") or [])
        ],
    })
    g09 = gate_report.get("gates", {}).get("G09_CLAIM_LEVEL_MATRIX", {})
    gate_open_count = int(g09.get("open_gap_count", len(open_gaps)))
    has_open_gaps = gate_open_count > 0 or len(model.witness_items) > 0
    release_state = (
        "REVIEW_ONLY_PARTIAL_REVIEW_WITH_GAPS"
        if has_open_gaps
        else "VERIFIED_COMPLETE"
    )
    cnc_state = "HOLD" if has_open_gaps else "READY_FOR_NESTING_CHECK"

    source_map_data = {
        "vessel_id": model.vessel_id,
        "profile_id": model.profile_id,
        "spec_sha256": model.spec_sha256,
        "dxf_sha256": gate_report.get("dxf_sha256"),
        "dwg_sha256": gate_report.get("dwg_sha256"),
        "suon_parts": [
            {
                "part_code": p.part_code,
                "panel": p.panel,
                "layer": p.layer,
                "thickness_tag": p.thickness_tag,
                "thickness_mm": p.thickness_mm,
                "X1": p.x1_qty,
                "X2": p.x2_qty,
                "handle": p.handle,
                "dwg_handle": p.dwg_handle,
                "geometry_fingerprint": p.geometry_fingerprint,
                "authority_status": p.authority_status,
                "role": p.role,
                "open_gaps": p.open_gaps,
            }
            for p in model.fabrication_parts
        ] + [
            {
                "part_code": w.item_id,
                "panel": w.panel,
                "layer": w.layer,
                "thickness_tag": "WITNESS",
                "X1": w.x1_qty,
                "X2": w.x2_qty,
                "handle": w.handle,
                "geometry_fingerprint": w.geometry_fingerprint,
                "authority_status": w.authority_status,
                "open_gaps": [w.open_gap_id],
            }
            for w in model.witness_items
        ],
        "carved_notches": model.carved_notches,
    }
    src_map_path = out_dir / "SOURCE_MAP.json"
    src_map_path.write_text(json.dumps(source_map_data, indent=2, ensure_ascii=False), encoding="utf-8")

    registry_data = {
        "vessel_id": model.vessel_id,
        "profile_id": model.profile_id,
        "fabrication_part_count": len(model.fabrication_parts),
        "witness_item_count": len(model.witness_items),
        "part_codes": [p.part_code for p in model.fabrication_parts],
        "witness_ids": [w.item_id for w in model.witness_items],
        "presentation_checks": model.presentation_checks,
    }
    reg_path = out_dir / "PART_REGISTRY.json"
    reg_path.write_text(json.dumps(registry_data, indent=2, ensure_ascii=False), encoding="utf-8")

    bom_rows = model.build_bom_rows()
    bom_data = {
        "vessel_id": model.vessel_id,
        "release_state": release_state,
        "cnc_state": cnc_state,
        "fabrication_total_qty": sum(r["total_qty"] for r in bom_rows if r["layer"] != model.witness_items[0].layer) if model.witness_items else sum(r["total_qty"] for r in bom_rows),
        "rows": bom_rows,
    }
    bom_path = out_dir / "BOM.json"
    bom_path.write_text(json.dumps(bom_data, indent=2, ensure_ascii=False), encoding="utf-8")

    buckets = gate_report.get("status_buckets", {})
    handoff_lines = [
        f"# PILOT HANDOFF — {model.vessel_id}",
        "",
        f"- Profile: `{model.profile_id}` | Spec SHA-256: `{model.spec_sha256[:16]}...`",
        f"- DXF SHA-256: `{gate_report.get('dxf_sha256')}`",
        f"- DWG SHA-256: `{gate_report.get('dwg_sha256')}`",
        f"- Release State: `{release_state}` | CNC: `{cnc_state}`",
        f"- Gate Summary Verdict: `{gate_report.get('summary_verdict')}` | Open Gap Count (`G09`): `{gate_open_count}`",
        f"- Fabrication Parts Emitted: `{len(model.fabrication_parts)}` | Isolated Witness Items (`X1=X2=0`): `{len(model.witness_items)}`",
        f"- Verified Pass Gates: `{buckets.get('verified_pass_gates', [])}` | Not Run Gates: `{buckets.get('not_run_gates', [])}` | Failed Gates: `{buckets.get('failed_gates', [])}`",
        "",
        "## BOM Summary (Auto-Generated)",
        "",
        "| part_code | panel | layer | thk_tag | X1 | X2 | authority_status |",
        "|---|---|---|---|---:|---:|---|",
    ]
    for row in bom_rows:
        handoff_lines.append(
            f"| `{row['part_code']}` | `{row['panel']}` | `{row['layer']}` | `{row['thickness_tag']}` | "
            f"{row['X1']} | {row['X2']} | `{row['authority_status']}` |"
        )
    handoff_path = out_dir / "HANDOFF.md"
    handoff_path.write_text("\n".join(handoff_lines) + "\n", encoding="utf-8")

    return {
        "source_map": src_map_path,
        "part_registry": reg_path,
        "bom": bom_path,
        "handoff": handoff_path,
    }


def render_pilot_zoom_pngs(dxf_path: Path, out_dir: Path) -> list[Path]:
    """Render full pilot overview and tight per-zone zoomed PNGs using Pillow + bulge-safe sampling."""
    import math
    from PIL import Image, ImageDraw, ImageFont

    aci_rgb = {
        1: (255, 85, 85),
        2: (255, 255, 85),
        3: (85, 255, 85),
        4: (85, 255, 255),
        5: (102, 153, 255),
        6: (255, 102, 255),
        7: (242, 242, 242),
        8: (154, 160, 166),
        30: (255, 170, 68),
    }

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    layer_colors = {ly.dxf.name: int(ly.dxf.color) for ly in doc.layers}
    try:
        font_title = ImageFont.truetype("arial.ttf", 22)
        font_label = ImageFont.truetype("arial.ttf", 14)
    except Exception:
        font_title = ImageFont.load_default()
        font_label = ImageFont.load_default()

    def _color_of(ent: Any) -> tuple[int, int, int]:
        c = int(ent.dxf.get("color", 256))
        if c == 256:
            c = layer_colors.get(str(ent.dxf.get("layer", "0")), 7)
        return aci_rgb.get(abs(c), (216, 222, 233))

    def _world_to_px(
        x: float,
        y: float,
        xmin: float,
        ymin: float,
        scale: float,
        ox: float,
        oy: float,
        img_h: int,
    ) -> tuple[float, float]:
        return ox + (x - xmin) * scale, img_h - (oy + (y - ymin) * scale)

    def _draw_dashed(
        draw: Any,
        p0: tuple[float, float],
        p1: tuple[float, float],
        col: tuple[int, int, int],
        width: int = 1,
    ) -> None:
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            return
        ux, uy = dx / dist, dy / dist
        pos = 0.0
        dash_len, gap_len = 12.0, 8.0
        while pos < dist:
            end_pos = min(dist, pos + dash_len)
            draw.line(
                [(p0[0] + pos * ux, p0[1] + pos * uy), (p0[0] + end_pos * ux, p0[1] + end_pos * uy)],
                fill=col,
                width=width,
            )
            pos += dash_len + gap_len

    def _draw_entity(
        draw: Any,
        ent: Any,
        xmin: float,
        ymin: float,
        scale: float,
        ox: float,
        oy: float,
        img_h: int,
    ) -> None:
        dt = ent.dxftype()
        col = _color_of(ent)
        lt = str(ent.dxf.get("linetype", "")).upper()
        is_dashed = ("DASH" in lt) or ("CENTER" in lt)
        lw = 2 if dt == "LWPOLYLINE" and ent.closed else 1

        def _tp(wx: float, wy: float) -> tuple[float, float]:
            return _world_to_px(wx, wy, xmin, ymin, scale, ox, oy, img_h)

        if dt == "LWPOLYLINE":
            pts, _ = sample_lwpolyline_bulge_safe(ent)
            if len(pts) >= 2:
                px_pts = [_tp(px, py) for px, py in pts]
                if is_dashed:
                    for i in range(len(px_pts) - 1):
                        _draw_dashed(draw, px_pts[i], px_pts[i + 1], col, width=lw)
                else:
                    draw.line(px_pts, fill=col, width=lw)
        elif dt == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            p0, p1 = _tp(float(s.x), float(s.y)), _tp(float(e.x), float(e.y))
            if is_dashed:
                _draw_dashed(draw, p0, p1, col, width=lw)
            else:
                draw.line([p0, p1], fill=col, width=lw)
        elif dt == "SOLID":
            pts_s = [
                ent.dxf.get(k) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if ent.dxf.get(k) is not None
            ]
            if len(pts_s) >= 3:
                poly_s = [_tp(float(v[0]), float(v[1])) for v in pts_s]
                draw.polygon(poly_s, fill=col)
        elif dt == "CIRCLE":
            c = ent.dxf.center
            r_px = max(1.5, float(ent.dxf.radius) * scale)
            cx_px, cy_px = _tp(float(c[0]), float(c[1]))
            draw.ellipse([cx_px - r_px, cy_px - r_px, cx_px + r_px, cy_px + r_px], outline=col, width=1)
        elif dt == "LEADER":
            verts = list(ent.vertices)
            if len(verts) >= 2:
                draw.line([_tp(float(v[0]), float(v[1])) for v in verts], fill=col, width=2)
        elif dt == "TEXT":
            ins = ent.dxf.insert
            px, py = _tp(float(ins.x), float(ins.y))
            draw.text((px, py - 12), str(ent.dxf.text), fill=col, font=font_label)
        elif dt == "MTEXT":
            ins = ent.dxf.insert
            px, py = _tp(float(ins.x), float(ins.y))
            txt = ent.plain_text() if hasattr(ent, "plain_text") else str(ent.text)
            draw.text((px, py - 10), txt, fill=col, font=font_label)
        elif dt == "DIMENSION":
            try:
                for ve in ent.virtual_entities():
                    _draw_entity(draw, ve, xmin, ymin, scale, ox, oy, img_h)
            except Exception:
                pass

    views = [
        ("pilot_overview.png", "Pilot 5-Zone Overview", (-400.0, 13200.0), (-500.0, 6200.0)),
        ("zoom_z1_transverse_frame.png", "Z1 Transverse Frame + Floor Interrupted + R8/R50", (-450.0, 2550.0), (-400.0, 2900.0)),
        ("zoom_z2_longitudinal_strip.png", "Z2 Longitudinal Strip + R8 + Station Ticks", (3300.0, 7700.0), (-400.0, 1800.0)),
        ("zoom_z3_t_profile_and_witness.png", "Z3 4-DIM T-Profile + Leader + Isolated Witness", (7800.0, 12700.0), (-100.0, 1700.0)),
        ("zoom_z4_plate_extraction_l_arrow.png", "Z4 1:1 Plate Extraction + Outer L Arrow", (-100.0, 2500.0), (3700.0, 5400.0)),
    ]
    out_paths: list[Path] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    entities = list(msp)
    img_w, img_h = 1600, 960
    pad_x, pad_top, pad_bot = 60.0, 70.0, 50.0

    for fname, title, (xmin, xmax), (ymin, ymax) in views:
        img = Image.new("RGB", (img_w, img_h), (27, 31, 35))
        draw = ImageDraw.Draw(img)
        span_x = max(1e-6, xmax - xmin)
        span_y = max(1e-6, ymax - ymin)
        scale = min((img_w - 2 * pad_x) / span_x, (img_h - pad_top - pad_bot) / span_y)
        ox = 0.5 * (img_w - span_x * scale)
        oy = pad_bot + 0.5 * ((img_h - pad_top - pad_bot) - span_y * scale)

        draw.text((24, 16), title, fill=(242, 242, 242), font=font_title)
        draw.rectangle([12, 50, img_w - 12, img_h - 12], outline=(68, 76, 86), width=1)
        for ent in entities:
            _draw_entity(draw, ent, xmin, ymin, scale, ox, oy, img_h)

        p_out = out_dir / fname
        img.save(p_out, format="PNG")
        out_paths.append(p_out)
    return out_paths


def build_technical_pilot(
    spec_or_path: dict[str, Any] | Path | str,
    out_dir: Path,
    source_files: list[Path] | None = None,
    run_autocad: bool = False,
    accore_exe: Path = ACCORE_DEFAULT,
    render_zooms: bool = True,
) -> dict[str, Any]:
    """Execute Pilot Cổng 2–4: validate spec, build 5-zone pilot DXF, audit/gate, and emit artifacts."""
    spec = load_and_validate_vessel_spec(spec_or_path)
    profile_id = str(spec["presentation_profile"]["profile_id"])
    prof = load_profile(profile_id)
    style = _resolve_profile_layers(prof)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dxf_path = out_dir / f"{spec['vessel_id']}_PILOT.dxf"
    dwg_path = out_dir / f"{spec['vessel_id']}_PILOT.dwg"
    src_map_path = out_dir / "SOURCE_MAP.json"

    doc = create_clean_cad_doc(
        dimstyle_name=style["dimstyle"],
        text_style=style["text_style"],
        active_layer=style["dim_layer"],
    )
    thk_colors = style["thk_colors"]
    fab_layer = style["fab_layer"]
    open_layer = style["open_layer"]
    datum_layer = style["datum_layer"]
    ref_layer = style["ref_layer"]
    witness_layer = style["witness_layer"]
    dimstyle = style["dimstyle"]
    dim_layer = style["dim_layer"]
    text_style = style["text_style"]

    for lyr, col, lt in (
        (fab_layer, int(thk_colors.get("s8", 4)), "CONTINUOUS"),
        (open_layer, 1, "CONTINUOUS"),
        (datum_layer, 8, "CENTER2"),
        (ref_layer, 4, "CONTINUOUS"),
        (witness_layer, 3, "CONTINUOUS"),
        ("CHU", 7, "CONTINUOUS"),
        (dim_layer, 8, "CONTINUOUS"),
    ):
        if lyr not in doc.layers:
            doc.layers.add(lyr, color=col, linetype=lt)
    msp = doc.modelspace()
    model = PilotBuildModel(
        vessel_id=str(spec["vessel_id"]),
        profile_id=profile_id,
        spec_sha256=str(spec["_meta"]["spec_sha256"]),
    )

    s8_col = int(thk_colors.get("s8", 4))
    s10_col = int(thk_colors.get("s10", 2))
    s14_col = int(thk_colors.get("s14", 1))

    # --- ZONE 5: Sheet frame & title block (non-fabrication reference) ---
    msp.add_lwpolyline([( -200.0, -300.0), (12800.0, -300.0), (12800.0, 5800.0), (-200.0, 5800.0)], close=True, dxfattribs={"layer": ref_layer, "color": 8})
    msp.add_text(
        f"PILOT {spec['vessel_id']} ({profile_id}) REVIEW_ONLY",
        dxfattribs={"layer": "CHU", "color": 7, "height": 110.0, "style": text_style, "insert": (200.0, 5400.0)},
    )

    # --- ZONE 1: Transverse Frame Panel (continuous curved hull, girder-interrupted floor, plate-thickness beam, carved R50+R8) ---
    # Open moulded hull line
    hull_pts = [(0.0, 0.0), (800.0, 20.0), (1500.0, 180.0), (2000.0, 800.0), (2150.0, 2400.0)]
    msp.add_lwpolyline(hull_pts, close=False, dxfattribs={"layer": open_layer, "color": 1})
    # Datum CL (CENTER2) & baseline (DASHED2)
    msp.add_lwpolyline([(0.0, -200.0), (0.0, 2800.0)], close=False, dxfattribs={"layer": datum_layer, "color": 1, "linetype": "CENTER2"})
    msp.add_lwpolyline([(-100.0, 0.0), (2400.0, 0.0)], close=False, dxfattribs={"layer": datum_layer, "color": 8, "linetype": "DASHED2"})

    # Longitudinal girder web interrupted between x=950 and x=958 (thickness=8mm); floor bay splits left & right
    girder_x0, girder_x1 = 950.0, 958.0
    floor_top_y = 600.0
    y_at_0 = interp_y_at_x(hull_pts, 0.0)
    y_at_g0 = interp_y_at_x(hull_pts, girder_x0)
    floor_left_raw = [
        (0.0, y_at_0, 0.0),
        (girder_x0, y_at_g0, 0.0),
        (girder_x0, floor_top_y, 0.0),
        (0.0, floor_top_y, 0.0),
    ]
    floor_left_carved, fl_notches = carve_concave_arc_notches(floor_left_raw, [(480.0, interp_y_at_x(hull_pts, 480.0))], radius=8.0)
    model.carved_notches.extend(fl_notches)
    fl_ent = msp.add_lwpolyline(floor_left_carved, format="xyb", close=True, dxfattribs={"layer": fab_layer, "color": s8_col})
    for nr in fl_notches:
        msp.add_circle(nr["arc_center"], 8.0, dxfattribs={"layer": ref_layer, "color": 4})
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z1-56DN-L",
        panel="Z1_TRANSVERSE_FRAME",
        layer=fab_layer,
        thickness_tag="s8",
        thickness_mm=8.0,
        x1_qty=1,
        x2_qty=1,
        handle=fl_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(fl_ent),
        authority_status="PASS_WITH_SCOPE",
        role="TRANSVERSE_FLOOR_INTERRUPTED_LEFT",
    ))

    # Right bay stops at outer face of longitudinal girder (x=958..1800) with inward frame offset
    y_at_g1 = interp_y_at_x(hull_pts, girder_x1)
    y_at_end = interp_y_at_x(hull_pts, 1780.0)
    floor_right_raw = [
        (girder_x1, y_at_g1, 0.0),
        (1780.0, y_at_end, 0.0),
        (1780.0, floor_top_y, 0.0),
        (girder_x1, floor_top_y, 0.0),
    ]
    floor_right_carved, fr_notches = carve_concave_arc_notches(floor_right_raw, [(1350.0, interp_y_at_x(hull_pts, 1350.0))], radius=50.0)
    model.carved_notches.extend(fr_notches)
    fr_ent = msp.add_lwpolyline(floor_right_carved, format="xyb", close=True, dxfattribs={"layer": fab_layer, "color": s8_col})
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z1-56DN-R",
        panel="Z1_TRANSVERSE_FRAME",
        layer=fab_layer,
        thickness_tag="s8",
        thickness_mm=8.0,
        x1_qty=1,
        x2_qty=1,
        handle=fr_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(fr_ent),
        authority_status="PASS_WITH_SCOPE",
        role="TRANSVERSE_FLOOR_INTERRUPTED_RIGHT",
    ))

    # Continuous vertical side frame offset inward cleanly from hull leg
    side_hull_leg = [(1780.0, floor_top_y), (2000.0, 800.0), (2150.0, 2400.0)]
    side_inner = offset_polyline_inward(side_hull_leg, 200.0, interior_hint=(1500.0, 1500.0))
    frame_poly = side_hull_leg + list(reversed(side_inner))
    sf_ent = msp.add_lwpolyline(frame_poly, close=True, dxfattribs={"layer": fab_layer, "color": s8_col})
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z1-56SN",
        panel="Z1_TRANSVERSE_FRAME",
        layer=fab_layer,
        thickness_tag="s8",
        thickness_mm=8.0,
        x1_qty=1,
        x2_qty=1,
        handle=sf_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(sf_ent),
        authority_status="PASS_WITH_SCOPE",
        role="CONTINUOUS_SIDE_FRAME",
    ))

    # Deck beam respecting plate thickness (+14mm upward from theoretical deck y=2400, web downward to 2200)
    deck_thk = float(spec["material_face_rules"].get("deck_plate_thickness_mm", 14.0))
    y_deck_theo = 2400.0
    y_deck_top = y_deck_theo + deck_thk
    msp.add_lwpolyline([(0.0, y_deck_top), (2150.0, y_deck_top)], close=False, dxfattribs={"layer": datum_layer, "color": s14_col, "linetype": "DASHED2"})
    beam_poly = [(0.0, 2200.0), (1950.0, 2200.0), (1950.0, y_deck_theo), (0.0, y_deck_theo)]
    bm_ent = msp.add_lwpolyline(beam_poly, close=True, dxfattribs={"layer": fab_layer, "color": s10_col})
    add_uniform_linear_dim(msp, (0.0, 2200.0), (0.0, y_deck_theo), (-280.0, 2300.0), angle=90.0, dimstyle=dimstyle, layer=dim_layer)
    add_uniform_linear_dim(msp, (2150.0, y_deck_theo), (2150.0, y_deck_top), (2280.0, y_deck_theo + 0.5 * deck_thk), angle=90.0, dimstyle=dimstyle, layer=dim_layer)
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z1-56XB",
        panel="Z1_TRANSVERSE_FRAME",
        layer=fab_layer,
        thickness_tag="s10",
        thickness_mm=10.0,
        x1_qty=1,
        x2_qty=1,
        handle=bm_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(bm_ent),
        authority_status="PASS_WITH_SCOPE",
        role="DECK_BEAM_WITH_PLATE_ALLOWANCE",
    ))

    # --- ZONE 2: Continuous Longitudinal Strip (SD/SM) on shared station axis ---
    u0, u1 = 3600.0, 7200.0
    msp.add_lwpolyline([(u0 - 150.0, 0.0), (u1 + 150.0, 0.0)], close=False, dxfattribs={"layer": datum_layer, "color": 1, "linetype": "CENTER2"})
    for idx_tick in range(7):
        xt = u0 + idx_tick * 600.0
        msp.add_line((xt, -60.0), (xt, 700.0), dxfattribs={"layer": datum_layer, "color": 8})
        msp.add_text(f"S{idx_tick*2}", dxfattribs={"layer": "CHU", "color": 7, "height": 65.0, "style": text_style, "insert": (xt - 40.0, -140.0)})
    sd_raw = [(u0, 600.0, 0.0), (u1, 600.0, 0.0), (u1, 1200.0, 0.0), (u0, 1200.0, 0.0)]
    sd_carved, sd_notches = carve_concave_arc_notches(sd_raw, [(4800.0, 600.0), (6000.0, 600.0)], radius=8.0)
    model.carved_notches.extend(sd_notches)
    sd_ent = msp.add_lwpolyline(sd_carved, format="xyb", close=True, dxfattribs={"layer": fab_layer, "color": s8_col})
    add_uniform_linear_dim(msp, (u0, 600.0), (u1, 600.0), (5400.0, 420.0), angle=0.0, dimstyle=dimstyle, layer=dim_layer)
    add_uniform_linear_dim(msp, (u1, 600.0), (u1, 1200.0), (u1 + 180.0, 900.0), angle=90.0, dimstyle=dimstyle, layer=dim_layer)
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z2-SD0-STRIP",
        panel="Z2_LONGITUDINAL_STRIP",
        layer=fab_layer,
        thickness_tag="s8",
        thickness_mm=8.0,
        x1_qty=1,
        x2_qty=1,
        handle=sd_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(sd_ent),
        authority_status="PASS_WITH_SCOPE",
        role="CONTINUOUS_LONGITUDINAL_STRIP",
    ))

    # --- ZONE 3: Standalone 4-DIM T-Profile + Leader + Isolated SOURCE_GAP Witness ---
    t_ent, _ = _add_t_profile_with_4_dims(
        msp,
        origin=(8500.0, 300.0),
        flange_w=120.0,
        flange_t=12.0,
        web_h=580.0,
        web_t=10.0,
        fab_layer=fab_layer,
        fab_color=s10_col,
        dimstyle=dimstyle,
        dim_layer=dim_layer,
        text_style=text_style,
        label="T120x12/580x10",
    )
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z3-T120-SAMPLE",
        panel="Z3_DETAIL_T",
        layer=fab_layer,
        thickness_tag="s10",
        thickness_mm=10.0,
        x1_qty=1,
        x2_qty=0,
        handle=t_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(t_ent),
        authority_status="PASS_WITH_SCOPE",
        role="T_PROFILE_4DIM_SAMPLE",
    ))

    # Isolated SOURCE_GAP node strictly on REVIEW_WITNESS with X1=X2=0
    gap_id = str((spec["_meta"].get("open_gap_ids") or ["GAP_PILOT_SOURCE_MISSING"])[0])
    wit_pts = [(10050.0, 300.0), (11250.0, 300.0), (11250.0, 1200.0), (10050.0, 1200.0)]
    wit_ent = msp.add_lwpolyline(wit_pts, close=True, dxfattribs={"layer": witness_layer, "color": 3})
    msp.add_text(
        f"WITNESS {gap_id} (X1=X2=0)",
        dxfattribs={"layer": "CHU", "color": 3, "height": 70.0, "style": text_style, "insert": (10050.0, 1280.0)},
    )
    model.add_witness_item(PilotWitnessRecord(
        item_id="Z3-SOURCE-GAP-WITNESS",
        panel="Z3_SOURCE_GAP_WITNESS",
        layer=witness_layer,
        handle=wit_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(wit_ent),
        open_gap_id=gap_id,
        x1_qty=0,
        x2_qty=0,
        authority_status="REVIEW_WITNESS",
    ))

    # --- ZONE 4: 1:1 Plate Extraction with Carved R8 & Strictly Outer L Arrow ---
    z4_raw = [(200.0, 3900.0, 0.0), (2000.0, 3900.0, 0.0), (2000.0, 5000.0, 0.0), (200.0, 5000.0, 0.0)]
    z4_carved, z4_notches = carve_concave_arc_notches(z4_raw, [(1100.0, 3900.0)], radius=8.0)
    model.carved_notches.extend(z4_notches)
    z4_ent = msp.add_lwpolyline(z4_carved, format="xyb", close=True, dxfattribs={"layer": fab_layer, "color": s8_col})
    z4_xy = [(p[0], p[1]) for p in z4_raw]
    arrow_info = place_outer_margin_anchor(z4_xy, side="right", margin=80.0, glyph_size=(140.0, 140.0))
    ax0, ay0, ax1, ay1 = arrow_info["bbox"]
    msp.add_line((ax0, ay0), (ax0, ay1), dxfattribs={"layer": "CHU", "color": 7})
    msp.add_line((ax0, ay0), (ax1, ay0), dxfattribs={"layer": "CHU", "color": 7})
    msp.add_text("L", dxfattribs={"layer": "CHU", "color": 7, "height": 80.0, "style": text_style, "insert": (ax0 + 25.0, ay0 + 25.0)})
    msp.add_text("Z4-1:1-PLATE X1=1 X2=1", dxfattribs={"layer": "CHU", "color": s8_col, "height": 80.0, "style": text_style, "insert": (300.0, 4400.0)})
    model.add_fabrication_part(PilotPartRecord(
        part_code="Z4-PLATE-1TO1",
        panel="Z4_PLATE_EXTRACTION",
        layer=fab_layer,
        thickness_tag="s8",
        thickness_mm=8.0,
        x1_qty=1,
        x2_qty=1,
        handle=z4_ent.dxf.handle,
        geometry_fingerprint=compute_geometry_fingerprint(z4_ent),
        authority_status="PASS_WITH_SCOPE",
        role="EXTRACTED_1_TO_1_PLATE",
    ))

    model.presentation_checks = {
        "zone1_interrupted_floor_gap_mm": round(girder_x1 - girder_x0, 3),
        "deck_beam_plate_allowance_mm": deck_thk,
        "z4_outer_arrow_hits": arrow_info["hits"],
        "t_profile_separate_dims": 4,
        "carved_notch_count": len(model.carved_notches),
    }

    doc.saveas(dxf_path)

    # Initial SOURCE_MAP before optional native AutoCAD roundtrip handle sync
    src_map_initial = {
        "vessel_id": model.vessel_id,
        "suon_parts": [
            {
                "part_code": p.part_code,
                "panel": p.panel,
                "layer": p.layer,
                "thickness_tag": p.thickness_tag,
                "handle": p.handle,
                "dwg_handle": "",
                "geometry_fingerprint": p.geometry_fingerprint,
                "authority_status": p.authority_status,
                "open_gaps": p.open_gaps,
            }
            for p in model.fabrication_parts
        ] + [
            {
                "part_code": w.item_id,
                "panel": w.panel,
                "layer": w.layer,
                "thickness_tag": "WITNESS",
                "handle": w.handle,
                "geometry_fingerprint": w.geometry_fingerprint,
                "authority_status": w.authority_status,
                "open_gaps": [w.open_gap_id],
            }
            for w in model.witness_items
        ],
    }
    src_map_path.write_text(json.dumps(src_map_initial, indent=2, ensure_ascii=False), encoding="utf-8")

    dwg_arg: Path | None = None
    save_receipt: dict[str, Any] | None = None
    if run_autocad:
        check_dwg_lock_or_fail(dwg_path)
        save_receipt = save_and_audit_dwg_autocad(
            dxf_path=dxf_path,
            dwg_candidates=[dwg_path],  # Never fallback to _R2.dwg
            dimstyle=dimstyle,
            active_layer=dim_layer,
            accore_exe=accore_exe,
            scratch_dir=out_dir / "native_receipt",
        )
        if save_receipt.get("audit_status") != "PASS_0_0" or not dwg_path.exists():
            raise RuntimeError(f"AutoCAD save/audit failed: {save_receipt}")
        dwg_arg = dwg_path
        rt_dxf = out_dir / "native_receipt" / "handle_sync_dxfout.dxf"
        if _dxfout_via_accore(dwg_path, rt_dxf, accore_exe=accore_exe):
            sync_dwg_handles_from_dxfout(rt_dxf, src_map_initial)
            dwg_h_by_part = {r["part_code"]: r.get("dwg_handle", "") for r in src_map_initial["suon_parts"]}
            for p in model.fabrication_parts:
                p.dwg_handle = dwg_h_by_part.get(p.part_code, "")
            src_map_path.write_text(json.dumps(src_map_initial, indent=2, ensure_ascii=False), encoding="utf-8")

    src_manifest = {str(sf): sha256_file(sf) for sf in (source_files or []) if Path(sf).exists()}
    gate_report = run_universal_cad_gates(
        dxf_path=dxf_path,
        dwg_path=dwg_arg,
        source_map_path=src_map_path,
        profile=profile_id,
        source_files=source_files,
        source_manifest=src_manifest if src_manifest else None,
        claimed_status="PARTIAL",
        skip_autocad=not run_autocad,
        accore_exe=accore_exe,
        scratch_dir=out_dir / "native_receipt",
    )
    gate_path = out_dir / "PRODUCTION_GATES_REPORT.json"
    gate_path.write_text(json.dumps(gate_report, indent=2, ensure_ascii=False), encoding="utf-8")

    artifacts = emit_synchronized_artifacts(model, gate_report, out_dir)
    zooms = render_pilot_zoom_pngs(dxf_path, out_dir / "zoom_pngs") if render_zooms else []

    return {
        "vessel_id": model.vessel_id,
        "profile_id": profile_id,
        "dxf_path": dxf_path,
        "dwg_path": dwg_arg,
        "save_receipt": save_receipt,
        "gate_report": gate_report,
        "gate_report_path": gate_path,
        "artifacts": artifacts,
        "zoom_pngs": zooms,
        "model": model,
    }

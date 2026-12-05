"""Full-ship 1:1 structural builder and non-overlapping SheetZonePacker.

Consumes a validated `VESSEL_SPEC` v2 + `HullStationLoft` and emits:
- Zone 3A_FRAMES: 1:1 closed fabrication contours (DN, MH, SN/SN1/SN2, BM) across all stations
- Zone 3B_LONGITUDINAL: 1:1 sliced CD girders & SM stringers via HullStationLoft
- Zone 3C_BULKHEADS: 1:1 closed transverse bulkheads clipped to exact station curves
- Zone 3D_SUMMARY_AND_WITNESS: isolated REVIEW_WITNESS gaps (X1=X2=0) + summary block
- Single-source SOURCE_MAP.json, PART_REGISTRY.json, and BOM.json.

Contains zero vessel-specific constants, coordinates, scantlings, or host paths.
"""
from __future__ import annotations

import collections
import fnmatch
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import ezdxf

from .cad_production_gates import (
    DEFAULT_THK_COLORS,
    add_uniform_linear_dim,
    compute_geometry_fingerprint,
    create_clean_cad_doc,
    load_profile,
    sample_lwpolyline_bulge_safe,
)
from .engineering_gates import count_polygon_self_intersections, polygon_signed_area
from .hull_loft import HullStationLoft
from .marine_primitives import (
    build_bilge_bracket_contour,
    interp_x_at_y,
    interp_y_at_x,
    offset_polyline_inward,
    split_span_excluding_intervals,
)
from .vessel_spec import classify_spec_gaps, load_and_validate_vessel_spec


@dataclass
class ZonePlacement:
    name: str
    local_bbox: tuple[float, float, float, float]
    world_bbox: tuple[float, float, float, float]
    offset_xy: tuple[float, float]


class SheetZonePacker:
    """Packs named rectangular CAD zones with positive buffers (`0` overlap guaranteed)."""

    def __init__(self, origin: tuple[float, float] = (2000.0, 2000.0), padding_mm: float = 6000.0) -> None:
        self.origin = (float(origin[0]), float(origin[1]))
        self.padding_mm = float(padding_mm)
        self.placements: dict[str, ZonePlacement] = {}
        self._cursor_y = self.origin[1]
        self._row_x = self.origin[0]
        self._row_max_h = 0.0

    def place_zone(
        self,
        name: str,
        local_bbox: tuple[float, float, float, float],
        new_row: bool = True,
    ) -> ZonePlacement:
        lx0, ly0, lx1, ly1 = (float(v) for v in local_bbox)
        w = max(1.0, lx1 - lx0)
        h = max(1.0, ly1 - ly0)
        if new_row and self.placements:
            self._cursor_y += self._row_max_h + self.padding_mm
            self._row_x = self.origin[0]
            self._row_max_h = 0.0

        dx = self._row_x - lx0
        dy = self._cursor_y - ly0
        world = (lx0 + dx, ly0 + dy, lx1 + dx, ly1 + dy)
        pl = ZonePlacement(name=name, local_bbox=(lx0, ly0, lx1, ly1), world_bbox=world, offset_xy=(dx, dy))
        self.placements[name] = pl
        self._row_x += w + self.padding_mm
        self._row_max_h = max(self._row_max_h, h)
        return pl

    def to_zone_bboxes(self) -> dict[str, list[float]]:
        return {k: [round(v, 3) for v in pl.world_bbox] for k, pl in self.placements.items()}


def _is_simple_valid_poly(poly: Sequence[tuple[float, float]], min_area: float = 500.0) -> bool:
    if len(poly) < 3:
        return False
    area = abs(polygon_signed_area(poly))
    if area < float(min_area):
        return False
    return count_polygon_self_intersections(poly) == 0


def _clip_chain_y(chain: Sequence[tuple[float, float]], y_lo: float, y_hi: float) -> list[tuple[float, float]]:
    if y_hi <= y_lo + 1e-3 or len(chain) < 2:
        return []
    pts = [(float(p[0]), float(p[1])) for p in chain]
    if pts[0][1] > pts[-1][1]:
        pts.reverse()
    out: list[tuple[float, float]] = []
    if pts[0][1] < y_lo:
        out.append((interp_x_at_y(pts, y_lo), y_lo))
    else:
        out.append(pts[0])
    for px, py in pts:
        if y_lo + 1e-3 < py < y_hi - 1e-3:
            if math.hypot(px - out[-1][0], py - out[-1][1]) > 0.25:
                out.append((px, py))
    if pts[-1][1] > y_hi:
        x_top = interp_x_at_y(pts, y_hi)
        if math.hypot(x_top - out[-1][0], y_hi - out[-1][1]) > 0.25:
            out.append((x_top, y_hi))
    else:
        if math.hypot(pts[-1][0] - out[-1][0], pts[-1][1] - out[-1][1]) > 0.25:
            out.append(pts[-1])
    return out


def _clean_side_frame_poly(
    outer_leg: Sequence[tuple[float, float]],
    side_depth: float,
    x_clamp_max: float | None = None,
) -> list[tuple[float, float]] | None:
    """Build closed inward side-frame contour with fallback against sharp-knuckle offset crossings."""
    if len(outer_leg) < 2:
        return None
    leg = [(float(p[0]), float(p[1])) for p in outer_leg]
    if leg[0][1] > leg[-1][1]:
        leg.reverse()
    # Try true normal offset first
    inner = offset_polyline_inward(leg, side_depth, interior_hint=(0.0, 0.5 * (leg[0][1] + leg[-1][1])), x_clamp_max=x_clamp_max)
    # Trim inner chain cleanly inside [leg[0][1], leg[-1][1]]
    y0, y1 = leg[0][1], leg[-1][1]
    inner_trim: list[tuple[float, float]] = [(interp_x_at_y(inner, y0), y0)]
    for px, py in inner:
        if y0 + 1.0 < py < y1 - 1.0:
            inner_trim.append((px, py))
    inner_trim.append((interp_x_at_y(inner, y1), y1))
    poly = leg + list(reversed(inner_trim))
    if _is_simple_valid_poly(poly):
        return poly

    # Monotonic horizontal fallback guaranteed non-self-intersecting on tight bow/stern flares
    fallback_in: list[tuple[float, float]] = []
    for px, py in reversed(leg):
        ix = min(px + float(side_depth), -10.0)
        if x_clamp_max is not None:
            ix = min(ix, float(x_clamp_max))
        if ix <= px + 20.0:
            ix = min(px + float(side_depth), 0.0)
        fallback_in.append((ix, py))
    fb_poly = leg + fallback_in
    return fb_poly if _is_simple_valid_poly(fb_poly) else None


def _select_regime(station_idx: int, regimes: Sequence[dict[str, Any]]) -> dict[str, Any]:
    for reg in regimes:
        if int(reg["station_start"]) <= station_idx <= int(reg["station_end"]):
            return reg
    return dict(regimes[0])


def _resolve_layers_from_profile(prof: dict[str, Any]) -> dict[str, Any]:
    fab_layers = list(prof.get("closed_fabrication_contour_layers") or ["0"])
    open_layers = list(prof.get("open_structural_profile_layers") or ["CURVES"])
    datum_layers = list(prof.get("centerline_or_datum_layers") or ["CHUAN"])
    ref_layers = list(prof.get("reference_graphic_layers") or ["DOTHI"])
    witness_layers = list(prof.get("source_witness_layers") or ["REVIEW_WITNESS"])
    used_ds = list(prof.get("expected_used_dimstyles") or ["1-50"])
    hdr = prof.get("header_expectations") or {}
    thk_colors = dict(prof.get("thk_colors") or DEFAULT_THK_COLORS)
    text_layer = "chu" if "chu" in ref_layers else ref_layers[0]
    frame_layer = "DOTHI" if "DOTHI" in ref_layers else ref_layers[-1]
    return {
        "fab_layer": fab_layers[0],
        "open_layer": open_layers[0],
        "datum_layer": datum_layers[0],
        "text_layer": text_layer,
        "frame_layer": frame_layer,
        "witness_layer": witness_layers[0],
        "dimstyle": used_ds[0],
        "dim_layer": str(hdr.get("$CLAYER", "Dim")),
        "text_style": str(hdr.get("$DIMTXSTY", "STANDARD")),
        "thk_colors": thk_colors,
        "dim_attrs": {
            "dimscale": float(hdr.get("$DIMSCALE", 50.0)),
            "dimtxt": float(hdr.get("$DIMTXT", 1.8)),
            "dimasz": float(hdr.get("$DIMASZ", 1.8)),
            "dimclrd": int(hdr.get("$DIMCLRD", 8)),
            "dimclre": int(hdr.get("$DIMCLRE", 8)),
            "dimclrt": int(hdr.get("$DIMCLRT", 2)),
            "dimdec": int(hdr.get("$DIMDEC", 0)),
        },
    }


def _emit_floor_bay(
    hull_port: Sequence[tuple[float, float]],
    xb0: float,
    xb1: float,
    floor_mode: str,
    floor_h: float,
    y_ceil: float,
) -> list[tuple[float, float]] | None:
    y_b0 = interp_y_at_x(hull_port, xb0)
    y_b1 = interp_y_at_x(hull_port, xb1)
    if floor_mode.upper() == "HULL_PLUS_H":
        y_t0 = min(y_b0 + floor_h, y_ceil)
        y_t1 = min(y_b1 + floor_h, y_ceil)
    else:
        y_t0 = min(floor_h, y_ceil)
        y_t1 = min(floor_h, y_ceil)
    if y_t0 <= y_b0 + 40.0 or y_t1 <= y_b1 + 40.0:
        return None
    mid_b = [(x, y) for x, y in hull_port if xb1 + 8.0 < x < xb0 - 8.0 and y < min(y_t0, y_t1) - 10.0]
    mid_b.sort(key=lambda p: p[0], reverse=True)
    if floor_mode.upper() == "HULL_PLUS_H":
        mid_t = [(x, min(y + floor_h, y_ceil)) for x, y in reversed(mid_b)]
        poly = [(xb0, y_b0)] + mid_b + [(xb1, y_b1), (xb1, y_t1)] + mid_t + [(xb0, y_t0)]
    else:
        poly = [(xb0, y_b0)] + mid_b + [(xb1, y_b1), (xb1, y_t1), (xb0, y_t0)]
    return poly if _is_simple_valid_poly(poly) else None


def build_fullship_1to1(
    spec_or_path: Path | str | dict[str, Any],
    loft: HullStationLoft,
    out_dir: Path,
    dxf_filename: str | None = None,
    source_handles: dict[int, str] | None = None,
    source_file_label: str = "",
    run_id: str = "",
    source_doc: Any | None = None,
) -> dict[str, Any]:
    """Build a complete 1:1 full-ship blind DXF + unified SOURCE_MAP/PART_REGISTRY/BOM."""
    spec = load_and_validate_vessel_spec(spec_or_path)
    if spec["_meta"]["schema_version"] != "2.0.0":
        raise ValueError("build_fullship_1to1 requires VESSEL_SPEC schema_version '2.0.0'")
    gap_buckets = classify_spec_gaps(spec)
    gap_class_by_id = {
        g["gap_id"]: g["gap_class"]
        for items in gap_buckets.values()
        for g in items
    }
    gap_patterns: list[tuple[str, str, list[str]]] = [
        (
            str(g["gap_id"]),
            str(g.get("gap_class", "QUARANTINABLE_GAP")),
            [str(p) for p in (g.get("affected_parts") or []) if str(p).strip()],
        )
        for g in (spec.get("gap_registry") or [])
        if isinstance(g, dict) and g.get("gap_id") and (g.get("affected_parts") or [])
    ]

    out_dir.mkdir(parents=True, exist_ok=True)
    vessel_id = str(spec["vessel_id"])
    fcfg = spec["fullship_config"]
    pitch_mm = float(fcfg["pitch_mm"])
    regimes = list(fcfg["regimes"])
    layout_cfg = dict(fcfg.get("layout") or {})
    cols = int(layout_cfg.get("frame_cols", 16))
    cell_w = float(layout_cfg.get("frame_cell_w", 9200.0))
    cell_h = float(layout_cfg.get("frame_cell_h", 8600.0))
    dim_stations = set(int(s) for s in (layout_cfg.get("dim_stations") or []))

    prof_id = str(spec["presentation_profile"]["profile_id"])
    prof = load_profile(prof_id)
    ly_cfg = _resolve_layers_from_profile(prof)

    layer_defs: list[tuple[str, int, str]] = [
        (ly_cfg["fab_layer"], 7, "CONTINUOUS"),
        (ly_cfg["open_layer"], 1, "CONTINUOUS"),
        (ly_cfg["datum_layer"], 8, "CENTER2"),
        ("CHUAN", 8, "CENTER2"),
        ("DOTHI", 8, "CONTINUOUS"),
        ("chu", 7, "CONTINUOUS"),
        (ly_cfg["witness_layer"], 30, "CONTINUOUS"),
        (ly_cfg["dim_layer"], 8, "CONTINUOUS"),
    ]
    unique_layers: list[tuple[str, int, str]] = []
    seen_ln: set[str] = set()
    for lname, lcol, lt in layer_defs:
        if lname not in seen_ln:
            seen_ln.add(lname)
            unique_layers.append((lname, lcol, lt))

    doc = create_clean_cad_doc(
        dimstyle_name=ly_cfg["dimstyle"],
        dim_attrs=ly_cfg["dim_attrs"],
        text_style=ly_cfg["text_style"],
        active_layer=ly_cfg["dim_layer"],
        layers=unique_layers,
        ltscale=900.0,
    )
    msp = doc.modelspace()

    # Phase A: Compute 1:1 local geometries per zone before packing cleanly into ModelSpace
    # 1) 3D_SUMMARY_AND_WITNESS
    witness_items_cfg = list(fcfg.get("witness_items") or [])
    if not witness_items_cfg:
        for gap_id in spec["_meta"].get("open_gap_ids") or ["GAP_UNSPECIFIED"]:
            witness_items_cfg.append({"item_id": f"WIT_{gap_id}", "open_gap_id": gap_id, "label": gap_id})
    witness_preview_layers = list(fcfg.get("source_witness_layers") or [])
    witness_previews: list[dict[str, Any]] = []
    if source_doc is not None and witness_preview_layers:
        src_msp = source_doc.modelspace()
        for wl in witness_preview_layers:
            polys: list[list[tuple[float, float]]] = []
            for se in src_msp.query(f"LWPOLYLINE[layer=='{wl}']"):
                spts, _ = sample_lwpolyline_bulge_safe(se)
                if len(spts) >= 2:
                    polys.append([(float(p[0]), float(p[1])) for p in spts])
            if polys:
                # Keep largest/most representative contours so preview stays crisp and bounded
                polys_sorted = sorted(polys, key=len, reverse=True)[:250]
                witness_previews.append({"layer": wl, "total_count": len(polys), "polys": polys_sorted})

    z3d_w = max(35000.0, len(witness_items_cfg) * 8500.0 + 2000.0, len(witness_previews) * 8500.0 + 2000.0)
    z3d_h = 14800.0 if witness_previews else 8500.0

    # 2) 3C_BULKHEADS (clean multi-row packing: full transverse rows + partial wing row)
    bh_cfgs = list(fcfg.get("bulkheads") or [])
    full_built: list[dict[str, Any]] = []
    partial_built: list[dict[str, Any]] = []
    for bhc in bh_cfgs:
        st_idx = int(bhc["station_index"])
        if st_idx not in loft.sections:
            continue
        inner_x = bhc.get("inner_x_mm")
        plate = loft.build_transverse_bulkhead_plate(
            station_index=st_idx,
            deck_z=bhc.get("deck_z"),
            bottom_z=bhc.get("bottom_z"),
            deck_plate_offset_mm=float(bhc.get("deck_plate_offset_mm", 12.0)),
            mirror_full_breadth=bool(bhc.get("mirror_full_breadth", True)),
            stiffener_x_positions=bhc.get("stiffener_x_positions") or (),
            inner_x_mm=float(inner_x) if inner_x is not None else None,
        )
        bx0, by0, bx1, by1 = plate["bbox"]
        bw, bh_h = bx1 - bx0, by1 - by0
        if bw < 200.0 or bh_h < 200.0:
            continue
        entry = {"cfg": bhc, "plate": plate, "bbox": (bx0, by0, bx1, by1), "bw": bw, "bh_h": bh_h}
        is_partial = inner_x is not None or str(bhc.get("bulkhead_kind", "")).upper().startswith("PARTIAL")
        if is_partial:
            partial_built.append(entry)
        else:
            full_built.append(entry)

    bh_items: list[dict[str, Any]] = []
    bh_max_x = 12000.0
    bh_cursor_y = 1500.0
    bh_full_cols = 4
    bh_row_groups: list[tuple[list[dict[str, Any]], float]] = []
    for ri in range(0, len(full_built), bh_full_cols):
        bh_row_groups.append((full_built[ri : ri + bh_full_cols], 5200.0))
    if partial_built:
        bh_row_groups.append((partial_built, 4500.0))

    for row_entries, h_gap in bh_row_groups:
        row_x = 1200.0
        row_h = 0.0
        for item in row_entries:
            bx0, by0, bx1, by1 = item["bbox"]
            bw, bh_h = item["bw"], item["bh_h"]
            bh_items.append({"cfg": item["cfg"], "plate": item["plate"], "offset": (row_x - bx0, bh_cursor_y - by0)})
            advance = max(bw + h_gap, 5800.0)
            row_x += advance
            row_h = max(row_h, bh_h)
        bh_max_x = max(bh_max_x, row_x + 2000.0)
        bh_cursor_y += row_h + 3600.0

    z3c_w = max(12000.0, bh_max_x)
    z3c_h = max(6500.0, bh_cursor_y + 1200.0)

    # 3) 3B_LONGITUDINAL (1:1 CD girders and SM stringers)
    cd_strips: list[dict[str, Any]] = []
    for gcfg in fcfg.get("longitudinal_girders") or []:
        runs = loft.slice_longitudinal_girder(
            x_target=float(gcfg["x_mm"]),
            web_height_mm=float(gcfg.get("web_height_mm", 500.0)),
            flat_top_z=gcfg.get("flat_top_z", 500.0),
            deck_clearance_mm=float(gcfg.get("deck_clearance_mm", 180.0)),
            min_web_height_mm=float(gcfg.get("min_web_height_mm", 80.0)),
        )
        for ri, r in enumerate(runs):
            cd_strips.append({"cfg": gcfg, "run": r, "suffix": f"" if len(runs) == 1 else f"_{ri+1}", "kind": "CD"})

    sm_strips: list[dict[str, Any]] = []
    for scfg in fcfg.get("side_stringers") or []:
        runs = loft.slice_side_stringer(
            z_target=float(scfg["z_mm"]),
            web_width_mm=float(scfg.get("web_width_mm", 180.0)),
            min_width_mm=float(scfg.get("min_width_mm", 60.0)),
        )
        for ri, r in enumerate(runs):
            sm_strips.append({"cfg": scfg, "run": r, "suffix": f"" if len(runs) == 1 else f"_{ri+1}", "kind": "SM"})

    all_strips = cd_strips + sm_strips
    strip_cursor_y = 2600.0
    strip_max_x = 85000.0
    for st_item in all_strips:
        bx0, by0, bx1, by1 = st_item["run"]["bbox"]
        sh = by1 - by0
        st_item["local_origin"] = (3200.0 - bx0, strip_cursor_y - by0)
        st_item["local_bbox"] = (3200.0, strip_cursor_y, 3200.0 + (bx1 - bx0), strip_cursor_y + sh)
        strip_max_x = max(strip_max_x, 3200.0 + (bx1 - bx0) + 5200.0)
        strip_cursor_y += sh + 4500.0
    z3b_w = strip_max_x
    z3b_h = max(8000.0, strip_cursor_y + 2400.0)

    # 4) 3A_FRAMES grid bounds
    station_list = loft.station_indices
    n_rows = max(1, math.ceil(len(station_list) / cols))
    n_cols_eff = min(cols, max(1, len(station_list)))
    z3a_w = n_cols_eff * cell_w + 3000.0
    z3a_h = n_rows * cell_h + 3400.0

    # Pack all 4 zones cleanly with SheetZonePacker (0 overlap)
    packer = SheetZonePacker(origin=(2000.0, 2000.0), padding_mm=7000.0)
    pl_3d = packer.place_zone("3D_SUMMARY_AND_WITNESS", (0.0, 0.0, z3d_w, z3d_h), new_row=True)
    pl_3c = packer.place_zone("3C_BULKHEADS", (0.0, 0.0, z3c_w, z3c_h), new_row=False)
    pl_3b = packer.place_zone("3B_LONGITUDINAL", (0.0, 0.0, z3b_w, z3b_h), new_row=True)
    pl_3a = packer.place_zone("3A_FRAMES", (0.0, 0.0, z3a_w, z3a_h), new_row=True)

    # Emit zone frame borders on DOTHI (REFERENCE_GRAPHIC -> 0 UNCLASSIFIED polylines!)
    for zn_pl in (pl_3d, pl_3c, pl_3b, pl_3a):
        zx0, zy0, zx1, zy1 = zn_pl.world_bbox
        msp.add_lwpolyline(
            [(zx0, zy0), (zx1, zy0), (zx1, zy1), (zx0, zy1)],
            close=True,
            dxfattribs={"layer": ly_cfg["frame_layer"], "color": 8},
        )
    all_boxes = [pl.world_bbox for pl in (pl_3d, pl_3c, pl_3b, pl_3a)]
    sx0 = min(b[0] for b in all_boxes) - 2000.0
    sy0 = min(b[1] for b in all_boxes) - 2000.0
    sx1 = max(b[2] for b in all_boxes) + 2000.0
    sy1 = max(b[3] for b in all_boxes) + 2000.0
    msp.add_lwpolyline(
        [(sx0, sy0), (sx1, sy0), (sx1, sy1), (sx0, sy1)],
        close=True,
        dxfattribs={"layer": ly_cfg["frame_layer"], "color": 7},
    )

    records: list[dict[str, Any]] = []
    registry_parts: list[dict[str, Any]] = []
    dim_counts = collections.Counter()
    station_origins: dict[str, list[float]] = {}

    def _add_fab_poly(
        poly: Sequence[tuple[float, float]],
        part_code: str,
        panel: str,
        thk_tag: str,
        thk_mm: float,
        role: str,
        src_handle: str,
        src_layer: str,
        material_face: str = "MOULDED_OUTER",
        open_gaps: list[str] | None = None,
    ) -> Any:
        col = int(ly_cfg["thk_colors"].get(thk_tag, 4))
        ent = msp.add_lwpolyline(poly, close=True, dxfattribs={"layer": ly_cfg["fab_layer"], "color": col})
        fp = compute_geometry_fingerprint(ent)
        matched_gaps = {
            gid
            for gid, _, pats in gap_patterns
            if any(fnmatch.fnmatchcase(part_code, pat) for pat in pats)
        }
        merged_gaps = sorted(set(open_gaps or ()) | matched_gaps)
        gclasses = sorted({gap_class_by_id.get(g, "QUARANTINABLE_GAP") for g in merged_gaps})
        on_hold = len(merged_gaps) > 0
        auth_status = "REVIEW_WITH_GAPS" if on_hold else "PASS_WITH_SCOPE"
        rel_qty = 0 if on_hold else 2
        rec = {
            "part_code": part_code,
            "panel": panel,
            "layer": ly_cfg["fab_layer"],
            "role": role,
            "material_face": material_face,
            "thickness_tag": thk_tag,
            "thickness_mm": float(thk_mm),
            "x1_qty": 1,
            "x2_qty": 1,
            "releasable_qty": rel_qty,
            "fabrication_hold": on_hold,
            "handle": str(ent.dxf.handle),
            "dwg_handle": "",
            "geometry_fingerprint": fp,
            "source_file": source_file_label,
            "source_handle": src_handle,
            "source_layer": src_layer,
            "authority_status": auth_status,
            "gap_class": gclasses[0] if gclasses else "NONE",
            "open_gaps": merged_gaps,
        }
        records.append(rec)
        registry_parts.append({
            "part_code": part_code,
            "panel": panel,
            "layer": ly_cfg["fab_layer"],
            "material_face": material_face,
            "thickness_tag": thk_tag,
            "thickness_mm": float(thk_mm),
            "x1_qty": 1,
            "x2_qty": 1,
            "releasable_qty": rel_qty,
            "fabrication_hold": on_hold,
            "handle": str(ent.dxf.handle),
            "dwg_handle": "",
            "geometry_fingerprint": fp,
            "authority_status": auth_status,
            "gap_class": rec["gap_class"],
            "open_gaps": merged_gaps,
            "role": role,
        })
        return ent

    def _dim_h(p1: tuple[float, float], p2: tuple[float, float], base: tuple[float, float], panel: str) -> None:
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 20.0 or abs(p2[0] - p1[0]) < 1.0:
            return
        add_uniform_linear_dim(msp, p1, p2, base, angle=0.0, dimstyle=ly_cfg["dimstyle"], layer=ly_cfg["dim_layer"])
        dim_counts[panel] += 1

    def _dim_v(p1: tuple[float, float], p2: tuple[float, float], base: tuple[float, float], panel: str) -> None:
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 20.0 or abs(p2[1] - p1[1]) < 1.0:
            return
        add_uniform_linear_dim(msp, p1, p2, base, angle=90.0, dimstyle=ly_cfg["dimstyle"], layer=ly_cfg["dim_layer"])
        dim_counts[panel] += 1

    # Emit 3D_SUMMARY_AND_WITNESS
    dx3d, dy3d = pl_3d.offset_xy
    msp.add_text(
        f"{vessel_id} 1:1 FULL-SHIP BLIND REVIEW ({len(station_list)} STATIONS)",
        dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 320.0, "style": ly_cfg["text_style"], "insert": (dx3d + 500.0, dy3d + z3d_h - 900.0)},
    )
    msp.add_text(
        "STATUS: REVIEW_ONLY | PARTIAL_WITH_OPEN_GAPS | MARINE=NOT_ADMITTED | CNC=HOLD",
        dxfattribs={"layer": ly_cfg["text_layer"], "color": 30, "height": 220.0, "style": ly_cfg["text_style"], "insert": (dx3d + 500.0, dy3d + z3d_h - 1500.0)},
    )
    for wi, witem in enumerate(witness_items_cfg):
        wx0 = dx3d + 600.0 + wi * 8500.0
        wy0 = dy3d + 1200.0
        wpoly = [(wx0, wy0), (wx0 + 5200.0, wy0), (wx0 + 5200.0, wy0 + 2200.0), (wx0, wy0 + 2200.0)]
        went = msp.add_lwpolyline(wpoly, close=True, dxfattribs={"layer": ly_cfg["witness_layer"], "color": 30})
        wcode = str(witem["item_id"])
        wgap = str(witem["open_gap_id"])
        wlbl = str(witem.get("label") or wgap)
        gclass = gap_class_by_id.get(wgap, "QUARANTINABLE_GAP")
        msp.add_text(
            f"{wcode}: {wlbl} (X1=X2=0)",
            dxfattribs={"layer": ly_cfg["text_layer"], "color": 30, "height": 110.0, "style": ly_cfg["text_style"], "insert": (wx0 + 100.0, wy0 + 2600.0)},
        )
        wfp = compute_geometry_fingerprint(went)
        records.append({
            "part_code": wcode,
            "panel": "3D_SUMMARY_AND_WITNESS",
            "layer": ly_cfg["witness_layer"],
            "role": "SOURCE_WITNESS",
            "material_face": "UNKNOWN",
            "thickness_tag": "WITNESS",
            "thickness_mm": 0.0,
            "x1_qty": 0,
            "x2_qty": 0,
            "releasable_qty": 0,
            "fabrication_hold": True,
            "handle": str(went.dxf.handle),
            "dwg_handle": "",
            "geometry_fingerprint": wfp,
            "source_file": "NONE",
            "source_handle": "NONE",
            "source_layer": "NONE",
            "authority_status": "REVIEW_WITNESS",
            "gap_class": gclass,
            "open_gaps": [wgap],
        })
        registry_parts.append({
            "part_code": wcode,
            "panel": "3D_SUMMARY_AND_WITNESS",
            "layer": ly_cfg["witness_layer"],
            "material_face": "UNKNOWN",
            "thickness_tag": "WITNESS",
            "thickness_mm": 0.0,
            "x1_qty": 0,
            "x2_qty": 0,
            "releasable_qty": 0,
            "fabrication_hold": True,
            "handle": str(went.dxf.handle),
            "dwg_handle": "",
            "geometry_fingerprint": wfp,
            "authority_status": "REVIEW_WITNESS",
            "gap_class": gclass,
            "open_gaps": [wgap],
            "role": "SOURCE_WITNESS",
        })

    # Row 2 in 3D: Uniform-scale non-fab source witness previews copied directly from source_doc
    for pi, wp in enumerate(witness_previews):
        bx0 = dx3d + 600.0 + pi * 8500.0
        by0 = dy3d + 5400.0
        bw, bh_w = 7200.0, 4200.0
        msp.add_lwpolyline(
            [(bx0, by0), (bx0 + bw, by0), (bx0 + bw, by0 + bh_w), (bx0, by0 + bh_w)],
            close=True,
            dxfattribs={"layer": ly_cfg["witness_layer"], "color": 30},
        )
        msp.add_text(
            f"SRC WITNESS {wp['layer']} ({len(wp['polys'])}/{wp['total_count']} LWPOLY, X1=X2=0)",
            dxfattribs={"layer": ly_cfg["text_layer"], "color": 30, "height": 110.0, "style": ly_cfg["text_style"], "insert": (bx0 + 60.0, by0 + bh_w + 300.0)},
        )
        all_pts = [pt for poly in wp["polys"] for pt in poly]
        px0 = min(p[0] for p in all_pts)
        py0 = min(p[1] for p in all_pts)
        px1 = max(p[0] for p in all_pts)
        py1 = max(p[1] for p in all_pts)
        sc_w = min((bw - 400.0) / max(1.0, px1 - px0), (bh_w - 400.0) / max(1.0, py1 - py0))
        ox_p = bx0 + 0.5 * (bw - (px1 - px0) * sc_w)
        oy_p = by0 + 0.5 * (bh_w - (py1 - py0) * sc_w)
        for poly in wp["polys"]:
            mapped = [(ox_p + (x - px0) * sc_w, oy_p + (y - py0) * sc_w) for x, y in poly]
            msp.add_lwpolyline(mapped, close=False, dxfattribs={"layer": ly_cfg["witness_layer"], "color": 30})

    # Emit 3C_BULKHEADS (ALL DIMs snapped cleanly to exact top/bottom bulkhead vertices!)
    dx3c, dy3c = pl_3c.offset_xy
    msp.add_text(
        "3C TRANSVERSE WATERTIGHT & PARTIAL BULKHEADS (1:1 SECTION CUTS)",
        dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 260.0, "style": ly_cfg["text_style"], "insert": (dx3c + 500.0, dy3c + z3c_h - 700.0)},
    )
    for bitem in bh_items:
        cfg = bitem["cfg"]
        plate = bitem["plate"]
        ox, oy = bitem["offset"]
        tx, ty = dx3c + ox, dy3c + oy
        world_poly = [(tx + px, ty + py) for px, py in plate["polygon"]]
        if not _is_simple_valid_poly(world_poly):
            continue
        st_idx = int(cfg["station_index"])
        is_partial = cfg.get("inner_x_mm") is not None or str(cfg.get("bulkhead_kind", "")).upper().startswith("PARTIAL")
        _add_fab_poly(
            world_poly,
            part_code=str(cfg["code"]),
            panel="3C_BULKHEADS",
            thk_tag=str(cfg.get("thk_tag", "s8")),
            thk_mm=float(cfg.get("thk_mm", 8.0)),
            role="PARTIAL_BULKHEAD_1TO1" if is_partial else "TRANSVERSE_BULKHEAD_1TO1",
            src_handle=(source_handles or {}).get(st_idx, ""),
            src_layer=f"FR_{st_idx}",
            material_face="MOULDED_OUTER",
        )
        for sp0, sp1 in plate["stiffener_lines"]:
            msp.add_lwpolyline([(tx + sp0[0], ty + sp0[1]), (tx + sp1[0], ty + sp1[1])], close=False, dxfattribs={"layer": ly_cfg["datum_layer"], "color": 8, "linetype": "DASHED2"})
        bx0, by0, bx1, by1 = plate["bbox"]
        y_top_w = max(p[1] for p in world_poly)
        top_verts = [p for p in world_poly if abs(p[1] - y_top_w) <= 1.0]
        p_tl = min(top_verts, key=lambda p: p[0])
        p_tr = max(top_verts, key=lambda p: p[0])
        p_bot = min(world_poly, key=lambda p: (p[1], abs(p[0] - tx)))
        msp.add_text(
            f"{cfg['code']} FR_{st_idx}",
            dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 180.0, "style": ly_cfg["text_style"], "insert": (tx + bx0, y_top_w + 1450.0)},
        )
        _dim_h(p_tl, p_tr, (0.5 * (p_tl[0] + p_tr[0]), y_top_w + 650.0), "3C_BULKHEADS")
        _dim_v(p_bot, p_tr, (tx + bx1 + 850.0, 0.5 * (p_bot[1] + p_tr[1])), "3C_BULKHEADS")

    # Emit 3B_LONGITUDINAL (ALL DIMs snapped cleanly to exact aft/fwd strip polygon vertices!)
    dx3b, dy3b = pl_3b.offset_xy
    msp.add_text(
        "3B LONGITUDINAL GIRDERS (CD) & SIDE STRINGERS (SM) - 1:1 HULL INTERSECTION",
        dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 280.0, "style": ly_cfg["text_style"], "insert": (dx3b + 500.0, dy3b + z3b_h - 700.0)},
    )
    for item in all_strips:
        cfg = item["cfg"]
        run = item["run"]
        ox, oy = item["local_origin"]
        tx, ty = dx3b + ox, dy3b + oy
        wpoly = [(tx + px, ty + py) for px, py in run["polygon"]]
        if not _is_simple_valid_poly(wpoly):
            continue
        pcode = f"{cfg['code']}{item['suffix']}"
        _add_fab_poly(
            wpoly,
            part_code=pcode,
            panel="3B_LONGITUDINAL",
            thk_tag=str(cfg.get("thk_tag", "s8")),
            thk_mm=float(cfg.get("thk_mm", 8.0)),
            role="LONGITUDINAL_GIRDER_1TO1" if item["kind"] == "CD" else "SIDE_STRINGER_1TO1",
            src_handle="",
            src_layer="HULL_LOFT_INTERPOLATED",
            material_face="WEB_CENTERLINE",
        )
        bx0, by0, bx1, by1 = run["bbox"]
        msp.add_text(
            f"{pcode} ST{run['station_start']}-{run['station_end']} L={int(round(run['length_mm']))}",
            dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 180.0, "style": ly_cfg["text_style"], "insert": (tx + bx0, ty + by1 + 420.0)},
        )
        # Station axis ticks cleanly spaced below bottom edge
        ticks = [st_i for st_i in run["station_ticks"] if st_i % 20 == 0 or st_i in (run["station_start"], run["station_end"])]
        last_tick_x = -1e18
        for st_i in ticks:
            sx = tx + st_i * pitch_mm
            msp.add_lwpolyline([(sx, ty + by0 - 150.0), (sx, ty + by1 + 150.0)], close=False, dxfattribs={"layer": ly_cfg["datum_layer"], "color": 8, "linetype": "CENTER2"})
            if sx - last_tick_x >= 1800.0:
                msp.add_text(f"S{st_i}", dxfattribs={"layer": ly_cfg["text_layer"], "color": 8, "height": 120.0, "style": ly_cfg["text_style"], "insert": (sx + 80.0, ty + by0 - 520.0)})
                last_tick_x = sx
        n_half = len(wpoly) // 2
        p_bot_aft = wpoly[0]
        p_bot_fwd = wpoly[n_half - 1]
        p_top_fwd = wpoly[n_half]
        p_top_aft = wpoly[-1]
        _dim_h(p_bot_aft, p_bot_fwd, (0.5 * (p_bot_aft[0] + p_bot_fwd[0]), ty + by0 - 1750.0), "3B_LONGITUDINAL")
        _dim_v(p_bot_fwd, p_top_fwd, (tx + bx1 + 950.0, 0.5 * (p_bot_fwd[1] + p_top_fwd[1])), "3B_LONGITUDINAL")
        _dim_v(p_bot_aft, p_top_aft, (tx + bx0 - 950.0, 0.5 * (p_bot_aft[1] + p_top_aft[1])), "3B_LONGITUDINAL")

    # Emit 3A_FRAMES (1:1 structural sections across ALL loft stations)
    dx3a, dy3a = pl_3a.offset_xy
    msp.add_text(
        f"3A TRANSVERSE STATIONS FR_{station_list[0]}..FR_{station_list[-1]} (1:1 FABRICATION CONTOURS)",
        dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 320.0, "style": ly_cfg["text_style"], "insert": (dx3a + 500.0, dy3a + z3a_h - 800.0)},
    )
    if not dim_stations and station_list:
        picks = [station_list[0], station_list[len(station_list) // 8], station_list[len(station_list) // 2], station_list[(7 * len(station_list)) // 8], station_list[-1]]
        dim_stations = set(picks)

    for order_i, st_idx in enumerate(station_list):
        sec = loft.sections[st_idx]
        reg = _select_regime(st_idx, regimes)
        row = order_i // cols
        col = order_i % cols
        # Port-mirrored section fits inside [ox - half_b .. ox], top ~5600
        ox = dx3a + 6800.0 + col * cell_w
        oy = dy3a + 1400.0 + row * cell_h
        station_origins[str(st_idx)] = [round(ox, 3), round(oy, 3)]

        hull_port = [(-px, py) for px, py in sec.pts]
        src_h = (source_handles or {}).get(st_idx, "")
        src_lay = f"FR_{st_idx}"

        # Moulded hull line on open CURVES + CL/BL datums on CHUAN
        msp.add_lwpolyline([(ox + x, oy + y) for x, y in hull_port], close=False, dxfattribs={"layer": ly_cfg["open_layer"], "color": 1})
        msp.add_lwpolyline([(ox, oy + min(0.0, sec.y_min) - 200.0), (ox, oy + sec.y_max + 250.0)], close=False, dxfattribs={"layer": ly_cfg["datum_layer"], "color": 8, "linetype": "CENTER2"})
        msp.add_text(
            f"S{st_idx} ({reg['regime_id']})",
            dxfattribs={"layer": ly_cfg["text_layer"], "color": 7, "height": 180.0, "style": ly_cfg["text_style"], "insert": (ox - 6100.0, oy + sec.y_max + 950.0)},
        )

        thk_tag = str(reg.get("thk_tag", "s8"))
        thk_mm = float(reg.get("thk_mm", 8.0))
        raw_floor_mode = str(reg.get("floor_mode", "FLAT"))
        floor_h = float(reg.get("floor_height_mm", 500.0))
        eff_floor_mode = "HULL_PLUS_H" if (raw_floor_mode.upper() == "FLAT" and sec.y_min >= floor_h - 80.0) else raw_floor_mode
        deck_beam_d = float(reg.get("deck_beam_depth_mm", 180.0))
        deck_thk = float(reg.get("deck_plate_thk_mm", 12.0))
        side_depth = float(reg.get("side_depth_mm", 180.0))
        y_deck = sec.y_max
        y_sn_top = y_deck - deck_plate_thk_mm_eff(deck_thk, deck_beam_d)
        y_floor_ceil = y_sn_top - 120.0

        emitted_dn_polys: list[list[tuple[float, float]]] = []
        emitted_bm_poly: list[tuple[float, float]] | None = None
        emitted_fp_poly: list[tuple[float, float]] | None = None

        # Check forepeak / ultra-shallow stern end where total vertical span < min_split_h
        if y_sn_top - sec.y_min < float(reg.get("min_split_height_mm", 900.0)):
            top_clip = y_deck - deck_thk
            clipped = _clip_chain_y(hull_port, sec.y_min, top_clip)
            if len(clipped) >= 2:
                fp_poly_local = clipped + [(0.0, top_clip)]
                if abs(clipped[0][0]) > 1e-3:
                    fp_poly_local.append((0.0, clipped[0][1]))
                fp_world = [(ox + x, oy + y) for x, y in fp_poly_local]
                if _is_simple_valid_poly(fp_world):
                    _add_fab_poly(fp_world, f"FR_{st_idx:03d}-FP", "3A_FRAMES", thk_tag, thk_mm, "FOREPEAK_WEB_PLATE", src_h, src_lay, material_face="MOULDED_OUTER")
                    emitted_fp_poly = fp_world
            if st_idx in dim_stations and emitted_fp_poly is not None:
                p_tr = max([p for p in emitted_fp_poly if abs(p[1] - (oy + top_clip)) <= 1.0], key=lambda p: p[0])
                p_tl = min([p for p in emitted_fp_poly if abs(p[1] - (oy + top_clip)) <= 1.0], key=lambda p: p[0])
                p_br = min([p for p in emitted_fp_poly if abs(p[0] - p_tr[0]) <= 1.0], key=lambda p: p[1])
                _dim_h(p_tl, p_tr, (0.5 * (p_tl[0] + p_tr[0]), p_tr[1] + 420.0), "3A_FRAMES")
                _dim_v(p_br, p_tr, (p_tr[0] + 480.0, 0.5 * (p_br[1] + p_tr[1])), "3A_FRAMES")
            continue

        # Determine outer floor wall inside hull at floor top elevation
        target_wall = -abs(float(reg.get("inner_wall_x_mm", 4650.0)))
        sn1_wall = reg.get("sn1_inner_x_mm")
        target_floor_wall = -abs(float(sn1_wall)) if sn1_wall is not None else target_wall
        y_ref_fl = floor_h if eff_floor_mode == "FLAT" else (sec.y_min + floor_h)
        x_hull_at_fl = interp_x_at_y(hull_port, min(y_ref_fl, y_deck - 50.0))
        x_wall = max(target_floor_wall, x_hull_at_fl + 300.0) if x_hull_at_fl > target_floor_wall - 250.0 else target_floor_wall
        x_wall = min(x_wall, -400.0)

        girder_xs = [abs(float(gx)) for gx in reg.get("girder_x_mm", []) if abs(float(gx)) > 1.0 and abs(float(gx)) < abs(x_wall) - 120.0]
        excluded = [(-gx - 4.0, -gx + 4.0) for gx in girder_xs]
        bays = split_span_excluding_intervals(0.0, x_wall, excluded=excluded, min_len=60.0)

        for bi, (xb0, xb1) in enumerate(bays):
            bay_local = _emit_floor_bay(hull_port, xb0, xb1, eff_floor_mode, floor_h, y_floor_ceil)
            if bay_local is not None:
                bay_world = [(ox + x, oy + y) for x, y in bay_local]
                _add_fab_poly(
                    bay_world,
                    f"FR_{st_idx:03d}-DN-{bi+1}",
                    "3A_FRAMES",
                    thk_tag,
                    thk_mm,
                    "FLOOR_BAY_INTERRUPTED",
                    src_h,
                    src_lay,
                    material_face="MOULDED_OUTER",
                )
                emitted_dn_polys.append(bay_world)

        # Bilge bracket / lower SN1 + side frame SN / SN2
        y_fl_top_at_wall = floor_h if eff_floor_mode == "FLAT" else min(interp_y_at_x(hull_port, x_wall) + floor_h, y_floor_ceil)
        side_split_y = reg.get("side_split_y_mm")
        mh_top_y = y_fl_top_at_wall

        mh_emitted = False
        if abs(x_hull_at_fl - x_wall) >= 220.0 and y_fl_top_at_wall < y_sn_top - 300.0:
            try:
                use_split = float(side_split_y) if (side_split_y is not None and y_fl_top_at_wall + 180.0 < float(side_split_y) < y_sn_top - 220.0) else None
                mh_local = build_bilge_bracket_contour(
                    hull_port,
                    x_inner_wall=x_wall,
                    y_floor_top=y_fl_top_at_wall,
                    y_side_split=use_split,
                    side_depth=side_depth,
                    interior_hint=(0.0, 0.5 * (y_fl_top_at_wall + (use_split or y_fl_top_at_wall + 500.0))),
                    ensure_ccw=True,
                )
                mh_world = [(ox + x, oy + y) for x, y in mh_local]
                if _is_simple_valid_poly(mh_world):
                    pcode_mh = f"FR_{st_idx:03d}-SN1" if use_split is not None else f"FR_{st_idx:03d}-MH"
                    role_mh = "ER_OR_BOW_LOWER_KNEE" if use_split is not None else "BILGE_BRACKET_CONTOUR"
                    _add_fab_poly(mh_world, pcode_mh, "3A_FRAMES", thk_tag, thk_mm, role_mh, src_h, src_lay, material_face="MOULDED_OUTER")
                    mh_emitted = True
                    mh_top_y = max(y for _, y in mh_local)
            except Exception:
                mh_emitted = False

        # Side frame above MH / floor top, strictly stopping at y_sn_top (below BM + deck plate)
        y_sn_start = max(mh_top_y, y_fl_top_at_wall) if mh_emitted else max(sec.y_min, y_fl_top_at_wall)
        if side_split_y is not None and y_sn_start < float(side_split_y) < y_sn_top - 200.0 and not mh_emitted:
            y_sn_start = float(side_split_y)
        sn_leg = _clip_chain_y(hull_port, y_sn_start, y_sn_top)
        if len(sn_leg) >= 2:
            sn_local = _clean_side_frame_poly(sn_leg, side_depth=side_depth, x_clamp_max=x_wall if abs(x_wall) > 1500.0 else None)
            if sn_local is not None:
                sn_world = [(ox + x, oy + y) for x, y in sn_local]
                if _is_simple_valid_poly(sn_world):
                    pcode_sn = f"FR_{st_idx:03d}-SN2" if (side_split_y is not None and mh_emitted) else f"FR_{st_idx:03d}-SN"
                    _add_fab_poly(sn_world, pcode_sn, "3A_FRAMES", thk_tag, thk_mm, "SIDE_FRAME_CONTOUR", src_h, src_lay, material_face="MOULDED_OUTER")

        # Deck beam BM (wing beam outside inner wall, stopping cleanly inside hull)
        x_bm_out = interp_x_at_y(hull_port, y_sn_top) + side_depth
        x_bm_in = min(0.0, x_wall) if abs(x_wall - x_bm_out) >= 350.0 else 0.0
        if x_bm_in - x_bm_out >= 300.0:
            y_bm_top = y_deck - deck_thk
            bm_local = [(x_bm_out, y_sn_top), (x_bm_in, y_sn_top), (x_bm_in, y_bm_top), (x_bm_out, y_bm_top)]
            bm_world = [(ox + x, oy + y) for x, y in bm_local]
            if _is_simple_valid_poly(bm_world):
                _add_fab_poly(bm_world, f"FR_{st_idx:03d}-BM", "3A_FRAMES", thk_tag, thk_mm, "DECK_BEAM_CONTOUR", src_h, src_lay, material_face="MOULDED_OUTER")
                emitted_bm_poly = bm_world

        if st_idx in dim_stations:
            # EVERY 3A DIM snaps directly to exact emitted fabrication vertices (dist = 0.0 mm)
            if emitted_dn_polys:
                dn0 = emitted_dn_polys[0]
                cl_max_x = max(p[0] for p in dn0)
                cl_pts = sorted([p for p in dn0 if abs(p[0] - cl_max_x) <= 1.0], key=lambda p: p[1])
                if len(cl_pts) >= 2:
                    _dim_v(cl_pts[0], cl_pts[-1], (cl_pts[0][0] + 550.0, 0.5 * (cl_pts[0][1] + cl_pts[-1][1])), "3A_FRAMES")
                dn_last = emitted_dn_polys[-1]
                out_min_x = min(p[0] for p in dn_last)
                p_dn_out = min([p for p in dn_last if abs(p[0] - out_min_x) <= 1.0], key=lambda p: p[1])
                p_dn_in = cl_pts[0] if cl_pts else max(dn0, key=lambda p: p[0])
                min_dn_y = min(p[1] for dp in emitted_dn_polys for p in dp)
                _dim_h(p_dn_out, p_dn_in, (0.5 * (p_dn_out[0] + p_dn_in[0]), min_dn_y - 620.0), "3A_FRAMES")
            if emitted_bm_poly is not None:
                # [0]=bot_out, [1]=bot_in, [2]=top_in, [3]=top_out
                _dim_v(emitted_bm_poly[1], emitted_bm_poly[2], (emitted_bm_poly[1][0] + 550.0, 0.5 * (emitted_bm_poly[1][1] + emitted_bm_poly[2][1])), "3A_FRAMES")
                _dim_h(emitted_bm_poly[3], emitted_bm_poly[2], (0.5 * (emitted_bm_poly[3][0] + emitted_bm_poly[2][0]), emitted_bm_poly[2][1] + 420.0), "3A_FRAMES")

    dxf_name = dxf_filename or f"{vessel_id.replace('.', '_')}_FULLSHIP_1TO1_BLIND.dxf"
    dxf_path = out_dir / dxf_name
    doc.saveas(dxf_path)

    source_map = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "profile_id": prof_id,
        "spec_sha256": spec["_meta"]["spec_sha256"],
        "answer_layers_opened": False,
        "zone_bboxes": packer.to_zone_bboxes(),
        "station_origins": station_origins,
        "dim_counts_by_zone": dict(dim_counts),
        "suon_parts": records,
    }
    part_registry = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "profile_id": prof_id,
        "spec_sha256": spec["_meta"]["spec_sha256"],
        "fabrication_part_count": sum(1 for r in registry_parts if r["layer"] != ly_cfg["witness_layer"]),
        "witness_item_count": sum(1 for r in registry_parts if r["layer"] == ly_cfg["witness_layer"]),
        "parts": registry_parts,
    }
    bom = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "release_state": "REVIEW_ONLY_PARTIAL_WITH_OPEN_GAPS",
        "marine_state": str(spec["governance"]["MARINE"]),
        "cnc_state": str(spec["governance"]["CNC"]),
        "holdout_state": str(spec["governance"]["HOLDOUT"]),
        "parts_on_hold_count": sum(1 for r in registry_parts if r.get("fabrication_hold")),
        "releasable_part_count": sum(1 for r in registry_parts if not r.get("fabrication_hold")),
        "rows": [
            {
                "part_code": r["part_code"],
                "panel": r["panel"],
                "layer": r["layer"],
                "material_face": r["material_face"],
                "thickness_tag": r["thickness_tag"],
                "thickness_mm": r["thickness_mm"],
                "X1": r["x1_qty"],
                "X2": r["x2_qty"],
                "total_qty": r["x1_qty"] + r["x2_qty"],
                "releasable_qty": r.get("releasable_qty", r["x1_qty"] + r["x2_qty"]),
                "fabrication_hold": bool(r.get("fabrication_hold", False)),
                "authority_status": r["authority_status"],
                "gap_class": r.get("gap_class", "NONE"),
                "open_gaps": list(r.get("open_gaps") or []),
            }
            for r in registry_parts
        ],
    }

    smap_path = out_dir / "SOURCE_MAP.json"
    reg_path = out_dir / "PART_REGISTRY.json"
    bom_path = out_dir / "BOM.json"
    smap_path.write_text(json.dumps(source_map, indent=2, ensure_ascii=False), encoding="utf-8")
    reg_path.write_text(json.dumps(part_registry, indent=2, ensure_ascii=False), encoding="utf-8")
    bom_path.write_text(json.dumps(bom, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "dxf_path": dxf_path,
        "source_map_path": smap_path,
        "part_registry_path": reg_path,
        "bom_path": bom_path,
        "zone_bboxes": packer.to_zone_bboxes(),
        "dim_counts_by_zone": dict(dim_counts),
        "fabrication_part_count": part_registry["fabrication_part_count"],
        "witness_item_count": part_registry["witness_item_count"],
    }


def deck_plate_thk_mm_eff(deck_thk: float, deck_beam_d: float) -> float:
    return float(deck_thk) + float(deck_beam_d)

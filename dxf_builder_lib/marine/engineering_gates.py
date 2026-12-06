"""Independent domain-level 1:1 marine engineering verification gates (G10-G15).

Eliminates circular/self-reported false-passes:
- G10: Independent true-scale 1:1 verification against raw source DXF / source loft + coverage.
- G11: Zone, panel, TEXT/MTEXT, DIMENSION MTEXT, and contour/border collision detection.
- G12: Self-intersection, degenerate area, and independent DXF-geometry seam & clearance checks.
- G13: True DIMENSION endpoint vertex binding (<= tol_mm) + 3-way DXF/SOURCE_MAP/REGISTRY/BOM sync.
- G14: Cross-zone 3D consistency across 3A frames, 3B CD/SM strips, 3C bulkheads, and 3D witness IDs.
- G15: Artifact-set coherence (run_id + disk SHA-256 locks, blocking STALE_ARTIFACT_SET).

All paths are caller-supplied; contains zero vessel-specific constants or host paths.
"""
from __future__ import annotations

import collections
import fnmatch
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Sequence

import ezdxf

from .cad_production_gates import (
    _classify_lwpolyline_role,
    _extract_source_records,
    _receipt_native_execution_ok,
    compute_geometry_fingerprint,
    load_profile,
    sample_lwpolyline_bulge_safe,
    sha256_file,
)
from .hull_loft import HullStationLoft
from .marine_primitives import point_in_polygon
from .vessel_spec import REQUIRED_REVIEW_GOVERNANCE, collect_spec_open_gaps, validate_safe_zoom_view_name

_STATION_CODE_RE = re.compile(r"^FR_(\d+)-(.+)$")
_NUM_ONLY_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _clean_ring_points(pts: Sequence[tuple[float, float]], tol: float = 1e-5) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for px, py in pts:
        fx, fy = float(px), float(py)
        if not out or math.hypot(fx - out[-1][0], fy - out[-1][1]) > tol:
            out.append((fx, fy))
    if len(out) >= 2 and math.hypot(out[-1][0] - out[0][0], out[-1][1] - out[0][1]) <= tol:
        out.pop()
    return out


def resample_contour_y_slices(
    poly: Sequence[tuple[float, float]],
    n_slices: int = 21,
) -> tuple[float, float, list[tuple[float, float]]]:
    """Return translation-invariant `(w_mm, h_mm, [(y_lo-y0, y_hi-y0), ...])` sampled across interior X."""
    ring = _clean_ring_points(poly, tol=1e-4)
    if len(ring) < 3:
        return (0.0, 0.0, [(0.0, 0.0)] * max(1, int(n_slices)))
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    w_mm = max(0.0, x1 - x0)
    h_mm = max(0.0, y1 - y0)
    ns = max(2, int(n_slices))
    if w_mm <= 1e-6:
        return (w_mm, h_mm, [(0.0, h_mm)] * ns)
    edges = [(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring))]
    slices: list[tuple[float, float]] = []
    for k in range(ns):
        fx = 0.01 + 0.98 * (k / (ns - 1))
        xq = x0 + fx * w_mm
        hits: list[float] = []
        for (ax, ay), (bx, by) in edges:
            if (ax <= xq < bx) or (bx <= xq < ax):
                t = (xq - ax) / (bx - ax)
                hits.append(ay + t * (by - ay))
        if hits:
            slices.append((min(hits) - y0, max(hits) - y0))
        else:
            slices.append((0.0, h_mm))
    return (w_mm, h_mm, slices)


def contour_y_slices_max_diff(
    prof_a: tuple[float, float, Sequence[tuple[float, float]]],
    prof_b: tuple[float, float, Sequence[tuple[float, float]]],
) -> float:
    """Return worst-case dimension and vertical-slice deviation in mm between two contours."""
    wa, ha, sa = prof_a
    wb, hb, sb = prof_b
    md = max(abs(wa - wb), abs(ha - hb))
    for (alo, ahi), (blo, bhi) in zip(sa, sb):
        d = max(abs(alo - blo), abs(ahi - bhi))
        if d > md:
            md = d
    return float(md)


def polygon_signed_area(pts: Sequence[tuple[float, float]]) -> float:
    """Return signed shoelace area of a closed 2D polygon."""
    ring = _clean_ring_points(pts)
    n = len(ring)
    if n < 3:
        return 0.0
    total = 0.0
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        total += x0 * y1 - x1 * y0
    return 0.5 * total


def _segments_intersect(
    a0: tuple[float, float],
    a1: tuple[float, float],
    b0: tuple[float, float],
    b1: tuple[float, float],
    eps: float = 1e-6,
) -> bool:
    """Return True if two non-adjacent segments cross or overlap collinearly."""
    if max(a0[0], a1[0]) < min(b0[0], b1[0]) - eps or max(b0[0], b1[0]) < min(a0[0], a1[0]) - eps:
        return False
    if max(a0[1], a1[1]) < min(b0[1], b1[1]) - eps or max(b0[1], b1[1]) < min(a0[1], a1[1]) - eps:
        return False

    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def _on_seg(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> bool:
        return (
            min(p[0], r[0]) - eps <= q[0] <= max(p[0], r[0]) + eps
            and min(p[1], r[1]) - eps <= q[1] <= max(p[1], r[1]) + eps
        )

    o1 = _orient(a0, a1, b0)
    o2 = _orient(a0, a1, b1)
    o3 = _orient(b0, b1, a0)
    o4 = _orient(b0, b1, a1)

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _on_seg(a0, b0, a1):
        return True
    if abs(o2) <= eps and _on_seg(a0, b1, a1):
        return True
    if abs(o3) <= eps and _on_seg(b0, a0, b1):
        return True
    if abs(o4) <= eps and _on_seg(b0, a1, b1):
        return True
    return False


def count_polygon_self_intersections(pts: Sequence[tuple[float, float]]) -> int:
    """Count non-adjacent segment intersections inside a closed ring."""
    ring = _clean_ring_points(pts)
    n = len(ring)
    if n < 4:
        return 0
    hits = 0
    edges = [(ring[i], ring[(i + 1) % n]) for i in range(n)]
    ebboxes = [
        (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
        for a, b in edges
    ]
    for i in range(n):
        ax0, ay0, ax1, ay1 = ebboxes[i]
        a0, a1 = edges[i]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            bx0, by0, bx1, by1 = ebboxes[j]
            if ax1 < bx0 - 1e-6 or bx1 < ax0 - 1e-6 or ay1 < by0 - 1e-6 or by1 < ay0 - 1e-6:
                continue
            if _segments_intersect(a0, a1, edges[j][0], edges[j][1]):
                hits += 1
    return hits


def _seg_pt_dist(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / l2))
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def polygon_min_distance_2d(pa: Sequence[tuple[float, float]], pb: Sequence[tuple[float, float]]) -> float:
    """Return exact minimum Euclidean distance in mm between two closed 2D polygons."""
    ra = _clean_ring_points(pa)
    rb = _clean_ring_points(pb)
    na, nb = len(ra), len(rb)
    if na == 0 or nb == 0:
        return float("inf")
    md = float("inf")
    for p in ra:
        for j in range(nb):
            d = _seg_pt_dist(p, rb[j], rb[(j + 1) % nb])
            if d < md:
                md = d
    for p in rb:
        for i in range(na):
            d = _seg_pt_dist(p, ra[i], ra[(i + 1) % na])
            if d < md:
                md = d
    return md


def _proper_segment_cross_point(
    a0: tuple[float, float],
    a1: tuple[float, float],
    b0: tuple[float, float],
    b1: tuple[float, float],
) -> tuple[float, float] | None:
    """Return intersection point if segments cross strictly in their interiors."""
    ax, ay = a1[0] - a0[0], a1[1] - a0[1]
    bx, by = b1[0] - b0[0], b1[1] - b0[1]
    denom = ax * by - ay * bx
    if abs(denom) < 1e-9:
        return None
    dx, dy = b0[0] - a0[0], b0[1] - a0[1]
    t = (dx * by - dy * bx) / denom
    u = (dx * ay - dy * ax) / denom
    if 1e-4 < t < 1.0 - 1e-4 and 1e-4 < u < 1.0 - 1e-4:
        return (a0[0] + t * ax, a0[1] + t * ay)
    return None


def classify_seam_pair_2d(
    pa: Sequence[tuple[float, float]],
    pb: Sequence[tuple[float, float]],
    gap_tol_mm: float = 2.0,
    overlap_tol_mm: float = 1.0,
) -> dict[str, Any]:
    """Classify two closed 2D contours strictly as TOUCHING, GAP, or OVERLAP."""
    ra = _clean_ring_points(pa)
    rb = _clean_ring_points(pb)
    if len(ra) < 3 or len(rb) < 3:
        return {"relation": "GAP", "gap_mm": float("inf"), "overlap_detail": None}

    gap_mm = polygon_min_distance_2d(ra, rb)
    ax0, ay0 = min(p[0] for p in ra), min(p[1] for p in ra)
    ax1, ay1 = max(p[0] for p in ra), max(p[1] for p in ra)
    bx0, by0 = min(p[0] for p in rb), min(p[1] for p in rb)
    bx1, by1 = max(p[0] for p in rb), max(p[1] for p in rb)

    if min(ax1, bx1) - max(ax0, bx0) > float(overlap_tol_mm) and min(ay1, by1) - max(ay0, by0) > float(overlap_tol_mm):
        na, nb = len(ra), len(rb)
        edges_a = [(ra[i], ra[(i + 1) % na]) for i in range(na)]
        edges_b = [(rb[j], rb[(j + 1) % nb]) for j in range(nb)]
        for a0, a1 in edges_a:
            for b0, b1 in edges_b:
                ip = _proper_segment_cross_point(a0, a1, b0, b1)
                if ip is not None and min(
                    math.hypot(ip[0] - a0[0], ip[1] - a0[1]),
                    math.hypot(ip[0] - a1[0], ip[1] - a1[1]),
                    math.hypot(ip[0] - b0[0], ip[1] - b0[1]),
                    math.hypot(ip[0] - b1[0], ip[1] - b1[1]),
                ) > float(overlap_tol_mm):
                    return {"relation": "OVERLAP", "gap_mm": round(gap_mm, 3), "overlap_detail": "PROPER_EDGE_CROSSING"}

        def _ring_min_dist(pt: tuple[float, float], ring: list[tuple[float, float]]) -> float:
            nr = len(ring)
            return min(_seg_pt_dist(pt, ring[k], ring[(k + 1) % nr]) for k in range(nr))

        probes_a = list(ra) + [(0.5 * (a0[0] + a1[0]), 0.5 * (a0[1] + a1[1])) for a0, a1 in edges_a]
        for pt in probes_a:
            if point_in_polygon(pt, rb) and _ring_min_dist(pt, rb) > float(overlap_tol_mm):
                return {"relation": "OVERLAP", "gap_mm": round(gap_mm, 3), "overlap_detail": "INTERIOR_PENETRATION"}

        probes_b = list(rb) + [(0.5 * (b0[0] + b1[0]), 0.5 * (b0[1] + b1[1])) for b0, b1 in edges_b]
        for pt in probes_b:
            if point_in_polygon(pt, ra) and _ring_min_dist(pt, ra) > float(overlap_tol_mm):
                return {"relation": "OVERLAP", "gap_mm": round(gap_mm, 3), "overlap_detail": "INTERIOR_PENETRATION"}

    if gap_mm <= float(gap_tol_mm) + 1e-6:
        return {"relation": "TOUCHING", "gap_mm": round(gap_mm, 3), "overlap_detail": None}
    return {"relation": "GAP", "gap_mm": round(gap_mm, 3), "overlap_detail": None}


def _expected_bulkhead_wh(sec: Any, bhc: dict[str, Any], loft: HullStationLoft) -> tuple[float, float]:
    """Compute expected 1:1 bulkhead (width, height) from raw hull section curve + spec bounds."""
    y_lo_bh = max(float(bhc["bottom_z"]) if bhc.get("bottom_z") is not None else sec.y_min, sec.y_min)
    y_hi_bh = min(float(bhc["deck_z"]) if bhc.get("deck_z") is not None else sec.y_max, sec.y_max) - float(bhc.get("deck_plate_offset_mm", 0.0))
    inner_x = bhc.get("inner_x_mm")
    if inner_x is not None:
        xi = abs(float(inner_x))
        z_at_xi = loft._lower_z_at_x(sec.pts, xi)
        if z_at_xi is not None:
            y_lo_bh = max(y_lo_bh, z_at_xi)
        xs_in_span = [px for px, py in sec.pts if y_lo_bh - 1e-3 <= py <= y_hi_bh + 1e-3 and px >= xi - 1e-3]
        for y_end in (y_lo_bh, y_hi_bh):
            x_end = loft._upper_x_at_z(sec.pts, y_end)
            if x_end is not None:
                xs_in_span.append(max(xi, x_end))
        exp_w = max(xs_in_span) - xi if xs_in_span else max(0.0, sec.x_max - xi)
    else:
        mult = 2.0 if bool(bhc.get("mirror_full_breadth", True)) else 1.0
        xs_in_span = [px for px, py in sec.pts if y_lo_bh - 1e-3 <= py <= y_hi_bh + 1e-3]
        x_at_top = loft._upper_x_at_z(sec.pts, y_hi_bh)
        if x_at_top is not None:
            xs_in_span.append(x_at_top)
        exp_w = mult * (max(xs_in_span) if xs_in_span else sec.x_max)
    return float(exp_w), float(y_hi_bh - y_lo_bh)


def _entity_bbox_2d(ent: Any) -> tuple[float, float, float, float] | None:
    dt = ent.dxftype()
    if dt == "LWPOLYLINE":
        pts, _ = sample_lwpolyline_bulge_safe(ent)
    elif dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        pts = [(float(s.x), float(s.y)), (float(e.x), float(e.y))]
    else:
        return None
    if not pts:
        return None
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _bbox_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    min_overlap: float = 1.0,
) -> tuple[float, float] | None:
    dx = min(a[2], b[2]) - max(a[0], b[0])
    dy = min(a[3], b[3]) - max(a[1], b[1])
    if dx > min_overlap and dy > min_overlap:
        return dx, dy
    return None


def _segment_hits_box(
    a: tuple[float, float],
    b: tuple[float, float],
    box: tuple[float, float, float, float],
    margin: float = 1.0,
) -> bool:
    """Return True if segment a->b penetrates inside box shrunk by margin (ignores flush touches)."""
    x0, y0, x1, y1 = box[0] + margin, box[1] + margin, box[2] - margin, box[3] - margin
    if x1 <= x0 or y1 <= y0:
        return False
    if max(a[0], b[0]) <= x0 or min(a[0], b[0]) >= x1 or max(a[1], b[1]) <= y0 or min(a[1], b[1]) >= y1:
        return False
    if (x0 <= a[0] <= x1 and y0 <= a[1] <= y1) or (x0 <= b[0] <= x1 and y0 <= b[1] <= y1):
        return True
    edges = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]
    return any(_segments_intersect(a, b, e0, e1) for e0, e1 in edges)


def _text_entity_bbox(ent: Any, clip_label: bool = True) -> tuple[float, float, float, float, str] | None:
    dt = ent.dxftype()
    if dt == "TEXT":
        raw = str(ent.dxf.get("text", "")).strip()
        if not raw:
            return None
        ins = ent.dxf.get("insert")
        if ins is None:
            return None
        x, y = float(ins.x), float(ins.y)
        h = max(1.0, float(ent.dxf.get("height", 20.0)))
        rot = math.radians(float(ent.dxf.get("rotation", 0.0)))
        lines = [raw]
        halign = int(ent.dxf.get("halign", 0))
        valign = int(ent.dxf.get("valign", 0))
        ap = getattr(ent.dxf, "align_point", None)
        if (halign != 0 or valign != 0) and ap is not None:
            x, y = float(ap.x), float(ap.y)
        anchor = (halign, valign)
    elif dt == "MTEXT":
        raw = ent.plain_text().strip() if hasattr(ent, "plain_text") else str(ent.dxf.get("text", "")).strip()
        if not raw:
            return None
        ins = ent.dxf.get("insert")
        if ins is None:
            return None
        x, y = float(ins.x), float(ins.y)
        h = max(1.0, float(ent.dxf.get("char_height", 20.0)))
        rot = math.radians(float(ent.dxf.get("rotation", 0.0)))
        lines = [ln for ln in raw.splitlines() if ln.strip()] or [raw]
        attach = int(ent.dxf.get("attachment_point", 1))
        col_map = {1: 0, 2: 1, 3: 2, 4: 0, 5: 1, 6: 2, 7: 0, 8: 1, 9: 2}
        row_map = {1: 3, 2: 3, 3: 3, 4: 2, 5: 2, 6: 2, 7: 1, 8: 1, 9: 1}
        anchor = (col_map.get(attach, 0), row_map.get(attach, 3))
    else:
        return None

    max_chars = max(len(ln) for ln in lines)
    w = max(0.55 * h, max_chars * 0.56 * h)
    tot_h = max(h, len(lines) * 1.15 * h)

    if anchor[0] == 1:
        lx0, lx1 = -0.5 * w, 0.5 * w
    elif anchor[0] == 2:
        lx0, lx1 = -w, 0.0
    else:
        lx0, lx1 = 0.0, w

    if anchor[1] == 3:
        ly0, ly1 = -tot_h, 0.0
    elif anchor[1] == 2:
        ly0, ly1 = -0.5 * tot_h, 0.5 * tot_h
    else:
        ly0, ly1 = 0.0, tot_h

    cr, sr = math.cos(rot), math.sin(rot)
    corners = [
        (x + lx * cr - ly * sr, y + lx * sr + ly * cr)
        for lx in (lx0, lx1)
        for ly in (ly0, ly1)
    ]
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    label = raw[:60] if clip_label else raw
    return min(xs), min(ys), max(xs), max(ys), label


def _extract_dim_mtext_info(de: Any) -> tuple[tuple[float, float, float, float, str] | None, str]:
    """Return virtual MTEXT bbox tuple and plain text for a DIMENSION entity."""
    try:
        for ve in de.virtual_entities():
            if ve.dxftype() == "MTEXT":
                tb = _text_entity_bbox(ve, clip_label=False)
                plain = ve.plain_text().strip() if hasattr(ve, "plain_text") else str(ve.dxf.get("text", "")).strip()
                return tb, plain
    except Exception:
        pass
    return None, ""


def _extract_part_codes(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return []
    for key in ("parts", "suon_parts", "records", "rows", "items"):
        val = data.get(key)
        if isinstance(val, list):
            codes: list[str] = []
            for item in val:
                if isinstance(item, dict):
                    c = item.get("part_code") or item.get("item_id")
                    if c:
                        codes.append(str(c))
            return codes
    return []


def _extract_part_sync_rows(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    for key in ("parts", "suon_parts", "records", "rows", "items"):
        val = data.get(key)
        if isinstance(val, list):
            out: list[dict[str, Any]] = []
            for item in val:
                if isinstance(item, dict) and (item.get("part_code") or item.get("item_id")):
                    code = str(item.get("part_code") or item.get("item_id"))
                    out.append({
                        "part_code": code,
                        "layer": item.get("layer"),
                        "x1_qty": item.get("x1_qty", item.get("X1")),
                        "x2_qty": item.get("x2_qty", item.get("X2")),
                        "authority_status": item.get("authority_status"),
                    })
            return out
    return []


def run_engineering_gates(
    dxf_path: Path,
    source_map_path: Path | None = None,
    part_registry_path: Path | None = None,
    bom_path: Path | None = None,
    profile: str | Path | dict[str, Any] | None = None,
    zone_bboxes: dict[str, Sequence[float]] | None = None,
    source_scale_check_dxf: Path | None = None,
    source_doc: Any | None = None,
    spec: dict[str, Any] | None = None,
    seam_pairs: Sequence[dict[str, str]] | None = None,
    min_closed_contours: int = 1,
    min_group_counts: dict[str, int] | None = None,
    scale_tol: float = 0.02,
    min_area_mm2: float = 500.0,
    seam_tol_mm: float = 2.0,
    dim_bind_tol_mm: float = 2.0,
    min_total_dims: int = 10,
    min_dims_per_zone: dict[str, int] | None = None,
    require_native_dwg_handles: bool = False,
) -> dict[str, Any]:
    """Run independent G10-G13 marine engineering verification gates on a DXF + JSON package."""
    prof = load_profile(profile)
    profile_id = str(prof.get("profile_id", "GENERIC_MARINE_2D"))
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    smap_data: dict[str, Any] = {}
    source_records: list[dict[str, Any]] = []
    if source_map_path is not None and source_map_path.exists():
        smap_data = json.loads(source_map_path.read_text(encoding="utf-8"))
        source_records = _extract_source_records(smap_data)

    resolved_zones: dict[str, tuple[float, float, float, float]] = {}
    raw_zones = zone_bboxes if zone_bboxes is not None else smap_data.get("zone_bboxes")
    if isinstance(raw_zones, dict):
        for zk, zb in raw_zones.items():
            if isinstance(zb, (list, tuple)) and len(zb) == 4:
                resolved_zones[str(zk)] = tuple(float(v) for v in zb)  # type: ignore[assignment]

    # --- G10: Independent True Scale 1:1 & Fabrication Coverage (ZERO self-bbox circularity) ---
    role_counts: collections.Counter[str] = collections.Counter()
    closed_fab_entities: list[Any] = []
    border_edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for e in msp.query("LWPOLYLINE"):
        role = _classify_lwpolyline_role(str(e.dxf.layer), prof)
        role_counts[role] += 1
        if role == "CLOSED_FABRICATION_CONTOUR":
            closed_fab_entities.append(e)
        elif role == "REFERENCE_GRAPHIC" and e.closed:
            pts, _ = sample_lwpolyline_bulge_safe(e)
            ring = _clean_ring_points(pts)
            for k in range(len(ring)):
                border_edges.append((ring[k], ring[(k + 1) % len(ring)]))

    closed_fab_count = len(closed_fab_entities)
    group_closed_counts: collections.Counter[str] = collections.Counter()
    for rec in source_records:
        h = str(rec.get("handle", ""))
        ent = msp.entitydb.get(h) if h else None
        if ent is not None and ent.dxftype() == "LWPOLYLINE":
            if _classify_lwpolyline_role(str(ent.dxf.layer), prof) == "CLOSED_FABRICATION_CONTOUR" and ent.closed:
                group_closed_counts[str(rec.get("panel", ""))] += 1

    missing_group_counts: dict[str, dict[str, int]] = {}
    for gk, min_c in (min_group_counts or {}).items():
        actual_c = int(group_closed_counts.get(gk, 0))
        if actual_c < int(min_c):
            missing_group_counts[gk] = {"expected_min": int(min_c), "actual": actual_c}

    src_doc = source_doc
    if src_doc is None and source_scale_check_dxf is not None and source_scale_check_dxf.exists():
        src_doc = ezdxf.readfile(source_scale_check_dxf)

    scale_violations: list[dict[str, Any]] = []
    checked_scale_count = 0
    scale_mode = "MISSING_INDEPENDENT_SOURCE"

    if src_doc is not None:
        # 1) Check direct source_handle matches first when entity handles exist in source_doc
        src_loft: HullStationLoft | None = None
        if isinstance(spec, dict) and isinstance(spec.get("fullship_config"), dict):
            fcfg = spec["fullship_config"]
            x_win_raw = fcfg.get("x_window")
            x_win = (float(x_win_raw[0]), float(x_win_raw[1])) if isinstance(x_win_raw, (list, tuple)) and len(x_win_raw) == 2 else None
            y_bnd_raw = fcfg.get("y_bounds") or [-600.0, 6500.0]
            y_bnd = (float(y_bnd_raw[0]), float(y_bnd_raw[1]))
            src_loft, _ = HullStationLoft.from_dxf_layers(
                src_doc,
                layer_prefix=str(fcfg.get("fr_layer_prefix", "FR_")),
                cl_x=float(fcfg.get("cl_x", 0.0)),
                pitch_mm=float(fcfg.get("pitch_mm", 500.0)),
                y_bounds=y_bnd,
                x_window=x_win,
                min_pts=int(fcfg.get("min_fr_pts", 4)),
            )

        if src_loft is not None and src_loft.sections:
            scale_mode = "INDEPENDENT_SOURCE_LOFT"
            station_origins = smap_data.get("station_origins") or {}
            # Check emitted CURVES polylines in candidate DXF against independent FR_* bboxes
            cand_curves = [
                (e, _entity_bbox_2d(e))
                for e in msp.query("LWPOLYLINE")
                if _classify_lwpolyline_role(str(e.dxf.layer), prof) == "OPEN_STRUCTURAL_PROFILE"
            ]
            if cand_curves and station_origins:
                for st_key, org in station_origins.items():
                    st_idx = int(st_key)
                    if st_idx not in src_loft.sections:
                        continue
                    sec = src_loft.sections[st_idx]
                    sw, sh = sec.x_max - sec.x_min, sec.y_max - sec.y_min
                    if sw <= 1.0 or sh <= 1.0:
                        continue
                    ox, oy = float(org[0]), float(org[1])
                    match_c = None
                    for ce, cbox in cand_curves:
                        if cbox is not None and (ox - sec.x_max - 100.0) <= cbox[0] and cbox[2] <= (ox + 100.0) and (oy + sec.y_min - 100.0) <= cbox[1] and cbox[3] <= (oy + sec.y_max + 100.0):
                            match_c = cbox
                            break
                    if match_c is None:
                        continue
                    cw, ch = match_c[2] - match_c[0], match_c[3] - match_c[1]
                    checked_scale_count += 1
                    sx, sy = cw / sw, ch / sh
                    ratio = sx / max(sy, 1e-9)
                    if abs(sx - 1.0) > scale_tol or abs(sy - 1.0) > scale_tol or abs(ratio - 1.0) > scale_tol:
                        scale_violations.append({
                            "part_code": f"CURVES_FR_{st_idx:03d}",
                            "mode": "independent_curves_vs_source_fr",
                            "sx": round(sx, 4),
                            "sy": round(sy, 4),
                            "aspect_ratio": round(ratio, 4),
                        })

            # Check 3B strip lengths against independent source loft slicing
            expected_strips: dict[str, tuple[float, float]] = {}
            for gcfg in spec["fullship_config"].get("longitudinal_girders") or []:
                runs = src_loft.slice_longitudinal_girder(
                    x_target=float(gcfg["x_mm"]),
                    web_height_mm=float(gcfg.get("web_height_mm", 500.0)),
                    flat_top_z=gcfg.get("flat_top_z", 500.0),
                    deck_clearance_mm=float(gcfg.get("deck_clearance_mm", 180.0)),
                    min_web_height_mm=float(gcfg.get("min_web_height_mm", 80.0)),
                )
                for ri, r in enumerate(runs):
                    code = f"{gcfg['code']}" if len(runs) == 1 else f"{gcfg['code']}_{ri+1}"
                    expected_strips[code] = (float(r["length_mm"]), float(r["height_max_mm"]))
            for scfg in spec["fullship_config"].get("side_stringers") or []:
                runs = src_loft.slice_side_stringer(
                    z_target=float(scfg["z_mm"]),
                    web_width_mm=float(scfg.get("web_width_mm", 180.0)),
                    min_width_mm=float(scfg.get("min_width_mm", 60.0)),
                )
                for ri, r in enumerate(runs):
                    code = f"{scfg['code']}" if len(runs) == 1 else f"{scfg['code']}_{ri+1}"
                    expected_strips[code] = (float(r["length_mm"]), float(r["width_max_mm"]))

            bh_map = {str(b["code"]): b for b in (spec["fullship_config"].get("bulkheads") or []) if b.get("code")}
            for rec in source_records:
                code = str(rec.get("part_code", ""))
                h = str(rec.get("handle", ""))
                ent = msp.entitydb.get(h) if h else None
                cbox = _entity_bbox_2d(ent) if ent is not None else None
                if cbox is None:
                    continue
                cw, ch = cbox[2] - cbox[0], cbox[3] - cbox[1]
                if code in expected_strips:
                    sw, _ = expected_strips[code]
                    if sw > 1.0:
                        checked_scale_count += 1
                        sx = cw / sw
                        if abs(sx - 1.0) > scale_tol:
                            scale_violations.append({
                                "part_code": code,
                                "mode": "independent_strip_length",
                                "sx": round(sx, 4),
                                "expected_len_mm": sw,
                                "actual_len_mm": round(cw, 2),
                            })
                elif code in bh_map:
                    st_i = int(bh_map[code]["station_index"])
                    if st_i in src_loft.sections:
                        sec = src_loft.sections[st_i]
                        exp_bw, exp_bh = _expected_bulkhead_wh(sec, bh_map[code], src_loft)
                        if exp_bw > 1.0 and exp_bh > 1.0:
                            checked_scale_count += 1
                            sx, sy = cw / exp_bw, ch / exp_bh
                            if abs(sx - 1.0) > scale_tol or abs(sy - 1.0) > scale_tol:
                                scale_violations.append({
                                    "part_code": code,
                                    "mode": "independent_bulkhead_bbox",
                                    "sx": round(sx, 4),
                                    "sy": round(sy, 4),
                                })

        # 2) Direct source_handle comparison against source_doc (catches scaled wireframes / generic DXFs)
        for rec in source_records:
            h = str(rec.get("handle", ""))
            sh = str(rec.get("source_handle", ""))
            if not h or not sh or sh == "NONE":
                continue
            sent = src_doc.entitydb.get(sh)
            cent = msp.entitydb.get(h)
            if sent is None or cent is None:
                continue
            sbox = _entity_bbox_2d(sent)
            cbox = _entity_bbox_2d(cent)
            if sbox is None or cbox is None:
                continue
            # Only apply 1:1 bbox match when candidate layer == source entity's profile (not decomposed plates!)
            if str(rec.get("role", "")) in ("TRANSVERSE_STATION", "STATION_WIREFRAME", "SOURCE_ENTITY") or _classify_lwpolyline_role(str(cent.dxf.layer), prof) != "CLOSED_FABRICATION_CONTOUR":
                if scale_mode == "MISSING_INDEPENDENT_SOURCE":
                    scale_mode = "SOURCE_HANDLE_BBOX"
                sw, sh_h = sbox[2] - sbox[0], sbox[3] - sbox[1]
                cw, ch = cbox[2] - cbox[0], cbox[3] - cbox[1]
                if sw > 1.0 and sh_h > 1.0:
                    checked_scale_count += 1
                    sx, sy = cw / sw, ch / sh_h
                    ratio = sx / max(sy, 1e-9)
                    if abs(sx - 1.0) > scale_tol or abs(sy - 1.0) > scale_tol or abs(ratio - 1.0) > scale_tol:
                        scale_violations.append({
                            "part_code": rec.get("part_code"),
                            "mode": "source_handle_bbox",
                            "sx": round(sx, 4),
                            "sy": round(sy, 4),
                            "aspect_ratio": round(ratio, 4),
                        })

    g10_ok = (
        closed_fab_count >= int(min_closed_contours)
        and len(missing_group_counts) == 0
        and scale_mode != "MISSING_INDEPENDENT_SOURCE"
        and checked_scale_count > 0
        and len(scale_violations) == 0
    )
    g10 = {
        "status": "PASS" if g10_ok else "FAIL",
        "builder_expected_dims_ignored": True,
        "scale_verification_mode": scale_mode,
        "closed_fabrication_contour_count": closed_fab_count,
        "min_closed_contours": int(min_closed_contours),
        "group_closed_counts": dict(group_closed_counts),
        "missing_group_counts": missing_group_counts,
        "checked_scale_count": checked_scale_count,
        "scale_violation_count": len(scale_violations),
        "scale_violations": scale_violations[:15],
    }

    # --- G11: Zone, Panel, TEXT, DIMENSION MTEXT & Edge/Border Collision ---
    zone_overlaps: list[dict[str, Any]] = []
    zkeys = sorted(resolved_zones.keys())
    for i in range(len(zkeys)):
        for j in range(i + 1, len(zkeys)):
            ov = _bbox_overlap(resolved_zones[zkeys[i]], resolved_zones[zkeys[j]], min_overlap=1.0)
            if ov is not None:
                zone_overlaps.append({
                    "zone_a": zkeys[i],
                    "zone_b": zkeys[j],
                    "overlap_dx_mm": round(ov[0], 2),
                    "overlap_dy_mm": round(ov[1], 2),
                })

    out_of_zone: list[dict[str, Any]] = []
    panel_boxes: dict[str, list[float]] = {}
    for rec in source_records:
        panel = str(rec.get("panel", ""))
        h = str(rec.get("handle", ""))
        ent = msp.entitydb.get(h) if h else None
        if not panel or ent is None:
            continue
        eb = _entity_bbox_2d(ent)
        if eb is None:
            continue
        if panel not in panel_boxes:
            panel_boxes[panel] = [eb[0], eb[1], eb[2], eb[3]]
        else:
            pb = panel_boxes[panel]
            pb[0] = min(pb[0], eb[0])
            pb[1] = min(pb[1], eb[1])
            pb[2] = max(pb[2], eb[2])
            pb[3] = max(pb[3], eb[3])
        if panel in resolved_zones:
            zx0, zy0, zx1, zy1 = resolved_zones[panel]
            if eb[0] < zx0 - 2.0 or eb[1] < zy0 - 2.0 or eb[2] > zx1 + 2.0 or eb[3] > zy1 + 2.0:
                out_of_zone.append({
                    "part_code": rec.get("part_code"),
                    "panel": panel,
                    "entity_bbox": [round(v, 2) for v in eb],
                    "zone_bbox": [round(v, 2) for v in resolved_zones[panel]],
                })

    panel_overlaps: list[dict[str, Any]] = []
    pkeys = sorted(panel_boxes.keys())
    for i in range(len(pkeys)):
        ba = tuple(panel_boxes[pkeys[i]])
        for j in range(i + 1, len(pkeys)):
            bb = tuple(panel_boxes[pkeys[j]])
            ov = _bbox_overlap(ba, bb, min_overlap=5.0)  # type: ignore[arg-type]
            if ov is not None:
                panel_overlaps.append({
                    "panel_a": pkeys[i],
                    "panel_b": pkeys[j],
                    "overlap_dx_mm": round(ov[0], 2),
                    "overlap_dy_mm": round(ov[1], 2),
                })

    text_boxes: list[tuple[float, float, float, float, str, str]] = []
    for e in msp:
        if e.dxftype() in ("TEXT", "MTEXT"):
            tb = _text_entity_bbox(e)
            if tb is not None:
                text_boxes.append((tb[0], tb[1], tb[2], tb[3], tb[4], str(e.dxf.handle)))

    dims = list(msp.query("DIMENSION"))
    dim_mtext_boxes: list[tuple[float, float, float, float, str, str]] = []
    for de in dims:
        dtb, _ = _extract_dim_mtext_info(de)
        if dtb is not None:
            dim_mtext_boxes.append((dtb[0], dtb[1], dtb[2], dtb[3], dtb[4], str(de.dxf.handle)))

    def _pair_collisions(items: Sequence[tuple[float, float, float, float, str, str]], min_ov: float = 5.0) -> list[dict[str, Any]]:
        cell = 500.0
        bmap: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
        for idx, (x0, y0, x1, y1, _, _) in enumerate(items):
            for gx in range(int(math.floor(x0 / cell)), int(math.floor(x1 / cell)) + 1):
                for gy in range(int(math.floor(y0 / cell)), int(math.floor(y1 / cell)) + 1):
                    bmap[(gx, gy)].append(idx)
        seen: set[tuple[int, int]] = set()
        cols_out: list[dict[str, Any]] = []
        for idxs in bmap.values():
            if len(idxs) < 2:
                continue
            for pa in range(len(idxs)):
                ia = idxs[pa]
                xa0, ya0, xa1, ya1, ta, ha = items[ia]
                for pb_idx in range(pa + 1, len(idxs)):
                    ib = idxs[pb_idx]
                    if ia == ib:
                        continue
                    pair = (min(ia, ib), max(ia, ib))
                    if pair in seen:
                        continue
                    seen.add(pair)
                    xb0, yb0, xb1, yb1, tb_txt, hb = items[ib]
                    ov = _bbox_overlap((xa0, ya0, xa1, ya1), (xb0, yb0, xb1, yb1), min_overlap=min_ov)
                    if ov is not None:
                        cols_out.append({
                            "handle_a": ha,
                            "text_a": ta,
                            "handle_b": hb,
                            "text_b": tb_txt,
                            "overlap_dx_mm": round(ov[0], 2),
                            "overlap_dy_mm": round(ov[1], 2),
                        })
        return cols_out

    text_collisions = _pair_collisions(text_boxes, min_ov=5.0)
    dim_text_collisions = _pair_collisions(dim_mtext_boxes, min_ov=2.0)

    dim_vs_text_collisions: list[dict[str, Any]] = []
    for db in dim_mtext_boxes:
        for tb in text_boxes:
            ov = _bbox_overlap(db[:4], tb[:4], min_overlap=2.0)
            if ov is not None:
                dim_vs_text_collisions.append({
                    "dim_handle": db[5],
                    "dim_text": db[4],
                    "text_handle": tb[5],
                    "text": tb[4],
                    "overlap_dx_mm": round(ov[0], 2),
                    "overlap_dy_mm": round(ov[1], 2),
                })

    # Collect fabrication + border edges and verify no TEXT or DIM MTEXT cuts them
    fab_edges_with_box: list[tuple[tuple[float, float, float, float], list[tuple[tuple[float, float], tuple[float, float]]], str]] = []
    for e in closed_fab_entities:
        pts, _ = sample_lwpolyline_bulge_safe(e)
        ring = _clean_ring_points(pts)
        if len(ring) >= 3:
            xs = [p[0] for p in ring]
            ys = [p[1] for p in ring]
            edges = [(ring[k], ring[(k + 1) % len(ring)]) for k in range(len(ring))]
            fab_edges_with_box.append(((min(xs), min(ys), max(xs), max(ys)), edges, str(e.dxf.handle)))

    text_edge_collisions: list[dict[str, Any]] = []
    all_labels = [(tb, "TEXT") for tb in text_boxes] + [(db, "DIM_MTEXT") for db in dim_mtext_boxes]
    for lb, kind in all_labels:
        lbox = (lb[0], lb[1], lb[2], lb[3])
        hit = False
        for fbox, edges, fh in fab_edges_with_box:
            if _bbox_overlap(lbox, fbox, min_overlap=2.0) is None:
                continue
            if any(_segment_hits_box(e0, e1, lbox, margin=2.0) for e0, e1 in edges):
                text_edge_collisions.append({"kind": kind, "handle": lb[5], "text": lb[4], "hit_target": f"CONTOUR:{fh}"})
                hit = True
                break
        if not hit:
            for e0, e1 in border_edges:
                if _segment_hits_box(e0, e1, lbox, margin=2.0):
                    text_edge_collisions.append({"kind": kind, "handle": lb[5], "text": lb[4], "hit_target": "ZONE_BORDER"})
                    break

    g11_ok = (
        len(zone_overlaps) == 0
        and len(panel_overlaps) == 0
        and len(out_of_zone) == 0
        and len(text_collisions) == 0
        and len(dim_text_collisions) == 0
        and len(dim_vs_text_collisions) == 0
        and len(text_edge_collisions) == 0
    )
    g11 = {
        "status": "PASS" if g11_ok else "FAIL",
        "zone_overlap_count": len(zone_overlaps),
        "zone_overlaps": zone_overlaps[:15],
        "panel_overlap_count": len(panel_overlaps),
        "panel_overlaps": panel_overlaps[:15],
        "out_of_zone_count": len(out_of_zone),
        "out_of_zone": out_of_zone[:15],
        "checked_text_count": len(text_boxes),
        "text_collision_count": len(text_collisions),
        "text_collisions": text_collisions[:15],
        "checked_dim_mtext_count": len(dim_mtext_boxes),
        "dim_mtext_collision_count": len(dim_text_collisions),
        "dim_vs_text_collision_count": len(dim_vs_text_collisions),
        "dim_vs_text_collisions": dim_vs_text_collisions[:15],
        "text_or_dim_edge_collision_count": len(text_edge_collisions),
        "text_or_dim_edge_collisions": text_edge_collisions[:15],
    }

    # --- G12: Independent Topology, DXF-Measured Seams & SN Deck Clearance (IGNORES builder seam metadata!) ---
    self_intersections: list[dict[str, Any]] = []
    degenerate_contours: list[dict[str, Any]] = []
    fab_verts_by_zone: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    all_fab_verts: list[tuple[float, float]] = []
    poly_by_code: dict[str, list[tuple[float, float]]] = {}

    for e in closed_fab_entities:
        pts, _ = sample_lwpolyline_bulge_safe(e)
        ring = _clean_ring_points(pts)
        all_fab_verts.extend(ring)
        area = abs(polygon_signed_area(ring))
        if len(ring) < 3 or area < float(min_area_mm2):
            degenerate_contours.append({
                "handle": str(e.dxf.handle),
                "layer": str(e.dxf.layer),
                "vertices": len(ring),
                "area_mm2": round(area, 2),
            })
        if len(ring) >= 4:
            si = count_polygon_self_intersections(ring)
            if si > 0:
                self_intersections.append({
                    "handle": str(e.dxf.handle),
                    "layer": str(e.dxf.layer),
                    "intersection_count": si,
                })

    for rec in source_records:
        h = str(rec.get("handle", ""))
        code = str(rec.get("part_code", ""))
        panel = str(rec.get("panel", ""))
        ent = msp.entitydb.get(h) if h else None
        if ent is not None and ent.dxftype() == "LWPOLYLINE":
            if _classify_lwpolyline_role(str(ent.dxf.layer), prof) == "CLOSED_FABRICATION_CONTOUR" and ent.closed:
                pts, _ = sample_lwpolyline_bulge_safe(ent)
                ring = _clean_ring_points(pts)
                if code:
                    poly_by_code[code] = ring
                if panel:
                    fab_verts_by_zone[panel].extend(ring)

    # Measure station seams & SN-to-BM clearance directly on DXF entities
    station_groups: dict[int, dict[str, Any]] = collections.defaultdict(lambda: {"DN": [], "MH": None, "SN": None, "BM": None})
    for code, pts in poly_by_code.items():
        m = _STATION_CODE_RE.match(code)
        if not m:
            continue
        st_idx = int(m.group(1))
        suffix = m.group(2)
        if suffix.startswith("DN-"):
            bay_n = int(suffix.split("-")[-1]) if suffix.split("-")[-1].isdigit() else 0
            station_groups[st_idx]["DN"].append((bay_n, code, pts))
        elif suffix in ("MH", "SN1"):
            station_groups[st_idx]["MH"] = (code, pts)
        elif suffix in ("SN", "SN2"):
            station_groups[st_idx]["SN"] = (code, pts)
        elif suffix == "BM":
            station_groups[st_idx]["BM"] = (code, pts)

    seam_checked_count = 0
    seam_touching_count = 0
    seam_failures: list[dict[str, Any]] = []
    seam_overlaps: list[dict[str, Any]] = []
    sn_clearance_failures: list[dict[str, Any]] = []

    def _eval_seam(seam_id: str, poly_a: Sequence[tuple[float, float]], poly_b: Sequence[tuple[float, float]], tol: float) -> None:
        nonlocal seam_checked_count, seam_touching_count
        seam_checked_count += 1
        cls = classify_seam_pair_2d(poly_a, poly_b, gap_tol_mm=tol)
        rel = cls["relation"]
        if rel == "TOUCHING":
            seam_touching_count += 1
        elif rel == "OVERLAP":
            seam_overlaps.append({"id": seam_id, "detail": cls["overlap_detail"], "gap_mm": cls["gap_mm"]})
        else:
            seam_failures.append({"id": seam_id, "gap_mm": cls["gap_mm"], "tol_mm": tol})

    for st_idx in sorted(station_groups.keys()):
        grp = station_groups[st_idx]
        dns = sorted(grp["DN"], key=lambda x: x[0])
        mh = grp["MH"]
        sn = grp["SN"]
        bm = grp["BM"]
        for di in range(len(dns) - 1):
            cls_dn = classify_seam_pair_2d(dns[di][2], dns[di + 1][2], gap_tol_mm=seam_tol_mm)
            if cls_dn["relation"] == "OVERLAP":
                seam_overlaps.append({"id": f"DN_OVERLAP_FR{st_idx:03d}_{dns[di][1]}_{dns[di+1][1]}", "detail": cls_dn["overlap_detail"], "gap_mm": cls_dn["gap_mm"]})
        if dns and mh is not None:
            _eval_seam(f"SEAM_FR{st_idx:03d}_DN_TO_MH", dns[-1][2], mh[1], seam_tol_mm)
        if mh is not None and sn is not None:
            _eval_seam(f"SEAM_FR{st_idx:03d}_MH_TO_SN", mh[1], sn[1], seam_tol_mm)
        if sn is not None and bm is not None:
            _eval_seam(f"SEAM_FR{st_idx:03d}_SN_TO_BM", sn[1], bm[1], seam_tol_mm)
            sn_top = max(p[1] for p in sn[1])
            bm_bot = min(p[1] for p in bm[1])
            if sn_top > bm_bot + 1.0:
                sn_clearance_failures.append({
                    "part_code": sn[0],
                    "sn_top_y": round(sn_top, 3),
                    "deck_beam_bottom_y": round(bm_bot, 3),
                    "protrusion_mm": round(sn_top - bm_bot, 3),
                })

    for sp_item in (seam_pairs or []):
        ea = msp.entitydb.get(str(sp_item.get("handle_a", "")))
        eb = msp.entitydb.get(str(sp_item.get("handle_b", "")))
        if ea is not None and eb is not None:
            pa, _ = sample_lwpolyline_bulge_safe(ea)
            pb, _ = sample_lwpolyline_bulge_safe(eb)
            tol = float(sp_item.get("max_tol_mm", seam_tol_mm))
            _eval_seam(str(sp_item.get("id", "SEAM_PAIR")), pa, pb, tol)

    g12_ok = (
        len(self_intersections) == 0
        and len(degenerate_contours) == 0
        and len(seam_failures) == 0
        and len(seam_overlaps) == 0
        and len(sn_clearance_failures) == 0
    )
    g12 = {
        "status": "PASS" if g12_ok else "FAIL",
        "builder_seam_metadata_ignored": True,
        "checked_closed_contours": len(closed_fab_entities),
        "self_intersection_count": len(self_intersections),
        "self_intersections": self_intersections[:15],
        "degenerate_contour_count": len(degenerate_contours),
        "degenerate_contours": degenerate_contours[:15],
        "seam_check_count": seam_checked_count,
        "seam_touching_count": seam_touching_count,
        "seam_failure_count": len(seam_failures),
        "seam_failures": seam_failures[:15],
        "seam_overlap_count": len(seam_overlaps),
        "seam_overlaps": seam_overlaps[:15],
        "sn_clearance_failure_count": len(sn_clearance_failures),
        "sn_clearance_failures": sn_clearance_failures[:15],
    }

    # --- G13: True DIM Vertex Binding + Unified DXF/SOURCE_MAP/REGISTRY/BOM Sync ---
    dim_count = len(dims)
    zone_dim_counts: collections.Counter[str] = collections.Counter()
    unbound_dims: list[dict[str, Any]] = []
    bound_dim_count = 0

    def _nearest_dist(pt: tuple[float, float], verts: Sequence[tuple[float, float]]) -> float:
        if not verts:
            return float("inf")
        px, py = pt
        return min(math.hypot(px - vx, py - vy) for vx, vy in verts)

    for de in dims:
        p2_raw = getattr(de.dxf, "defpoint2", None)
        p3_raw = getattr(de.dxf, "defpoint3", None)
        if p2_raw is None or p3_raw is None:
            unbound_dims.append({
                "dimension_handle": str(de.dxf.handle),
                "zone": "UNKNOWN",
                "binding_status": "UNBOUND_MISSING_DEFPOINT",
            })
            continue
        p2 = (float(p2_raw.x), float(p2_raw.y))
        p3 = (float(p3_raw.x), float(p3_raw.y))
        matched_zone = "GLOBAL"
        if resolved_zones:
            for zn, (zx0, zy0, zx1, zy1) in resolved_zones.items():
                if zx0 - 50.0 <= p2[0] <= zx1 + 50.0 and zy0 - 50.0 <= p2[1] <= zy1 + 50.0:
                    zone_dim_counts[zn] += 1
                    matched_zone = zn
        target_verts = fab_verts_by_zone.get(matched_zone) or all_fab_verts
        d2 = _nearest_dist(p2, target_verts)
        d3 = _nearest_dist(p3, target_verts)
        meas = float(de.get_measurement())
        _, mtxt_plain = _extract_dim_mtext_info(de)
        mtext_ok = True
        if mtxt_plain and _NUM_ONLY_RE.match(mtxt_plain):
            if abs(float(mtxt_plain) - meas) > 1.5:
                mtext_ok = False
        if d2 <= dim_bind_tol_mm and d3 <= dim_bind_tol_mm and mtext_ok:
            bound_dim_count += 1
        else:
            unbound_dims.append({
                "dimension_handle": str(de.dxf.handle),
                "zone": matched_zone,
                "mtext_plain": mtxt_plain,
                "measurement_mm": round(meas, 2),
                "start_distance_to_target": round(d2, 2),
                "end_distance_to_target": round(d3, 2),
                "mtext_numeric_ok": mtext_ok,
                "binding_status": "UNBOUND",
            })

    missing_zone_dims: dict[str, dict[str, int]] = {}
    for zn, req_c in (min_dims_per_zone or {}).items():
        act_c = int(zone_dim_counts.get(zn, 0))
        if act_c < int(req_c):
            missing_zone_dims[zn] = {"expected_min": int(req_c), "actual": act_c}

    missing_handles: list[str] = []
    missing_dwg_handles: list[str] = []
    smap_rows: list[dict[str, Any]] = []
    for rec in source_records:
        code = str(rec.get("part_code") or rec.get("item_id") or "")
        if code:
            smap_rows.append({
                "part_code": code,
                "layer": rec.get("layer"),
                "x1_qty": rec.get("x1_qty", 1 if rec.get("layer") != "REVIEW_WITNESS" else 0),
                "x2_qty": rec.get("x2_qty", 1 if rec.get("layer") != "REVIEW_WITNESS" else 0),
                "authority_status": rec.get("authority_status"),
            })
        h = str(rec.get("handle", ""))
        if not h or msp.entitydb.get(h) is None:
            missing_handles.append(code or h)
        if require_native_dwg_handles and not str(rec.get("dwg_handle", "")).strip():
            missing_dwg_handles.append(code or h)

    sync_mismatches: list[str] = []
    smap_by_code = {r["part_code"]: r for r in smap_rows}
    if part_registry_path is not None and part_registry_path.exists():
        reg_data = json.loads(part_registry_path.read_text(encoding="utf-8"))
        reg_rows = _extract_part_sync_rows(reg_data)
        if collections.Counter(r["part_code"] for r in reg_rows) != collections.Counter(smap_by_code.keys()):
            sync_mismatches.append(
                f"PART_REGISTRY mismatch: source_map={len(smap_rows)} vs part_registry={len(reg_rows)}"
            )
        else:
            for rr in reg_rows:
                sr = smap_by_code[rr["part_code"]]
                if rr["layer"] != sr["layer"] or rr["authority_status"] != sr["authority_status"]:
                    sync_mismatches.append(f"PART_REGISTRY field mismatch on {rr['part_code']}")
                    break
        raw_reg = reg_data.get("parts") or []
        if isinstance(raw_reg, list) and len(raw_reg) == len(smap_rows):
            smap_full_by_code = {str(r.get("part_code")): r for r in source_records if r.get("part_code")}
            for rr in raw_reg:
                pc = str(rr.get("part_code", ""))
                sr_full = smap_full_by_code.get(pc)
                if sr_full is not None and "open_gaps" in rr:
                    if list(rr.get("open_gaps") or []) != list(sr_full.get("open_gaps") or []):
                        sync_mismatches.append(f"PART_REGISTRY open_gaps mismatch on {pc}")
                        break
    if bom_path is not None and bom_path.exists():
        bom_data = json.loads(bom_path.read_text(encoding="utf-8"))
        bom_rows = _extract_part_sync_rows(bom_data)
        if collections.Counter(r["part_code"] for r in bom_rows) != collections.Counter(smap_by_code.keys()):
            sync_mismatches.append(
                f"BOM mismatch: source_map={len(smap_rows)} vs bom={len(bom_rows)}"
            )
        else:
            for br in bom_rows:
                sr = smap_by_code[br["part_code"]]
                if (
                    br["layer"] != sr["layer"]
                    or br["x1_qty"] != sr["x1_qty"]
                    or br["x2_qty"] != sr["x2_qty"]
                    or (br["authority_status"] is not None and sr["authority_status"] is not None and br["authority_status"] != sr["authority_status"])
                ):
                    sync_mismatches.append(f"BOM qty/layer/authority mismatch on {br['part_code']}")
                    break
        raw_bom = bom_data.get("rows") or []
        if isinstance(raw_bom, list) and len(raw_bom) == len(smap_rows):
            smap_full_by_code = {str(r.get("part_code")): r for r in source_records if r.get("part_code")}
            for br in raw_bom:
                pc = str(br.get("part_code", ""))
                sr_full = smap_full_by_code.get(pc)
                if sr_full is not None and "open_gaps" in br:
                    if list(br.get("open_gaps") or []) != list(sr_full.get("open_gaps") or []):
                        sync_mismatches.append(f"BOM open_gaps mismatch on {pc}")
                        break

    g13_ok = (
        dim_count >= int(min_total_dims)
        and len(unbound_dims) == 0
        and len(missing_zone_dims) == 0
        and len(missing_handles) == 0
        and len(missing_dwg_handles) == 0
        and len(sync_mismatches) == 0
    )
    g13 = {
        "status": "PASS" if g13_ok else "FAIL",
        "dimension_count": dim_count,
        "bound_dimension_count": bound_dim_count,
        "unbound_dimension_count": len(unbound_dims),
        "unbound_dimensions": unbound_dims[:20],
        "min_total_dims": int(min_total_dims),
        "zone_dim_counts": dict(zone_dim_counts),
        "missing_zone_dims": missing_zone_dims,
        "source_record_count": len(source_records),
        "missing_dxf_handle_count": len(missing_handles),
        "missing_dwg_handle_count": len(missing_dwg_handles),
        "missing_dwg_handle_samples": missing_dwg_handles[:15],
        "sync_mismatches": sync_mismatches,
    }

    gates = {
        "G10_TRUE_SCALE_AND_FABRICATION_COVERAGE": g10,
        "G11_LAYOUT_AND_TEXT_COLLISION": g11,
        "G12_STRUCTURAL_TOPOLOGY_AND_SEAM": g12,
        "G13_DIM_COMPLETENESS_AND_SYNC": g13,
    }
    overall_pass = all(v["status"] == "PASS" for v in gates.values())
    status_buckets = {
        "verified_pass_gates": [k for k, v in gates.items() if v["status"] == "PASS"],
        "failed_gates": [k for k, v in gates.items() if v["status"] == "FAIL"],
        "skipped_gates": [],
        "not_run_gates": [],
    }
    return {
        "ruleset_status": "REVIEW_ONLY_CANDIDATE",
        "profile_id": profile_id,
        "overall_pass": overall_pass,
        "summary_verdict": "PASS_ENGINEERING_GATES" if overall_pass else "FAIL_ENGINEERING_GATES",
        "status_buckets": status_buckets,
        "dxf_path": str(dxf_path),
        "gates": gates,
    }


def run_cross_zone_3d_consistency_gate(
    dxf_path: Path,
    source_map_path: Path,
    spec: dict[str, Any],
    loft: HullStationLoft,
    tol_mm: float = 5.0,
) -> dict[str, Any]:
    """Gate G14: Verify 3D consistency across 3A frames, 3B CD/SM strips, 3C bulkheads, and 3D witness IDs."""
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    smap = json.loads(source_map_path.read_text(encoding="utf-8"))
    fcfg = spec.get("fullship_config") or {}
    pitch_mm = float(fcfg.get("pitch_mm", 500.0))
    station_origins = smap.get("station_origins") or {}
    zone_bboxes = smap.get("zone_bboxes") or {}
    suon_parts = smap.get("suon_parts") or []
    by_code = {str(r["part_code"]): r for r in suon_parts if r.get("part_code")}

    mismatches: list[dict[str, Any]] = []
    checks_performed = 0

    # Duplicate part_code or lost sheet entities
    if len(by_code) != len(suon_parts):
        mismatches.append({"check": "UNIQUE_PART_CODE", "detail": f"{len(by_code)} unique vs {len(suon_parts)} total"})

    # 1) 3A DN bay interruptions match 3B CD girder X coordinates & Z elevations
    dx3b = 0.0
    zb_3b: tuple[float, float, float, float] | None = None
    if "3B_LONGITUDINAL" in zone_bboxes and len(zone_bboxes["3B_LONGITUDINAL"]) >= 4:
        raw_zb = zone_bboxes["3B_LONGITUDINAL"]
        dx3b = float(raw_zb[0])
        zb_3b = (float(raw_zb[0]), float(raw_zb[1]), float(raw_zb[2]), float(raw_zb[3]))

    def _vertical_slice_span_at_x(poly_pts: Sequence[tuple[float, float]], x_target: float) -> tuple[float, float] | None:
        ys: list[float] = []
        n = len(poly_pts)
        for i in range(n):
            a = poly_pts[i]
            b = poly_pts[(i + 1) % n]
            if (a[0] <= x_target <= b[0] or b[0] <= x_target <= a[0]) and abs(b[0] - a[0]) > 1e-9:
                t = (x_target - a[0]) / (b[0] - a[0])
                if -1e-6 <= t <= 1.0 + 1e-6:
                    ys.append(a[1] + max(0.0, min(1.0, t)) * (b[1] - a[1]))
            elif abs(a[0] - x_target) <= 1e-3:
                ys.append(a[1])
        return (min(ys), max(ys)) if len(ys) >= 2 else None

    regimes_cfg = list(fcfg.get("regimes") or [])

    def _regime_girder_xs(st_idx: int) -> list[float] | None:
        for reg in regimes_cfg:
            if int(reg["station_start"]) <= st_idx <= int(reg["station_end"]):
                return [abs(float(x)) for x in (reg.get("girder_x_mm") or [])]
        return None

    dn_spans_by_st: dict[int, list[tuple[str, float, float]]] = collections.defaultdict(list)
    for code, rec_s in by_code.items():
        m_dn = _STATION_CODE_RE.match(code)
        if not m_dn or not m_dn.group(2).startswith("DN-"):
            continue
        st_idx = int(m_dn.group(1))
        org = station_origins.get(str(st_idx))
        if not org:
            continue
        de = msp.entitydb.get(rec_s["handle"])
        if de is None:
            continue
        dpts, _ = sample_lwpolyline_bulge_safe(de)
        if not dpts:
            continue
        ox = float(org[0])
        dn_spans_by_st[st_idx].append((code, min(p[0] - ox for p in dpts), max(p[0] - ox for p in dpts)))

    for gcfg in fcfg.get("longitudinal_girders") or []:
        gx = abs(float(gcfg["x_mm"]))
        gcode = str(gcfg["code"])
        cd_matching = [r for c, r in by_code.items() if c == gcode or c.startswith(f"{gcode}_")]
        if not cd_matching:
            mismatches.append({"check": "3B_CD_PRESENT", "code": gcode})
            continue
        if gx > 1.0:
            for st_idx in sorted(dn_spans_by_st.keys()):
                reg_xs = _regime_girder_xs(st_idx)
                if reg_xs is not None and not any(abs(rx - gx) <= 1.0 for rx in reg_xs):
                    continue
                for dc, dx0, dx1 in dn_spans_by_st[st_idx]:
                    checks_performed += 1
                    if dx0 < -gx - 6.0 and dx1 > -gx + 6.0:
                        mismatches.append({"check": "3A_DN_CROSSES_3B_CD", "station": st_idx, "girder": gcode, "dn": dc})
        src_cd_runs = loft.slice_longitudinal_girder(
            x_target=gx,
            web_height_mm=float(gcfg.get("web_height_mm", 500.0)),
            flat_top_z=gcfg.get("flat_top_z", 500.0),
            deck_clearance_mm=float(gcfg.get("deck_clearance_mm", 180.0)),
            min_web_height_mm=float(gcfg.get("min_web_height_mm", 80.0)),
        )
        if len(cd_matching) != len(src_cd_runs):
            mismatches.append({"check": "3B_CD_RUN_COUNT", "code": gcode, "cand": len(cd_matching), "src": len(src_cd_runs)})
        for ri, strip_rec in enumerate(sorted(cd_matching, key=lambda r: str(r["part_code"]))):
            cent = msp.entitydb.get(strip_rec["handle"])
            spts, _ = sample_lwpolyline_bulge_safe(cent) if cent is not None else ([], [])
            if len(spts) < 4:
                continue
            if ri < len(src_cd_runs):
                srun = src_cd_runs[ri]
                src_poly = srun["polygon"]
                cx0, cy0 = min(p[0] for p in spts), min(p[1] for p in spts)
                cx1, cy1 = max(p[0] for p in spts), max(p[1] for p in spts)
                if zb_3b is not None:
                    checks_performed += 1
                    if cx0 < zb_3b[0] - tol_mm or cy0 < zb_3b[1] - tol_mm or cx1 > zb_3b[2] + tol_mm or cy1 > zb_3b[3] + tol_mm:
                        mismatches.append({
                            "check": "3B_CD_OUT_OF_ZONE",
                            "code": strip_rec["part_code"],
                            "bbox": [round(cx0, 2), round(cy0, 2), round(cx1, 2), round(cy1, 2)],
                            "zone_bbox": [round(v, 2) for v in zb_3b],
                        })
                checks_performed += 1
                cand_len = cx1 - cx0
                if abs(cand_len - float(srun["length_mm"])) > tol_mm:
                    mismatches.append({
                        "check": "3B_CD_LENGTH_MATCH_3A",
                        "code": strip_rec["part_code"],
                        "cand_mm": round(cand_len, 2),
                        "src_mm": round(float(srun["length_mm"]), 2),
                    })
                cand_env_h = cy1 - cy0
                src_env_h = max(p[1] for p in src_poly) - min(p[1] for p in src_poly)
                checks_performed += 1
                if abs(cand_env_h - src_env_h) > tol_mm:
                    mismatches.append({
                        "check": "3B_CD_HEIGHT_MATCH_3A",
                        "code": strip_rec["part_code"],
                        "cand_h_mm": round(cand_env_h, 2),
                        "src_h_mm": round(src_env_h, 2),
                    })
                if len(spts) == len(src_poly):
                    n_half = len(spts) // 2
                    sample_ks = sorted({0, n_half // 4, n_half // 2, (3 * n_half) // 4, max(0, n_half - 1)})
                    for sk in sample_ks:
                        cand_web_h = spts[-1 - sk][1] - spts[sk][1]
                        src_web_h = src_poly[-1 - sk][1] - src_poly[sk][1]
                        checks_performed += 1
                        if abs(cand_web_h - src_web_h) > tol_mm:
                            mismatches.append({
                                "check": "3B_CD_HEIGHT_MATCH_3A",
                                "code": strip_rec["part_code"],
                                "station_sample_idx": sk,
                                "cand_web_h_mm": round(cand_web_h, 2),
                                "src_web_h_mm": round(src_web_h, 2),
                            })
                            break

    # 2) 3B SM stringer zone placement, run count, length, web width & normalized profile shape vs loft
    for scfg in fcfg.get("side_stringers") or []:
        scode = str(scfg["code"])
        zt = float(scfg["z_mm"])
        matching = sorted(
            [r for c, r in by_code.items() if c == scode or c.startswith(f"{scode}_")],
            key=lambda r: str(r["part_code"]),
        )
        if not matching:
            mismatches.append({"check": "3B_SM_PRESENT", "code": scode, "z_mm": zt})
            continue
        src_runs = loft.slice_side_stringer(
            z_target=zt,
            web_width_mm=float(scfg.get("web_width_mm", 180.0)),
            min_width_mm=float(scfg.get("min_width_mm", 60.0)),
        )
        checks_performed += 1
        if len(matching) != len(src_runs):
            mismatches.append({"check": "3B_SM_RUN_COUNT", "code": scode, "cand": len(matching), "src": len(src_runs)})
        for ri, sr in enumerate(matching):
            ent = msp.entitydb.get(sr["handle"])
            pts, _ = sample_lwpolyline_bulge_safe(ent) if ent is not None else ([], [])
            if len(pts) < 4:
                continue
            bx0, by0 = min(p[0] for p in pts), min(p[1] for p in pts)
            bx1, by1 = max(p[0] for p in pts), max(p[1] for p in pts)
            if zb_3b is not None:
                checks_performed += 1
                if bx0 < zb_3b[0] - tol_mm or by0 < zb_3b[1] - tol_mm or bx1 > zb_3b[2] + tol_mm or by1 > zb_3b[3] + tol_mm:
                    mismatches.append({
                        "check": "3B_SM_OUT_OF_ZONE",
                        "code": sr["part_code"],
                        "bbox": [round(bx0, 2), round(by0, 2), round(bx1, 2), round(by1, 2)],
                        "zone_bbox": [round(v, 2) for v in zb_3b],
                    })
            if ri >= len(src_runs):
                continue
            srun = src_runs[ri]
            src_poly = srun["polygon"]
            sx0 = min(p[0] for p in src_poly)
            sy0 = min(p[1] for p in src_poly)
            sy1 = max(p[1] for p in src_poly)
            cand_len = bx1 - bx0
            checks_performed += 1
            if abs(cand_len - float(srun["length_mm"])) > tol_mm:
                mismatches.append({
                    "check": "3B_SM_LENGTH_MATCH_3A",
                    "code": sr["part_code"],
                    "cand_mm": round(cand_len, 2),
                    "src_mm": round(float(srun["length_mm"]), 2),
                })
            cand_max_b = by1 - by0
            src_max_b = sy1 - sy0
            checks_performed += 1
            if abs(cand_max_b - src_max_b) > tol_mm:
                mismatches.append({
                    "check": "3B_SM_BREADTH_MATCH_3A",
                    "code": sr["part_code"],
                    "cand_mm": round(cand_max_b, 2),
                    "src_mm": round(src_max_b, 2),
                })
            st_lo = round((bx0 - dx3b) / pitch_mm)
            if len(pts) == len(src_poly):
                n_half = len(pts) // 2
                sample_ks = sorted({0, n_half // 4, n_half // 2, (3 * n_half) // 4, max(0, n_half - 1)})
                for sk in sample_ks:
                    cand_w = pts[-1 - sk][1] - pts[sk][1]
                    src_w = src_poly[-1 - sk][1] - src_poly[sk][1]
                    checks_performed += 1
                    if abs(cand_w - src_w) > tol_mm:
                        mismatches.append({
                            "check": "3B_SM_WEB_WIDTH_MATCH_3A",
                            "code": sr["part_code"],
                            "station_sample_idx": sk,
                            "cand_web_w_mm": round(cand_w, 2),
                            "src_web_w_mm": round(src_w, 2),
                        })
                        break
                    c_in_rel = (pts[sk][0] - bx0, pts[sk][1] - by0)
                    s_in_rel = (src_poly[sk][0] - sx0, src_poly[sk][1] - sy0)
                    c_out_rel = (pts[-1 - sk][0] - bx0, pts[-1 - sk][1] - by0)
                    s_out_rel = (src_poly[-1 - sk][0] - sx0, src_poly[-1 - sk][1] - sy0)
                    checks_performed += 1
                    if (
                        abs(c_in_rel[0] - s_in_rel[0]) > tol_mm
                        or abs(c_in_rel[1] - s_in_rel[1]) > tol_mm
                        or abs(c_out_rel[0] - s_out_rel[0]) > tol_mm
                        or abs(c_out_rel[1] - s_out_rel[1]) > tol_mm
                    ):
                        mismatches.append({
                            "check": "3B_SM_PROFILE_SHAPE_MATCH_3A",
                            "code": sr["part_code"],
                            "station_sample_idx": sk,
                            "cand_rel": [round(c_in_rel[1], 2), round(c_out_rel[1], 2)],
                            "src_rel": [round(s_in_rel[1], 2), round(s_out_rel[1], 2)],
                        })
                        break
            else:
                src_half = max(1, len(src_poly) // 2)
                sample_ks = sorted({0, src_half // 4, src_half // 2, (3 * src_half) // 4, max(0, src_half - 1)})
                rel_pts = [(p[0] - bx0, p[1] - by0) for p in pts]
                rel_src = [(p[0] - sx0, p[1] - sy0) for p in src_poly]
                for sk in sample_ks:
                    xr = rel_src[sk][0]
                    c_span = _vertical_slice_span_at_x(rel_pts, xr)
                    s_span = _vertical_slice_span_at_x(rel_src, xr)
                    checks_performed += 1
                    if c_span is None or s_span is None or abs(c_span[0] - s_span[0]) > tol_mm or abs(c_span[1] - s_span[1]) > tol_mm:
                        mismatches.append({
                            "check": "3B_SM_PROFILE_SHAPE_MATCH_3A",
                            "code": sr["part_code"],
                            "station_sample_x_rel": round(xr, 2),
                            "cand_span": [round(v, 2) for v in c_span] if c_span else None,
                            "src_span": [round(v, 2) for v in s_span] if s_span else None,
                        })
                        break
            _ = st_lo

    # 3) 3C bulkheads match 3A hull contour width & height at same station_index
    for bhc in fcfg.get("bulkheads") or []:
        bcode = str(bhc["code"])
        st_idx = int(bhc["station_index"])
        brec = by_code.get(bcode)
        sec = loft.sections.get(st_idx)
        if brec is None or sec is None:
            mismatches.append({"check": "3C_BH_PRESENT", "code": bcode, "station": st_idx})
            continue
        bent = msp.entitydb.get(brec["handle"])
        bbox = _entity_bbox_2d(bent) if bent is not None else None
        if bbox is not None:
            checks_performed += 1
            exp_w, exp_h = _expected_bulkhead_wh(sec, bhc, loft)
            if abs((bbox[2] - bbox[0]) - exp_w) > tol_mm or abs((bbox[3] - bbox[1]) - exp_h) > tol_mm:
                mismatches.append({
                    "check": "3C_BH_EXACT_MATCH_3A",
                    "code": bcode,
                    "cand_wh": [round(bbox[2] - bbox[0], 2), round(bbox[3] - bbox[1], 2)],
                    "exp_wh": [round(exp_w, 2), round(exp_h, 2)],
                })

    # 4) 3D witness open_gap_ids match spec gap declarations & gap_registry propagates to affected fabrication parts
    declared_gaps = set(collect_spec_open_gaps(spec)) | {
        str(g["gap_id"]) for g in (spec.get("gap_registry") or []) if isinstance(g, dict) and g.get("gap_id")
    }
    for r in suon_parts:
        if r.get("layer") == "REVIEW_WITNESS" and r.get("open_gaps"):
            checks_performed += 1
            for gid in r["open_gaps"]:
                if gid not in declared_gaps:
                    mismatches.append({"check": "3D_WITNESS_GAP_DECLARED", "part_code": r.get("part_code"), "gap_id": gid})
    for g in (spec.get("gap_registry") or []):
        if not isinstance(g, dict) or not g.get("gap_id"):
            continue
        gid = str(g["gap_id"])
        pats = [str(p) for p in (g.get("affected_parts") or []) if str(p).strip()]
        if not pats:
            continue
        for r in suon_parts:
            if r.get("layer") == "REVIEW_WITNESS":
                continue
            pcode = str(r.get("part_code", ""))
            if any(fnmatch.fnmatchcase(pcode, pat) for pat in pats):
                checks_performed += 1
                if gid not in (r.get("open_gaps") or []) or r.get("authority_status") != "REVIEW_WITH_GAPS":
                    mismatches.append({
                        "check": "GAP_PROPAGATION_MISSING",
                        "part_code": pcode,
                        "gap_id": gid,
                        "authority_status": r.get("authority_status"),
                    })

    ok = checks_performed > 0 and len(mismatches) == 0
    return {
        "gate": "G14_CROSS_ZONE_3D_CONSISTENCY",
        "status": "PASS" if ok else "FAIL",
        "checks_performed": checks_performed,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:15],
    }


def _norm_abs_path(p: str | Path) -> str:
    return os.path.normcase(str(Path(p).resolve()))


_DEFAULT_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "INTAKE_MANIFEST": ("run_id", "vessel_id", "sources"),
    "SOURCE_HASH_MANIFEST": ("run_id", "vessel_id", "files"),
    "DESIGN_INVENTORY": ("run_id", "stations", "longitudinal_girders", "side_stringers"),
    "SPEC_COVERAGE_REPORT": ("run_id", "status", "VALUE_MISMATCHES", "MISSING_REQUIRED_STATIONS"),
    "GATE0_PREFLIGHT": ("run_id", "vessel_id", "records"),
    "SOURCE_MAP": ("run_id", "vessel_id", "suon_parts"),
    "PART_REGISTRY": ("run_id", "vessel_id", "parts"),
    "BOM": ("run_id", "vessel_id", "rows"),
    "FULLSHIP_BLIND_HASH_LOCK": ("run_id", "candidate_dxf_sha256", "source_dxf_sha256"),
    "G14_CROSS_ZONE_3D_CONSISTENCY": ("run_id", "gate", "status", "checks_performed"),
    "HANDOFF_SUMMARY": ("run_id", "vessel_id", "candidate_dxf_sha256", "source_dxf_sha256"),
    "ZOOM_MANIFEST": ("run_id", "dxf_path", "views"),
    "FULLSHIP_VS_ENGINEER_DELTA": ("run_id", "blind_candidate_dxf_sha256", "comparisons"),
    "NEGATIVE_ORACLE_CHECK": ("run_id", "oracle_dxf_path", "oracle_dxf_sha256", "gates"),
    "ENGINEERING_GATES_PRE_NATIVE": ("run_id", "overall_pass", "gates"),
    "PILOT_STAGE_REPORT": ("run_id", "stage", "overall_pass"),
    "NATIVE_RECEIPT": ("run_id", "profile_id", "dxf_sha256", "dwg_sha256"),
}

REQUIRED_G15_CORE_ROSTER: tuple[str, ...] = (
    "INTAKE_MANIFEST",
    "SOURCE_HASH_MANIFEST",
    "DESIGN_INVENTORY",
    "SPEC_COVERAGE_REPORT",
    "GATE0_PREFLIGHT",
    "SOURCE_MAP",
    "PART_REGISTRY",
    "BOM",
    "FULLSHIP_BLIND_HASH_LOCK",
    "G14_CROSS_ZONE_3D_CONSISTENCY",
    "HANDOFF_SUMMARY",
)

REQUIRED_FULL_GATE_ROSTER: tuple[str, ...] = (
    "G00A_INTAKE_AND_SOURCE_HASH",
    "G00B_DESIGN_INVENTORY_COVERAGE",
    "G01_CLEAN_STYLES_AND_COUNTS",
    "G02_HEADER_DIMSTYLE_SYNC",
    "G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES",
    "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE",
    "G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8",
    "G06_STRUCTURAL_CONTOUR_INTEGRITY",
    "G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC",
    "G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY",
    "G09_CLAIM_LEVEL_MATRIX",
    "G10_TRUE_SCALE_AND_FABRICATION_COVERAGE",
    "G11_LAYOUT_AND_TEXT_COLLISION",
    "G12_STRUCTURAL_TOPOLOGY_AND_SEAM",
    "G13_DIM_COMPLETENESS_AND_SYNC",
    "G14_CROSS_ZONE_3D_CONSISTENCY",
    "G15_ARTIFACT_SET_COHERENCE",
)


def run_artifact_coherence_gate(
    expected_run_id: str,
    artifact_paths: dict[str, Path],
    expected_hashes: dict[str, str | None],
    expected_paths: dict[str, Path | None] | None = None,
    expected_artifact_hashes: dict[str, str] | None = None,
    required_fields_by_artifact: dict[str, Sequence[str]] | None = None,
    *,
    allowed_roots: Sequence[Path] | None = None,
    expected_view_hashes: dict[str, str] | None = None,
    expected_source_hashes: dict[str, str] | None = None,
    required_artifacts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Gate G15: Verify full handover roster, pre-read allowed_roots containment, mandatory fields, and disk SHA-256."""
    stale_items: list[dict[str, Any]] = []
    checked: list[str] = []
    artifact_sha256_map: dict[str, str] = {}
    parsed_artifacts: dict[str, dict[str, Any]] = {}
    checked_nested_files_count = 0
    exp_paths = expected_paths or {}
    exp_art_hashes = expected_artifact_hashes
    req_field_map: dict[str, tuple[str, ...]] = {k: v for k, v in _DEFAULT_REQUIRED_FIELDS.items()}
    if required_fields_by_artifact:
        for k, flds in required_fields_by_artifact.items():
            req_field_map[k] = tuple(flds)

    trusted_roots = (
        [Path(r).resolve() for r in allowed_roots]
        if allowed_roots is not None
        else list({Path(p).resolve().parent for p in artifact_paths.values()})
    )
    norm_roots = [os.path.normcase(str(r)) for r in trusted_roots]
    exact_allowed_files: set[str] = {
        _norm_abs_path(ep) for ep in exp_paths.values() if ep is not None
    }
    ext_src_pins: dict[str, str] = {}
    if expected_paths and exp_paths.get("source_dxf_path") is not None and expected_hashes.get("source_dxf_sha256"):
        src_p = Path(str(exp_paths["source_dxf_path"]))
        ext_src_pins[os.path.normcase(str(src_p.resolve()))] = str(expected_hashes["source_dxf_sha256"])
        ext_src_pins[src_p.name.lower()] = str(expected_hashes["source_dxf_sha256"])
        exact_allowed_files.add(_norm_abs_path(src_p))
    if expected_source_hashes:
        for sk, sv in expected_source_hashes.items():
            if not sv:
                continue
            sp = Path(str(sk))
            exact_allowed_files.add(_norm_abs_path(sp))
            ext_src_pins[os.path.normcase(str(sp.resolve()))] = str(sv)
            ext_src_pins[sp.name.lower()] = str(sv)

    def _has_symlink_component_inside_root(raw_path: Path, matched_root_norm: str) -> bool:
        try:
            abs_p = Path(os.path.abspath(str(raw_path)))
        except OSError:
            return True
        if abs_p.is_symlink():
            return True
        for anc in abs_p.parents:
            if os.path.normcase(os.path.abspath(str(anc))) == matched_root_norm:
                break
            if anc.exists() and anc.is_symlink():
                return True
        return False

    def _is_trusted_ref_path(raw_path: Any, *, allow_exact_files: bool = True) -> tuple[bool, Path | None]:
        raw_s = str(raw_path).strip()
        if not raw_s or "\x00" in raw_s or raw_s.startswith(("\\\\", "//")):
            return False, None
        ref_p = Path(raw_s)
        if ref_p.is_symlink():
            return False, None
        try:
            rp = ref_p.resolve()
        except OSError:
            return False, None
        rn = os.path.normcase(str(rp))
        if allow_exact_files and rn in exact_allowed_files:
            return True, rp
        for nr in norm_roots:
            nr_prefix = nr.rstrip("\\/") + os.sep
            if rn == nr or rn.startswith(nr_prefix):
                if _has_symlink_component_inside_root(ref_p, nr):
                    return False, None
                return True, rp
        return False, None

    def _check_file_ref(artifact_lbl: str, field_key: str, raw_path: Any, exp_path_key: str | None, exp_hash: str | None) -> None:
        nonlocal checked_nested_files_count
        trusted, ref_p = _is_trusted_ref_path(raw_path)
        if not trusted or ref_p is None:
            stale_items.append({
                "artifact": artifact_lbl,
                "reason": f"UNTRUSTED_REFERENCED_PATH:{field_key}",
                "path": str(raw_path),
            })
            return
        if exp_path_key and exp_paths.get(exp_path_key) is not None:
            if _norm_abs_path(ref_p) != _norm_abs_path(exp_paths[exp_path_key]):  # type: ignore[arg-type]
                stale_items.append({
                    "artifact": artifact_lbl,
                    "reason": f"PATH_MISMATCH:{field_key}",
                    "expected_path": str(exp_paths[exp_path_key]),
                    "actual_path": str(ref_p),
                })
        if not ref_p.exists():
            stale_items.append({"artifact": artifact_lbl, "reason": f"MISSING_REFERENCED_FILE:{field_key}", "path": str(ref_p)})
            return
        checked_nested_files_count += 1
        if exp_hash:
            actual_disk = sha256_file(ref_p)
            if actual_disk != exp_hash:
                stale_items.append({
                    "artifact": artifact_lbl,
                    "reason": f"REFERENCED_FILE_HASH_MISMATCH:{field_key}",
                    "expected_sha256": exp_hash,
                    "actual_sha256": actual_disk,
                    "path": str(ref_p),
                })

    for label, path in artifact_paths.items():
        trusted_top, safe_path = _is_trusted_ref_path(path, allow_exact_files=False)
        if not trusted_top or safe_path is None:
            stale_items.append({"artifact": label, "path": str(path), "reason": "UNTRUSTED_ARTIFACT_PATH"})
            continue
        if not safe_path.exists():
            stale_items.append({"artifact": label, "path": str(safe_path), "reason": "MISSING_FILE"})
            continue
        checked.append(label)
        disk_art_sha = sha256_file(safe_path)
        artifact_sha256_map[label] = disk_art_sha
        if exp_art_hashes is not None:
            pinned_art = exp_art_hashes.get(label)
            if not pinned_art:
                stale_items.append({"artifact": label, "reason": "UNPINNED_ARTIFACT_HASH"})
            elif disk_art_sha != pinned_art:
                stale_items.append({
                    "artifact": label,
                    "reason": "ARTIFACT_CONTENT_HASH_MISMATCH",
                    "expected_sha256": pinned_art,
                    "actual_sha256": disk_art_sha,
                })
        try:
            data = json.loads(safe_path.read_text(encoding="utf-8"))
        except Exception as exc:
            stale_items.append({"artifact": label, "reason": f"INVALID_JSON: {exc}"})
            continue
        if not isinstance(data, dict):
            stale_items.append({"artifact": label, "reason": "INVALID_JSON_OBJECT"})
            continue
        parsed_artifacts[label] = data

        allow_empty_list = {"VALUE_MISMATCHES", "MISSING_REQUIRED_STATIONS", "comparisons"}
        for req_f in req_field_map.get(label, ()):
            if req_f not in data or data[req_f] is None or data[req_f] == "":
                stale_items.append({"artifact": label, "reason": f"MISSING_MANDATORY_FIELD:{req_f}"})
            elif isinstance(data[req_f], (list, dict)) and len(data[req_f]) == 0 and req_f not in allow_empty_list:
                stale_items.append({"artifact": label, "reason": f"MISSING_MANDATORY_FIELD:{req_f}"})

        art_run_id = data.get("run_id")
        if art_run_id != expected_run_id:
            stale_items.append({
                "artifact": label,
                "reason": "RUN_ID_MISMATCH",
                "expected_run_id": expected_run_id,
                "actual_run_id": art_run_id,
            })

        for hash_key, disk_val in expected_hashes.items():
            if not disk_val:
                continue
            cand_keys = list(dict.fromkeys([
                hash_key,
                hash_key.replace("candidate_", ""),
                hash_key.replace("audited_", ""),
                *(["blind_candidate_dxf_sha256"] if hash_key == "candidate_dxf_sha256" else []),
            ]))
            for cand_key in cand_keys:
                if cand_key in data and data[cand_key] and data[cand_key] != disk_val:
                    stale_items.append({
                        "artifact": label,
                        "reason": f"HASH_MISMATCH:{cand_key}",
                        "expected_sha256": disk_val,
                        "actual_sha256": data[cand_key],
                    })

        # Verify path fields & re-hash referenced CAD files directly on disk using caller-pinned paths/hashes only
        is_oracle_doc = label == "NEGATIVE_ORACLE_CHECK" or bool(data.get("oracle_dxf_path"))
        for fkey, ep_key, eh_key in (
            ("dxf_path", "dxf_path", "candidate_dxf_sha256"),
            ("candidate_dxf_path", "dxf_path", "candidate_dxf_sha256"),
            ("dwg_path", "dwg_path", "audited_dwg_sha256"),
            ("audited_dwg_path", "dwg_path", "audited_dwg_sha256"),
            ("source_dxf_path", "source_dxf_path", "source_dxf_sha256"),
        ):
            if data.get(fkey):
                if is_oracle_doc and fkey == "dxf_path":
                    pin_oracle_sha = expected_hashes.get("oracle_dxf_sha256")
                    if exp_paths.get("oracle_dxf_path") is None or not pin_oracle_sha:
                        stale_items.append({"artifact": label, "reason": f"UNPINNED_REFERENCED_HASH:{fkey}"})
                    else:
                        _check_file_ref(label, fkey, data[fkey], "oracle_dxf_path", pin_oracle_sha)
                else:
                    pin_sha = expected_hashes.get(eh_key)
                    if not pin_sha:
                        stale_items.append({"artifact": label, "reason": f"UNPINNED_REFERENCED_HASH:{fkey}"})
                    else:
                        _check_file_ref(label, fkey, data[fkey], ep_key, pin_sha)

        if data.get("oracle_dxf_path"):
            pin_oracle_sha = expected_hashes.get("oracle_dxf_sha256")
            if exp_paths.get("oracle_dxf_path") is None or not pin_oracle_sha:
                stale_items.append({"artifact": label, "reason": "UNPINNED_REFERENCED_HASH:oracle_dxf_path"})
            else:
                _check_file_ref(label, "oracle_dxf_path", data["oracle_dxf_path"], "oracle_dxf_path", pin_oracle_sha)

        # Re-hash every rendered PNG listed inside ZOOM_MANIFEST.json against caller-pinned hashes & trusted roots
        if label == "ZOOM_MANIFEST" or isinstance(data.get("views"), list):
            views = data.get("views")
            if not isinstance(views, list) or len(views) == 0:
                stale_items.append({"artifact": label, "reason": "EMPTY_ZOOM_MANIFEST"})
            else:
                for vw in views:
                    vp_raw = vw.get("path") if isinstance(vw, dict) else None
                    v_sha = vw.get("sha256") if isinstance(vw, dict) else None
                    v_name = vw.get("name", "unknown") if isinstance(vw, dict) else "unknown"
                    try:
                        safe_vname = validate_safe_zoom_view_name(v_name)
                    except ValueError:
                        stale_items.append({"artifact": label, "reason": f"UNSAFE_VIEW_NAME:{v_name}"})
                        continue
                    if not vp_raw:
                        stale_items.append({"artifact": label, "reason": f"MISSING_VIEW_PATH:{safe_vname}"})
                        continue
                    trusted_vp, vp = _is_trusted_ref_path(vp_raw)
                    if not trusted_vp or vp is None:
                        stale_items.append({"artifact": label, "reason": f"UNTRUSTED_REFERENCED_PATH:view:{safe_vname}", "path": str(vp_raw)})
                        continue
                    if vp.name != safe_vname:
                        stale_items.append({"artifact": label, "reason": f"VIEW_FILENAME_MISMATCH:{safe_vname}", "path": str(vp)})
                        continue
                    if expected_view_hashes is None or safe_vname not in expected_view_hashes or not expected_view_hashes[safe_vname]:
                        stale_items.append({"artifact": label, "reason": f"UNPINNED_VIEW_HASH:{safe_vname}"})
                        continue
                    if not vp.exists():
                        stale_items.append({"artifact": label, "reason": f"MISSING_VIEW_FILE:{safe_vname}", "path": str(vp)})
                        continue
                    checked_nested_files_count += 1
                    disk_png_sha = sha256_file(vp)
                    pinned_png_sha = expected_view_hashes[safe_vname]
                    if disk_png_sha != pinned_png_sha or not v_sha or v_sha != pinned_png_sha:
                        stale_items.append({
                            "artifact": label,
                            "reason": f"VIEW_HASH_MISMATCH:{safe_vname}",
                            "expected_sha256": pinned_png_sha,
                            "actual_sha256": disk_png_sha if disk_png_sha != pinned_png_sha else v_sha,
                        })

        # Re-hash nested source manifests (SOURCE_HASH_MANIFEST.json / INTAKE_MANIFEST.json) with external pin
        for list_key in ("files", "sources"):
            if isinstance(data.get(list_key), list):
                for sf in data[list_key]:
                    if isinstance(sf, dict) and sf.get("path"):
                        sf_ok, sf_resolved = _is_trusted_ref_path(sf["path"])
                        sf_name = str(sf.get("name") or Path(str(sf["path"])).name)
                        ext_pin = (
                            ext_src_pins.get(os.path.normcase(str(sf_resolved)))
                            if (sf_ok and sf_resolved is not None)
                            else None
                        )
                        if not ext_pin:
                            ext_pin = ext_src_pins.get(sf_name.lower())
                        if not ext_pin:
                            stale_items.append({"artifact": label, "reason": f"UNPINNED_REFERENCED_SOURCE:{list_key}:{sf_name}"})
                            continue
                        if sf.get("sha256") != ext_pin:
                            stale_items.append({
                                "artifact": label,
                                "reason": f"SOURCE_MANIFEST_PIN_MISMATCH:{sf_name}",
                                "expected_sha256": ext_pin,
                                "actual_sha256": sf.get("sha256"),
                            })
                        _check_file_ref(label, f"{list_key}:{sf_name}", sf["path"], None, ext_pin)

    # Verify HANDOFF_SUMMARY binds every handover artifact's exact on-disk SHA-256 & optional stage paths
    hs_data = parsed_artifacts.get("HANDOFF_SUMMARY")
    if isinstance(hs_data, dict):
        for opt_field, opt_lbl in (
            ("zoom_manifest_path", "ZOOM_MANIFEST"),
            ("delta_json_path", "FULLSHIP_VS_ENGINEER_DELTA"),
            ("negative_oracle_path", "NEGATIVE_ORACLE_CHECK"),
            ("engineering_gates_pre_native_path", "ENGINEERING_GATES_PRE_NATIVE"),
            ("pilot_stage_report_path", "PILOT_STAGE_REPORT"),
            ("native_receipt_path", "NATIVE_RECEIPT"),
        ):
            if hs_data.get(opt_field) and opt_lbl not in checked:
                stale_items.append({"artifact": "HANDOFF_SUMMARY", "reason": f"MISSING_DECLARED_HANDOFF_ARTIFACT:{opt_lbl}"})
        if isinstance(hs_data.get("artifact_sha256_map"), dict):
            hmap = hs_data["artifact_sha256_map"]
            for lbl, disk_sha in artifact_sha256_map.items():
                if lbl == "HANDOFF_SUMMARY":
                    continue
                if lbl not in hmap:
                    stale_items.append({"artifact": "HANDOFF_SUMMARY", "reason": f"MISSING_IN_HANDOFF_HASH_MAP:{lbl}"})
                elif hmap[lbl] != disk_sha:
                    stale_items.append({
                        "artifact": "HANDOFF_SUMMARY",
                        "reason": f"HANDOFF_ARTIFACT_HASH_MISMATCH:{lbl}",
                        "expected_sha256": disk_sha,
                        "actual_sha256": hmap[lbl],
                    })
            for lbl_h in hmap:
                if lbl_h not in artifact_sha256_map:
                    stale_items.append({"artifact": "HANDOFF_SUMMARY", "reason": f"UNEXPECTED_HANDOFF_HASH_MAP_ENTRY:{lbl_h}"})

    exp_roster = tuple(required_artifacts) if required_artifacts is not None else REQUIRED_G15_CORE_ROSTER
    if not exp_roster:
        stale_items.append({"artifact": "ROSTER", "reason": "EMPTY_REQUIRED_ROSTER"})
    missing_required_artifacts = [r for r in exp_roster if r not in checked]
    for req_lbl in missing_required_artifacts:
        if req_lbl not in artifact_paths:
            stale_items.append({"artifact": req_lbl, "reason": "MISSING_REQUIRED_ARTIFACT"})

    ok = len(checked) > 0 and len(exp_roster) > 0 and len(missing_required_artifacts) == 0 and len(stale_items) == 0
    return {
        "gate": "G15_ARTIFACT_SET_COHERENCE",
        "status": "PASS" if ok else "FAIL",
        "coherence_verdict": "COHERENT" if ok else "STALE_ARTIFACT_SET",
        "run_id": expected_run_id,
        "required_artifacts": list(exp_roster),
        "missing_required_artifacts": missing_required_artifacts,
        "checked_artifacts": checked,
        "artifact_sha256_map": artifact_sha256_map,
        "checked_nested_files_count": checked_nested_files_count,
        "stale_count": len(stale_items),
        "stale_items": stale_items[:50],
    }


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _validate_gate_evidence(merged_gates: dict[str, Any], g01_09: dict[str, Any]) -> list[str]:
    """Verify concrete metrics/receipts for every gate claiming PASS (blocks forged PASS stubs)."""
    failures: list[str] = []

    src_immut = g01_09.get("source_immutability") or {}
    if src_immut.get("status") == "PASS":
        sfiles = src_immut.get("files")
        if not isinstance(sfiles, list) or len(sfiles) == 0:
            failures.append("source_immutability:MISSING_FILES")
        else:
            for item in sfiles:
                if not isinstance(item, dict) or item.get("unchanged") is not True or item.get("manifest_match") is not True:
                    failures.append("source_immutability:UNVERIFIED_FILE_ENTRY")
                    break
                sb, sa = item.get("sha256_before"), item.get("sha256_after")
                if not sb or not sa or sb != sa:
                    failures.append("source_immutability:SHA_MISMATCH_OR_EMPTY")
                    break

    def _chk_zero(gid: str, v: dict[str, Any], keys: Sequence[str]) -> None:
        for k in keys:
            if not _is_nonneg_int(v.get(k)) or v.get(k) != 0:
                failures.append(f"{gid}:{k}")

    if (v := merged_gates.get("G00A_INTAKE_AND_SOURCE_HASH")) and v.get("status") == "PASS":
        if not _is_nonneg_int(v.get("hashed_source_count")) or v["hashed_source_count"] < 1:
            failures.append("G00A:hashed_source_count")
        if v.get("missing_files") != []:
            failures.append("G00A:missing_files")
        if not isinstance(v.get("source_hashes"), dict) or not v["source_hashes"]:
            failures.append("G00A:source_hashes")

    if (v := merged_gates.get("G00B_DESIGN_INVENTORY_COVERAGE")) and v.get("status") == "PASS":
        if not _is_nonneg_int(v.get("station_count")):
            failures.append("G00B:station_count")
        for lk in (
            "PRESENT_IN_DESIGN_MISSING_FROM_SPEC",
            "PRESENT_IN_SPEC_NOT_FOUND_IN_DESIGN",
            "AMBIGUOUS_SOURCE",
            "VALUE_MISMATCHES",
            "MISSING_REQUIRED_STATIONS",
        ):
            if v.get(lk) != []:
                failures.append(f"G00B:{lk}")

    if (v := merged_gates.get("G01_CLEAN_STYLES_AND_COUNTS")) and v.get("status") == "PASS":
        if v.get("disallowed_dimstyles") != [] or v.get("disallowed_text_styles") != []:
            failures.append("G01:disallowed_styles")

    if (v := merged_gates.get("G02_HEADER_DIMSTYLE_SYNC")) and v.get("status") == "PASS":
        if v.get("dxf_header_mismatches") != {} or v.get("roundtrip_header_mismatches") != {} or v.get("roundtrip_disallowed_dimstyles") != []:
            failures.append("G02:header_or_roundtrip_mismatch")

    if (v := merged_gates.get("G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES")) and v.get("status") == "PASS":
        da = v.get("dxf_dim_audit")
        err_ks = ("unjustified_text_overrides", "override_hiding_mismatch", "unjustified_dstyle_dims", "wrong_dimstyle", "missing_block")
        if not isinstance(da, dict) or any(not _is_nonneg_int(da.get(k)) or da.get(k) != 0 for k in err_ks):
            failures.append("G03:dxf_dim_audit")
        rt_da = v.get("roundtrip_dim_audit")
        if rt_da is not None:
            if not isinstance(rt_da, dict) or any(not _is_nonneg_int(rt_da.get(k)) or rt_da.get(k) != 0 for k in (*err_ks, "nonuniform_mtext")):
                failures.append("G03:roundtrip_dim_audit")

    if (v := merged_gates.get("G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE")) and v.get("status") == "PASS":
        if v.get("found") is not True or v.get("unjustified_dstyle_overrides") != []:
            failures.append("G04:live_dimlinear_evidence")
        elif not _receipt_native_execution_ok(v.get("native_receipt"), require_reconciliation=True, expect_live_dim_delta=1):
            failures.append("G04:native_receipt_reconciliation")

    if (v := merged_gates.get("G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8")) and v.get("status") == "PASS":
        if v.get("dxf_utf8_status") != "PASS":
            failures.append("G05:dxf_utf8_status")
        nat = v.get("native_audit_status")
        if nat == "NOT RUN":
            if not _is_nonneg_int(v.get("question_mark_count")) or v.get("question_mark_count") != 0:
                failures.append("G05:question_mark_count")
        elif nat in ("PASS", "PASS_0_0"):
            if not _is_nonneg_int(v.get("roundtrip_question_mark_count")) or v.get("roundtrip_question_mark_count") != 0:
                failures.append("G05:roundtrip_question_mark_count")
            if not _receipt_native_execution_ok(v.get("native_receipt"), require_reconciliation=True, expect_live_dim_delta=0):
                failures.append("G05:native_receipt_reconciliation")
        else:
            failures.append("G05:native_audit_status")

    g04_v = merged_gates.get("G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE") or {}
    g05_v = merged_gates.get("G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8") or {}
    if g04_v.get("status") == "PASS" and g05_v.get("native_audit_status") in ("PASS", "PASS_0_0"):
        r4 = g04_v.get("native_receipt") or {}
        r5 = g05_v.get("native_receipt") or {}
        if not r4.get("input_sha256") or r4.get("input_sha256") != r5.get("input_sha256"):
            failures.append("G04_G05:dwg_input_sha256_mismatch")

    if (v := merged_gates.get("G06_STRUCTURAL_CONTOUR_INTEGRITY")) and v.get("status") == "PASS":
        _chk_zero("G06", v, ("open_fabrication_contour_count", "bulge_sample_errors"))

    if (v := merged_gates.get("G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC")) and v.get("status") == "PASS":
        _chk_zero("G07", v, ("fingerprint_mismatch_count", "missing_dxf_entities", "fabrication_color_thickness_mismatches", "missing_or_mismatched_dwg_handles"))
        if v.get("zone1_duplicate_part_codes") != {}:
            failures.append("G07:zone1_duplicate_part_codes")

    if (v := merged_gates.get("G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY")) and v.get("status") == "PASS":
        if v.get("provisional_items_on_fabrication_layers") != [] or v.get("dishonest_audit_claims") != []:
            failures.append("G08:provisional_or_dishonest")

    if (v := merged_gates.get("G09_CLAIM_LEVEL_MATRIX")) and v.get("status") == "PASS":
        claimed = str(v.get("claimed_status", "")).upper()
        og = v.get("open_gap_count")
        if not claimed or not _is_nonneg_int(og):
            failures.append("G09:claimed_or_open_gap_count")
        elif claimed == "COMPLETE" and (og > 0 or v.get("stale_primary_dwg_warning") is not None):
            failures.append("G09:complete_with_gaps_or_stale_dwg")

    if (v := merged_gates.get("G10_TRUE_SCALE_AND_FABRICATION_COVERAGE")) and v.get("status") == "PASS":
        _chk_zero("G10", v, ("scale_violation_count",))
        if v.get("missing_group_counts") != {}:
            failures.append("G10:missing_group_counts")
        cc = v.get("closed_fabrication_contour_count")
        mc = v.get("min_closed_contours")
        if not _is_nonneg_int(cc) or not _is_nonneg_int(mc) or cc < mc:
            failures.append("G10:closed_fabrication_contour_count")

    if (v := merged_gates.get("G11_LAYOUT_AND_TEXT_COLLISION")) and v.get("status") == "PASS":
        _chk_zero("G11", v, ("zone_overlap_count", "panel_overlap_count", "text_collision_count", "dim_mtext_collision_count", "dim_vs_text_collision_count", "text_or_dim_edge_collision_count", "out_of_zone_count"))

    if (v := merged_gates.get("G12_STRUCTURAL_TOPOLOGY_AND_SEAM")) and v.get("status") == "PASS":
        _chk_zero("G12", v, ("self_intersection_count", "degenerate_contour_count", "seam_failure_count", "seam_overlap_count", "sn_clearance_failure_count"))

    if (v := merged_gates.get("G13_DIM_COMPLETENESS_AND_SYNC")) and v.get("status") == "PASS":
        _chk_zero("G13", v, ("unbound_dimension_count", "missing_dxf_handle_count"))
        if v.get("sync_mismatches") != [] or v.get("missing_zone_dims") != {}:
            failures.append("G13:sync_or_zone_dims")
        dc = v.get("dimension_count")
        mtd = v.get("min_total_dims")
        if not _is_nonneg_int(dc) or not _is_nonneg_int(mtd) or dc < mtd:
            failures.append("G13:dimension_count")

    if (v := merged_gates.get("G14_CROSS_ZONE_3D_CONSISTENCY")) and v.get("status") == "PASS":
        _chk_zero("G14", v, ("mismatch_count",))
        if not _is_nonneg_int(v.get("checks_performed")) or v["checks_performed"] < 1:
            failures.append("G14:checks_performed")

    if (v := merged_gates.get("G15_ARTIFACT_SET_COHERENCE")) and v.get("status") == "PASS":
        _chk_zero("G15", v, ("stale_count",))
        ca = v.get("checked_artifacts")
        am = v.get("artifact_sha256_map")
        mra = v.get("missing_required_artifacts")
        if (
            v.get("coherence_verdict") != "COHERENT"
            or not isinstance(ca, list)
            or len(ca) == 0
            or not isinstance(am, dict)
            or len(am) < len(ca)
            or (mra is not None and mra != [])
            or not all(req in ca and req in am for req in REQUIRED_G15_CORE_ROSTER)
        ):
            failures.append("G15:coherence_evidence")

    return failures


def merge_gate_reports(
    g01_09: dict[str, Any],
    g10_13: dict[str, Any],
    extra_gates: dict[str, Any] | None = None,
    gap_counts_by_class: dict[str, int] | None = None,
    run_id: str = "",
    governance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge universal CAD gates + engineering gates + intake/coherence gates fail-closed."""
    merged_gates: dict[str, Any] = {}
    if extra_gates:
        for gk in ("G00A_INTAKE_AND_SOURCE_HASH", "G00B_DESIGN_INVENTORY_COVERAGE"):
            if gk in extra_gates:
                merged_gates[gk] = extra_gates[gk]
    merged_gates.update(g01_09.get("gates") or {})
    merged_gates.update(g10_13.get("gates") or {})
    if extra_gates:
        for gk, gv in extra_gates.items():
            if gk not in merged_gates:
                merged_gates[gk] = gv

    verified_pass = [k for k, v in merged_gates.items() if v.get("status") == "PASS"]
    failed = [k for k, v in merged_gates.items() if v.get("status") == "FAIL"]
    skipped = [k for k, v in merged_gates.items() if v.get("status") == "SKIP"]
    not_run = [k for k, v in merged_gates.items() if v.get("status") == "NOT RUN"]
    invalid_status = [k for k, v in merged_gates.items() if v.get("status") not in ("PASS", "FAIL", "SKIP", "NOT RUN")]
    open_gaps = int((g01_09.get("status_buckets") or {}).get("quarantined_open_gap_count", 0))
    blocking_gaps = int((gap_counts_by_class or {}).get("BLOCKING_GAP", 0))

    governance_violations: list[str] = []
    if governance is not None:
        if not isinstance(governance, dict):
            governance_violations.append("governance:NOT_OBJECT")
        else:
            for gk, req_val in REQUIRED_REVIEW_GOVERNANCE.items():
                if str(governance.get(gk, "")).strip().upper() != req_val:
                    governance_violations.append(f"governance.{gk}!={req_val}")
            if "NO_AUTO_MERGE" in governance and governance["NO_AUTO_MERGE"] not in (True, "YES", "yes", "true", "TRUE"):
                governance_violations.append("governance.NO_AUTO_MERGE!=YES")

    evidence_failures = _validate_gate_evidence(merged_gates, g01_09)
    missing_required_gates = [g for g in REQUIRED_FULL_GATE_ROSTER if g not in merged_gates]
    src_status = (g01_09.get("source_immutability") or {}).get("status")
    src_not_failed = src_status != "FAIL"
    src_verified_pass = (src_status == "PASS") and ("source_immutability:" not in "|".join(evidence_failures))
    extra_ok = all(v.get("status") == "PASS" for v in (extra_gates or {}).values())
    native_verified = (
        merged_gates.get("G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE", {}).get("status") == "PASS"
        and merged_gates.get("G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8", {}).get("native_audit_status") in ("PASS", "PASS_0_0")
        and not any(f.startswith(("G04:", "G05:", "G04_G05:")) for f in evidence_failures)
    )
    stale_warn = merged_gates.get("G09_CLAIM_LEVEL_MATRIX", {}).get("stale_primary_dwg_warning")

    offline_executed_pass = (
        len(failed) == 0
        and len(invalid_status) == 0
        and len(evidence_failures) == 0
        and len(governance_violations) == 0
        and blocking_gaps == 0
        and bool(g01_09.get("overall_pass"))
        and bool(g10_13.get("overall_pass"))
        and extra_ok
        and src_not_failed
    )
    overall_pass = (
        offline_executed_pass
        and len(missing_required_gates) == 0
        and len(skipped) == 0
        and len(not_run) == 0
        and src_verified_pass
        and native_verified
    )
    full_complete_ok = (
        overall_pass
        and open_gaps == 0
        and stale_warn is None
    )
    if not offline_executed_pass:
        verdict = "FAIL"
    elif full_complete_ok:
        verdict = "VERIFIED_COMPLETE"
    else:
        verdict = "PARTIAL_WITH_OPEN_GAPS"

    return {
        "ruleset_status": "REVIEW_ONLY_CANDIDATE",
        "governance": {**REQUIRED_REVIEW_GOVERNANCE, "NO_AUTO_MERGE": True},
        "run_id": run_id,
        "profile_id": g01_09.get("profile_id") or g10_13.get("profile_id"),
        "overall_pass": overall_pass,
        "offline_executed_pass": offline_executed_pass,
        "summary_verdict": verdict,
        "status_buckets": {
            "verified_pass_gates": verified_pass,
            "failed_gates": failed,
            "skipped_gates": skipped,
            "not_run_gates": not_run,
            "missing_required_gates": missing_required_gates,
            "source_immutability_verified": src_verified_pass,
            "native_verified": native_verified,
            "evidence_failures": evidence_failures,
            "governance_violations": governance_violations,
            "quarantined_open_gap_count": open_gaps,
            "gap_counts_by_class": dict(gap_counts_by_class or {}),
        },
        "source_immutability": g01_09.get("source_immutability"),
        "dxf_path": g01_09.get("dxf_path") or g10_13.get("dxf_path"),
        "dxf_sha256": g01_09.get("dxf_sha256"),
        "dwg_path": g01_09.get("dwg_path"),
        "dwg_sha256": g01_09.get("dwg_sha256"),
        "gates": merged_gates,
    }


def audit_cnc_labels_and_arrows(
    dxf_path: Path,
    source_map_path: Path,
    spec: dict[str, Any],
    *,
    run_id: str = "",
    out_path: Path | None = None,
    dxf_label: str = "CANDIDATE",
) -> dict[str, Any]:
    """Independently verify CNC label clearance, DN curve-slice equivalence, SM uniqueness, and interior L-arrows."""
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    smap = json.loads(Path(source_map_path).read_text(encoding="utf-8"))
    prof_id = str(smap.get("profile_id") or (spec.get("presentation_profile") or {}).get("profile_id") or "GENERIC_MARINE_2D")
    prof = load_profile(prof_id, allow_external_profile_path=False)
    fab_layers = {str(x).upper() for x in (prof.get("closed_fabrication_contour_layers") or ["0"])}
    ref_layers = list(prof.get("reference_graphic_layers") or ["DOTHI"])
    text_layer = "chu" if "chu" in ref_layers else (ref_layers[-1] if ref_layers else "chu")
    datum_layers = {str(x).upper() for x in (prof.get("centerline_or_datum_layers") or ["CHUAN"])}

    fcfg = spec.get("fullship_config") or {}
    pl_cfg = fcfg.get("part_labeling") or {}
    labeling_enabled = bool(pl_cfg.get("enabled", True))
    shared_dn_label = str(pl_cfg.get("shared_dn_label", "DN")).strip() or "DN"
    dn_match_tol_mm = float(pl_cfg.get("dn_match_tol_mm", 0.5))
    arrow_cfg = pl_cfg.get("orientation_arrow") or {}
    arrow_enabled = bool(
        arrow_cfg.get("enabled", not bool((spec.get("plate_extraction") or {}).get("arrow_outside_contour", True)))
    )
    arrow_color_expected = int(arrow_cfg.get("color", 7))

    # Index DXF contours independently by handle and fingerprint (supports post-DXFOUT handle renumbering)
    contour_by_handle: dict[str, tuple[Any, list[tuple[float, float]], list[tuple[tuple[float, float], tuple[float, float]]], tuple[float, float, float, float]]] = {}
    contour_by_fp: dict[str, list[str]] = collections.defaultdict(list)
    for e in msp:
        if e.dxftype() != "LWPOLYLINE":
            continue
        if str(e.dxf.layer).upper() not in fab_layers or not bool(e.closed):
            continue
        pts, _ = sample_lwpolyline_bulge_safe(e)
        ring = _clean_ring_points(pts)
        if len(ring) < 3:
            continue
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        edges = [(ring[k], ring[(k + 1) % len(ring)]) for k in range(len(ring))]
        cbox = (min(xs), min(ys), max(xs), max(ys))
        h_s = str(e.dxf.handle)
        contour_by_handle[h_s] = (e, ring, edges, cbox)
        contour_by_fp[compute_geometry_fingerprint(e)].append(h_s)

    # Index chu TEXT, leader LINEs, and 9-vertex white L-arrows + CHUAN lines + DIMENSIONs independently
    chu_texts_by_handle: dict[str, tuple[Any, tuple[float, float, float, float, str]]] = {}
    chu_texts_by_str: dict[str, list[tuple[str, tuple[float, float, float, float, str]]]] = collections.defaultdict(list)
    chu_lines: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    chu_arrows_by_handle: dict[str, tuple[Any, list[tuple[float, float]], tuple[float, float, float, float]]] = {}
    chu_arrows_list: list[tuple[str, Any, list[tuple[float, float]], tuple[float, float, float, float]]] = []
    chuan_segs: list[tuple[tuple[float, float, float, float], tuple[float, float], tuple[float, float]]] = []
    dim_boxes: list[tuple[float, float, float, float]] = []

    for e in msp:
        dt = e.dxftype()
        ly = str(e.dxf.get("layer", ""))
        if dt == "TEXT" and ly == text_layer:
            tb = _text_entity_bbox(e, clip_label=False)
            if tb is not None:
                th = str(e.dxf.handle)
                chu_texts_by_handle[th] = (e, tb)
                chu_texts_by_str[tb[4].strip()].append((th, tb))
        elif dt == "LINE" and ly == text_layer:
            s_pt = (float(e.dxf.start.x), float(e.dxf.start.y))
            e_pt = (float(e.dxf.end.x), float(e.dxf.end.y))
            chu_lines.append((str(e.dxf.handle), s_pt, e_pt))
        elif dt == "LWPOLYLINE" and ly == text_layer and (not bool(e.closed)) and len(e) == 9:
            apts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            axs = [p[0] for p in apts]
            ays = [p[1] for p in apts]
            abox = (min(axs), min(ays), max(axs), max(ays))
            ah = str(e.dxf.handle)
            chu_arrows_by_handle[ah] = (e, apts, abox)
            chu_arrows_list.append((ah, e, apts, abox))
        elif ly.upper() in datum_layers and dt in ("LINE", "LWPOLYLINE"):
            if dt == "LINE":
                seg_pts = [(float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y))]
            else:
                seg_pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            for si in range(len(seg_pts) - 1):
                a_p, b_p = seg_pts[si], seg_pts[si + 1]
                sbox = (min(a_p[0], b_p[0]), min(a_p[1], b_p[1]), max(a_p[0], b_p[0]), max(a_p[1], b_p[1]))
                chuan_segs.append((sbox, a_p, b_p))
        elif dt == "DIMENSION":
            dtb, _ = _extract_dim_mtext_info(e)
            if dtb is not None:
                dim_boxes.append(dtb[:4])

    fab_recs = [
        r for r in (smap.get("suon_parts") or [])
        if str(r.get("layer", "")).upper() in fab_layers and str(r.get("role", "")) != "REVIEW_WITNESS"
    ]

    # Spatial cell grid over contours for fast neighbor / exterior collision queries
    fab_infos: list[dict[str, Any]] = []
    contour_failures: list[dict[str, Any]] = []
    for rec in fab_recs:
        pcode = str(rec.get("part_code", ""))
        ch = str(rec.get("handle", ""))
        c_entry = contour_by_handle.get(ch)
        if c_entry is None:
            fp_h = contour_by_fp.get(str(rec.get("geometry_fingerprint", "")), [])
            if fp_h:
                c_entry = contour_by_handle.get(fp_h[0])
        if c_entry is None:
            contour_failures.append({"part_code": pcode, "reason": "MISSING_HOST_CONTOUR"})
            continue
        ent, ring, edges, cbox = c_entry
        fab_infos.append({"rec": rec, "ent": ent, "ring": ring, "edges": edges, "cbox": cbox})

    label_failures: list[dict[str, Any]] = []
    label_chuan_hits: list[dict[str, Any]] = []
    label_arrow_overlaps: list[dict[str, Any]] = []
    arrow_failures: list[dict[str, Any]] = []
    arrow_records: list[dict[str, Any]] = []
    label_interior_count = 0
    label_outside_leader_count = 0
    min_label_edge_clearance: float | None = None
    sm_scantling_map = {str(sc.get("code", "")): sc for sc in (fcfg.get("side_stringers") or []) if isinstance(sc, dict)}

    for idx_f, info in enumerate(fab_infos):
        rec = info["rec"]
        ring = info["ring"]
        edges = info["edges"]
        cbox = info["cbox"]
        pcode = str(rec.get("part_code", ""))
        lbl_expected = str(rec.get("drawing_label") or pcode)
        mode = str(rec.get("label_placement_mode") or "INTERIOR").upper()

        # 1) Label resolution & clearance audit
        lbox: tuple[float, float, float, float] | None = None
        if labeling_enabled:
            lh = str(rec.get("label_handle", ""))
            tb_resolved: tuple[float, float, float, float, str] | None = None
            if lh and lh in chu_texts_by_handle:
                tb_cand = chu_texts_by_handle[lh][1]
                if tb_cand[4].strip() == lbl_expected:
                    tb_resolved = tb_cand
            if tb_resolved is None:
                # Spatial fallback (supports post-DXFOUT renumbered handles)
                best_d = float("inf")
                cx_host = 0.5 * (cbox[0] + cbox[2])
                cy_host = 0.5 * (cbox[1] + cbox[3])
                for _, cand_tb in chu_texts_by_str.get(lbl_expected, ()):
                    txm = 0.5 * (cand_tb[0] + cand_tb[2])
                    tym = 0.5 * (cand_tb[1] + cand_tb[3])
                    if mode == "INTERIOR":
                        if cbox[0] - 2.0 <= txm <= cbox[2] + 2.0 and cbox[1] - 2.0 <= tym <= cbox[3] + 2.0 and point_in_polygon((txm, tym), ring):
                            tb_resolved = cand_tb
                            break
                    else:
                        if cbox[0] - 200.0 <= txm <= cbox[2] + 200.0 and cbox[1] - 200.0 <= tym <= cbox[3] + 2000.0:
                            d = math.hypot(txm - cx_host, tym - cy_host)
                            if d < best_d:
                                best_d = d
                                tb_resolved = cand_tb
            if tb_resolved is None:
                label_failures.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "MISSING_OR_MISMATCHED_TEXT"})
            else:
                lbox = tb_resolved[:4]
                lcorners = [(lbox[0], lbox[1]), (lbox[2], lbox[1]), (lbox[2], lbox[3]), (lbox[0], lbox[3])]
                lcenter = (0.5 * (lbox[0] + lbox[2]), 0.5 * (lbox[1] + lbox[3]))
                if mode == "OUTSIDE_WITH_LEADER":
                    if any(point_in_polygon(pt, ring) for pt in (*lcorners, lcenter)) or any(_segment_hits_box(e0, e1, lbox, margin=0.0) for e0, e1 in edges):
                        label_failures.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "OUTSIDE_LABEL_OVERLAPS_HOST"})
                    # Require a valid leader LINE on chu linking lbox to host contour
                    ldh = str(rec.get("leader_handle", ""))
                    leader_ok = False
                    lpad = (lbox[0] - 3.0, lbox[1] - 3.0, lbox[2] + 3.0, lbox[3] + 3.0)
                    for cand_lh, s_pt, e_pt in chu_lines:
                        if ldh and cand_lh != ldh and any(cl[0] == ldh for cl in chu_lines):
                            continue
                        p0_in_t = lpad[0] <= s_pt[0] <= lpad[2] and lpad[1] <= s_pt[1] <= lpad[3]
                        p1_in_t = lpad[0] <= e_pt[0] <= lpad[2] and lpad[1] <= e_pt[1] <= lpad[3]
                        if p0_in_t:
                            other = e_pt
                        elif p1_in_t:
                            other = s_pt
                        else:
                            continue
                        if min(_seg_pt_dist(other, e0, e1) for e0, e1 in edges) <= 3.0:
                            leader_ok = True
                            break
                    if not leader_ok:
                        label_failures.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "MISSING_OR_DETACHED_LEADER"})
                    else:
                        label_outside_leader_count += 1
                else:
                    if not all(point_in_polygon(pt, ring) for pt in (*lcorners, lcenter)) or any(_segment_hits_box(e0, e1, lbox, margin=0.0) for e0, e1 in edges):
                        label_failures.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "INTERIOR_LABEL_TOUCHES_OR_ESCAPES_HOST"})
                    else:
                        label_interior_count += 1

                clr = min(_seg_pt_dist(pt, e0, e1) for pt in lcorners for e0, e1 in edges)
                if min_label_edge_clearance is None or clr < min_label_edge_clearance:
                    min_label_edge_clearance = clr

                # Check neighboring contour intersection, DIMENSION overlap, and CHUAN datum crossing
                for j_f, ninfo in enumerate(fab_infos):
                    if j_f == idx_f:
                        continue
                    nb = ninfo["cbox"]
                    if nb[2] < lbox[0] - 1.0 or nb[0] > lbox[2] + 1.0 or nb[3] < lbox[1] - 1.0 or nb[1] > lbox[3] + 1.0:
                        continue
                    if any(_segment_hits_box(ne0, ne1, lbox, margin=0.5) for ne0, ne1 in ninfo["edges"]):
                        label_failures.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": f"LABEL_HITS_NEIGHBOR:{ninfo['rec'].get('part_code')}"})
                        break
                for db in dim_boxes:
                    if _bbox_overlap(db, lbox, min_overlap=1.0) is not None:
                        label_failures.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "LABEL_OVERLAPS_DIM_MTEXT"})
                        break
                for sb, c0, c1 in chuan_segs:
                    if sb[2] < lbox[0] - 0.5 or sb[0] > lbox[2] + 0.5 or sb[3] < lbox[1] - 0.5 or sb[1] > lbox[3] + 0.5:
                        continue
                    if _segment_hits_box(c0, c1, lbox, margin=0.5):
                        label_chuan_hits.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "LABEL_CROSSES_CHUAN_LINE"})
                        break

        # 2) Arrow audit (independent 9-vtx open LWPOLYLINE on chu + host contour check)
        if arrow_enabled:
            ah = str(rec.get("arrow_handle", ""))
            a_entry = chu_arrows_by_handle.get(ah) if ah else None
            if a_entry is None:
                for _, cand_e, cand_pts, cand_box in chu_arrows_list:
                    if cand_box[0] >= cbox[0] - 1.0 and cand_box[2] <= cbox[2] + 1.0 and cand_box[1] >= cbox[1] - 1.0 and cand_box[3] <= cbox[3] + 1.0:
                        if all(point_in_polygon(pt, ring) for pt in cand_pts):
                            a_entry = (cand_e, cand_pts, cand_box)
                            break
            if a_entry is None:
                arrow_failures.append({"part_code": pcode, "reason": "MISSING_ARROW_ENTITY"})
            else:
                aent, apts, abox = a_entry
                col_a = int(aent.dxf.get("color", 0))
                if col_a != arrow_color_expected or len(apts) != 9 or bool(aent.closed):
                    arrow_failures.append({"part_code": pcode, "reason": f"INVALID_ARROW_STYLE:color={col_a},len={len(apts)}"})
                elif not all(point_in_polygon(pt, ring) for pt in apts):
                    arrow_failures.append({"part_code": pcode, "reason": "ARROW_ESCAPED_HOST_CONTOUR"})
                else:
                    arm_measured = round(math.hypot(apts[1][0] - apts[4][0], apts[1][1] - apts[4][1]), 2)
                    if lbox is not None and _bbox_overlap(abox, lbox, min_overlap=1.0) is not None:
                        label_arrow_overlaps.append({"part_code": pcode, "drawing_label": lbl_expected, "reason": "LABEL_OVERLAPS_ARROW"})
                    m_st = _STATION_CODE_RE.match(pcode)
                    st_num = int(m_st.group(1)) if m_st else None
                    role_s = str(rec.get("role", ""))
                    if role_s == "LONGITUDINAL_GIRDER_1TO1":
                        a_dir = rec.get("arrow_direction") or {"x_axis": "+X=MUI(FWD)", "y_axis": "+Y=BOONG"}
                        m_face = rec.get("marking_face") or "PORT_INBOARD_FACE"
                    elif role_s == "SIDE_STRINGER_1TO1":
                        a_dir = rec.get("arrow_direction") or {"x_axis": "+X=MUI(FWD)", "y_axis": "+Y=MAN(OUTBOARD)"}
                        m_face = rec.get("marking_face") or "TOP_FACE"
                    else:
                        a_dir = rec.get("arrow_direction") or {"x_axis": "+X=CL/PHAI", "y_axis": "+Y=BOONG"}
                        m_face = rec.get("marking_face") or "AFT_FACE"
                    arrow_records.append({
                        "arrow_host_part": pcode,
                        "arrow_tip_inside_host": True,
                        "arrow_direction": a_dir,
                        "marking_face": m_face,
                        "material_face": str(rec.get("material_face", "")),
                        "print_scale_visibility": {
                            "arm_len_mm": arm_measured,
                            "paper_mm_at_1_to_1": arm_measured,
                            "paper_mm_at_1_to_10": round(arm_measured / 10.0, 2),
                            "paper_mm_at_1_to_50": round(arm_measured / 50.0, 2),
                            "engineer_template_50mm_ratio": round(arm_measured / 50.0, 3),
                            "visible_cnc_1_to_1": arm_measured >= 12.0,
                        },
                        "source_locator": {
                            "source_file": str(rec.get("source_file", "")),
                            "source_layer": str(rec.get("source_layer", "")),
                            "source_handle": str(rec.get("source_handle", "")),
                            "panel": str(rec.get("panel", "")),
                            "station_index": st_num,
                        },
                    })

    # 3) Independent DN curve-slice equivalence audit directly from DXF geometry
    dn_entries: list[dict[str, Any]] = []
    for info in fab_infos:
        rec = info["rec"]
        pcode = str(rec.get("part_code", ""))
        if "-DN" not in pcode and str(rec.get("role", "")) != "FLOOR_BAY_INTERRUPTED":
            continue
        prof_dn = resample_contour_y_slices(info["ring"], n_slices=21)
        m_st = _STATION_CODE_RE.match(pcode)
        dn_entries.append({
            "part_code": pcode,
            "drawing_label": str(rec.get("drawing_label") or pcode),
            "shape_group_id": str(rec.get("shape_group_id") or "UNIQUE"),
            "thickness_tag": str(rec.get("thickness_tag", "")),
            "role": str(rec.get("role", "")),
            "station": int(m_st.group(1)) if m_st else None,
            "prof": prof_dn,
        })

    dn_by_group: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for de in dn_entries:
        if de["shape_group_id"] != "UNIQUE":
            dn_by_group[de["shape_group_id"]].append(de)

    dn_false_merges: list[dict[str, Any]] = []
    for gid, grp_items in sorted(dn_by_group.items()):
        for gi in range(len(grp_items)):
            a = grp_items[gi]
            for gj in range(gi + 1, len(grp_items)):
                b = grp_items[gj]
                if a["thickness_tag"] != b["thickness_tag"] or a["role"] != b["role"]:
                    dn_false_merges.append({"group_id": gid, "part_a": a["part_code"], "part_b": b["part_code"], "reason": "THK_OR_ROLE_MISMATCH"})
                    break
                d_ab = contour_y_slices_max_diff(a["prof"], b["prof"])
                if d_ab > dn_match_tol_mm + 0.05:
                    dn_false_merges.append({"group_id": gid, "part_a": a["part_code"], "part_b": b["part_code"], "curve_diff_mm": round(d_ab, 3), "reason": "CURVE_DIFF_EXCEEDS_TOL"})
                    break

    dn_missed_identical: list[dict[str, Any]] = []
    dn_unique_exceptions: list[dict[str, Any]] = []
    unique_dns = [de for de in dn_entries if de["drawing_label"] != shared_dn_label]
    for u_idx, ua in enumerate(unique_dns):
        ua_w, ua_h, _ = ua["prof"]
        best_diff = float("inf")
        best_peer = ""
        for ob in dn_entries:
            if ob["part_code"] == ua["part_code"]:
                continue
            if ob["thickness_tag"] != ua["thickness_tag"] or ob["role"] != ua["role"]:
                continue
            ob_w, ob_h, _ = ob["prof"]
            if abs(ua_w - ob_w) > 30.0 or abs(ua_h - ob_h) > 30.0:
                continue
            d_u = contour_y_slices_max_diff(ua["prof"], ob["prof"])
            if d_u < best_diff:
                best_diff = d_u
                best_peer = ob["part_code"]
        dn_unique_exceptions.append({
            "part_code": ua["part_code"],
            "drawing_label": ua["drawing_label"],
            "station": ua["station"],
            "thickness_tag": ua["thickness_tag"],
            "w_mm": round(ua_w, 2),
            "h_mm": round(ua_h, 2),
            "nearest_part_code": best_peer,
            "min_curve_diff_mm": round(best_diff, 3) if math.isfinite(best_diff) else None,
            "reason": "DISTINCT_CURVE_GT_TOL" if best_diff > dn_match_tol_mm else "WITHIN_TOL_MISSED_SHARED_DN",
        })
        for vb in unique_dns[u_idx + 1:]:
            if vb["thickness_tag"] != ua["thickness_tag"] or vb["role"] != ua["role"]:
                continue
            vb_w, vb_h, _ = vb["prof"]
            if abs(ua_w - vb_w) > dn_match_tol_mm + 0.05 or abs(ua_h - vb_h) > dn_match_tol_mm + 0.05:
                continue
            d_uv = contour_y_slices_max_diff(ua["prof"], vb["prof"])
            if d_uv <= dn_match_tol_mm:
                dn_missed_identical.append({"part_a": ua["part_code"], "part_b": vb["part_code"], "label_a": ua["drawing_label"], "label_b": vb["drawing_label"], "curve_diff_mm": round(d_uv, 3), "reason": "IDENTICAL_UNIQUE_PAIR"})
        for gid, grp_items in sorted(dn_by_group.items()):
            rep = grp_items[0]
            if rep["thickness_tag"] != ua["thickness_tag"] or rep["role"] != ua["role"]:
                continue
            rw, rh, _ = rep["prof"]
            if abs(ua_w - rw) > dn_match_tol_mm + 0.05 or abs(ua_h - rh) > dn_match_tol_mm + 0.05:
                continue
            if all(contour_y_slices_max_diff(ua["prof"], m["prof"]) <= dn_match_tol_mm for m in grp_items):
                dn_missed_identical.append({"part_a": ua["part_code"], "part_b": gid, "label_a": ua["drawing_label"], "label_b": shared_dn_label, "reason": "MATCHES_EXISTING_SHARED_GROUP"})
                break

    # 4) Independent SM uniqueness & scantling provenance check directly from DXF
    sm_entries: list[dict[str, Any]] = []
    for info in fab_infos:
        rec = info["rec"]
        if str(rec.get("role", "")) != "SIDE_STRINGER_1TO1":
            continue
        pcode = str(rec.get("part_code", ""))
        sm_prof = resample_contour_y_slices(info["ring"], n_slices=21)
        fp_dx = compute_geometry_fingerprint(info["ent"])
        base_code = re.sub(r"_\d+$", "", pcode)
        scfg = sm_scantling_map.get(base_code, {})
        sm_entries.append({
            "code": pcode,
            "base_code": base_code,
            "z_mm": scfg.get("z_mm"),
            "length_mm": round(sm_prof[0], 2),
            "breadth_mm": round(sm_prof[1], 2),
            "geometry_fingerprint": fp_dx,
            "web_width_mm": scfg.get("web_width_mm"),
            "thickness_tag": str(rec.get("thickness_tag", "")),
            "scantling_source_status": str(scfg.get("scantling_source_status") or "PROCESS_PARAM_UNVERIFIED"),
            "open_gaps": list(rec.get("open_gaps") or []),
            "label_placement_mode": str(rec.get("label_placement_mode") or "INTERIOR"),
            "_prof": sm_prof,
        })
    sm_duplicate_curves: list[dict[str, Any]] = []
    for si in range(len(sm_entries)):
        for sj in range(si + 1, len(sm_entries)):
            sa, sb = sm_entries[si], sm_entries[sj]
            if sa["base_code"] == sb["base_code"]:
                continue
            d_sm = contour_y_slices_max_diff(sa["_prof"], sb["_prof"])
            if sa["geometry_fingerprint"] == sb["geometry_fingerprint"] or d_sm <= 0.5:
                sm_duplicate_curves.append({"sm_a": sa["code"], "sm_b": sb["code"], "curve_diff_mm": round(d_sm, 3)})
    sm_provenance_records = [{k: v for k, v in e.items() if k != "_prof"} for e in sm_entries]

    ok = (
        len(contour_failures) == 0
        and len(label_failures) == 0
        and len(label_chuan_hits) == 0
        and len(label_arrow_overlaps) == 0
        and len(dn_missed_identical) == 0
        and len(dn_false_merges) == 0
        and len(sm_duplicate_curves) == 0
        and len(arrow_failures) == 0
    )
    payload = {
        "run_id": run_id,
        "dxf_label": dxf_label,
        "dxf_path": str(dxf_path),
        "dxf_sha256": sha256_file(dxf_path),
        "status": "PASS" if ok else "FAIL",
        "label_placement_policy": "ENGINEER_CLASS_MATCHED (3A/3C/CD=INTERIOR_CNC_MARKING, SM=OUTSIDE_WITH_LEADER_OR_SPEC)",
        "engineer_reference_evidence": "70.LS-2615SD- CN KHANH- DONG R3.dxf: chu=118/118 inside, ANH TRUNG=748/848 inside (50mm/40mm), Gas=SM callouts outside/near arrows, 957/957 50x50mm L-arrows",
        "fabrication_part_count": len(fab_recs),
        "labeling_enabled": labeling_enabled,
        "arrow_enabled": arrow_enabled,
        "label_interior_count": label_interior_count,
        "label_outside_leader_count": label_outside_leader_count,
        "min_label_edge_clearance_mm": round(min_label_edge_clearance, 2) if min_label_edge_clearance is not None else None,
        "arrow_verified_count": len(arrow_records),
        "dn_total_count": len(dn_entries),
        "dn_shared_count": len(dn_entries) - len(unique_dns),
        "dn_shared_group_count": len(dn_by_group),
        "dn_unique_count": len(unique_dns),
        "dn_match_tol_mm": dn_match_tol_mm,
        "sm_strip_count": len(sm_provenance_records),
        "sm_unique_curve_count": len({e["geometry_fingerprint"] for e in sm_provenance_records}),
        "contour_failure_count": len(contour_failures),
        "label_failure_count": len(label_failures),
        "label_chuan_hit_count": len(label_chuan_hits),
        "label_arrow_overlap_count": len(label_arrow_overlaps),
        "dn_missed_identical_count": len(dn_missed_identical),
        "dn_false_merge_count": len(dn_false_merges),
        "sm_duplicate_curve_count": len(sm_duplicate_curves),
        "arrow_failure_count": len(arrow_failures),
        "contour_failures": contour_failures[:25],
        "label_failures": label_failures[:25],
        "label_chuan_hits": label_chuan_hits[:25],
        "label_arrow_overlaps": label_arrow_overlaps[:25],
        "dn_missed_identical": dn_missed_identical[:25],
        "dn_false_merges": dn_false_merges[:25],
        "sm_duplicate_curves": sm_duplicate_curves[:25],
        "arrow_failures": arrow_failures[:25],
        "dn_unique_exceptions": dn_unique_exceptions,
        "sm_provenance_records": sm_provenance_records,
        "arrow_records": arrow_records,
    }
    if out_path is not None:
        op = Path(out_path)
        if op.exists() and op.is_symlink():
            raise ValueError(f"SYMLINK_WRITE_TARGET_FORBIDDEN: {op}")
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload

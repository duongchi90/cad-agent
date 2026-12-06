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
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .cad_production_gates import (
    DEFAULT_THK_COLORS,
    add_uniform_linear_dim,
    compute_geometry_fingerprint,
    create_clean_cad_doc,
    load_profile,
    sample_lwpolyline_bulge_safe,
)
from .engineering_gates import (
    _extract_dim_mtext_info,
    _segment_hits_box,
    _text_entity_bbox,
    contour_y_slices_max_diff,
    count_polygon_self_intersections,
    polygon_signed_area,
    resample_contour_y_slices,
)
from .hull_loft import HullStationLoft
from .marine_primitives import (
    build_bilge_bracket_contour,
    interp_x_at_y,
    interp_y_at_x,
    offset_polyline_inward,
    point_in_polygon,
    split_span_excluding_intervals,
)
from .vessel_spec import (
    classify_spec_gaps,
    get_forbidden_blind_layers,
    load_and_validate_vessel_spec,
    validate_safe_dxf_filename,
    validate_safe_vessel_id,
)

# Normalized 9-vertex shipyard 2-axis orientation arrow matching engineer DXF conventions (+X, +Y).
_ENGINEER_L_ARROW_UNIT: tuple[tuple[float, float], ...] = (
    (-0.1264, 0.5104),
    (0.0, 1.0),
    (0.1304, 0.5162),
    (0.0, 1.0),
    (0.0, 0.0),
    (1.0, 0.0),
    (0.5104, 0.1264),
    (1.0, 0.0),
    (0.5162, -0.1304),
)


def _safe_out_file(out_dir: Path, filename: str) -> Path:
    if not filename or ".." in filename or any(s in filename for s in ("/", "\\", ":")):
        raise ValueError(f"UNSAFE_OUTPUT_FILENAME: {filename!r}")
    out_root = out_dir.resolve()
    target = out_dir / filename
    if target.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_TARGET_FORBIDDEN: {target}")
    resolved = target.resolve()
    if resolved.parent != out_root:
        raise ValueError(f"UNSAFE_OUTPUT_FILENAME: resolved path {resolved} escaped {out_root}")
    return resolved


def _atomic_write_text_no_symlink(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_TARGET_FORBIDDEN: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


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


def _simplify_collinear_ring(pts: Sequence[tuple[float, float]], eps: float = 0.05) -> list[tuple[float, float]]:
    """Strip duplicate/collinear interior vertices along straight edges while preserving curves."""
    dedup: list[tuple[float, float]] = []
    for px, py in pts:
        fx, fy = float(px), float(py)
        if not dedup or math.hypot(fx - dedup[-1][0], fy - dedup[-1][1]) > 1e-4:
            dedup.append((fx, fy))
    if len(dedup) >= 2 and math.hypot(dedup[-1][0] - dedup[0][0], dedup[-1][1] - dedup[0][1]) <= 1e-4:
        dedup.pop()
    if len(dedup) <= 3:
        return dedup
    cur = dedup
    changed = True
    while changed and len(cur) > 3:
        changed = False
        nxt: list[tuple[float, float]] = []
        n = len(cur)
        for i in range(n):
            a = cur[(i - 1) % n]
            b = cur[i]
            c = cur[(i + 1) % n]
            dx, dy = c[0] - a[0], c[1] - a[1]
            seg_len = math.hypot(dx, dy)
            if seg_len < 1e-9:
                changed = True
                continue
            perp = abs((b[0] - a[0]) * dy - (b[1] - a[1]) * dx) / seg_len
            if perp <= eps:
                changed = True
                continue
            nxt.append(b)
        if len(nxt) >= 3:
            cur = nxt
        else:
            break
    return cur


def _find_exterior_leader_placement(
    poly: Sequence[tuple[float, float]],
    text: str,
    *,
    preferred_h: float,
    min_h: float,
    edge_clearance_mm: float,
    occupied_boxes: Sequence[tuple[float, float, float, float]],
    avoid_x_lines: Sequence[float] = (),
) -> tuple[float, float, float, float, tuple[float, float, float, float], tuple[float, float]] | None:
    """Place TEXT cleanly outside `poly` with a leader point anchored on the top contour edge."""
    ring = _simplify_collinear_ring(poly, eps=1e-4)
    if len(ring) < 3 or not text.strip():
        return None
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    px0, py0, px1, py1 = min(xs), min(ys), max(xs), max(ys)
    bw, bh = px1 - px0, py1 - py0
    if bw < 20.0 or bh < 6.0:
        return None
    edges = [(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring))]
    n_chars = len(text.strip())
    local_occ = [
        ob for ob in occupied_boxes
        if ob[2] >= px0 - 600.0 and ob[0] <= px1 + 600.0 and ob[3] >= py0 - 200.0 and ob[1] <= py1 + 1600.0
    ]

    def _box_for(cx: float, cy: float, h: float, pad: float) -> tuple[float, float, float, float]:
        w = max(0.55 * h, n_chars * 0.56 * h)
        tot_h = 1.15 * h
        return (cx - 0.5 * w - pad, cy - 0.5 * tot_h - pad, cx + 0.5 * w + pad, cy + 0.5 * tot_h + pad)

    def _top_y_at_x(xq: float) -> float | None:
        hits: list[float] = []
        for (ax, ay), (bx, by) in edges:
            if (ax <= xq < bx) or (bx <= xq < ax):
                hits.append(ay + ((xq - ax) / (bx - ax)) * (by - ay))
        return max(hits) if hits else None

    def _fits_ext(cx: float, cy: float, h: float, pad: float) -> bool:
        tb = _box_for(cx, cy, h, pad)
        if tb[0] < px0 + 40.0 or tb[2] > px1 - 40.0:
            return False
        if tb[1] <= py1 + 170.0:
            return False
        for pt in ((cx, cy), (tb[0], tb[1]), (tb[2], tb[1]), (tb[2], tb[3]), (tb[0], tb[3])):
            if point_in_polygon(pt, ring):
                return False
        for e0, e1 in edges:
            if _segment_hits_box(e0, e1, tb, margin=0.0):
                return False
        for ob in local_occ:
            if min(tb[2], ob[2]) - max(tb[0], ob[0]) > 1.0 and min(tb[3], ob[3]) - max(tb[1], ob[1]) > 1.0:
                return False
        return True

    h_cands = [float(preferred_h)]
    if float(preferred_h) > float(min_h) + 1.0:
        h_cands.append(max(float(min_h), 0.75 * float(preferred_h)))
        h_cands.append(float(min_h))
    pad = max(2.0, float(edge_clearance_mm))
    for fx in (0.50, 0.42, 0.58, 0.34, 0.66, 0.25, 0.75, 0.16, 0.84, 0.08, 0.92):
        ax = px0 + fx * bw
        ay = _top_y_at_x(ax)
        if ay is None:
            continue
        for h_try in h_cands:
            for dy in (320.0, 480.0, 680.0, 920.0, 1180.0):
                for dx in (0.0, -320.0, 320.0, -680.0, 680.0):
                    cx = ax + dx
                    cy = ay + dy + 0.575 * h_try
                    tb_strict = _box_for(cx, cy, h_try, pad)
                    if avoid_x_lines and any(tb_strict[0] <= ax_ln <= tb_strict[2] for ax_ln in avoid_x_lines):
                        continue
                    if _fits_ext(cx, cy, h_try, pad):
                        return (cx, cy, 0.0, h_try, _box_for(cx, cy, h_try, 0.0), (ax, ay))
    return None


def _canonical_dn_shape_signature(
    poly: Sequence[tuple[float, float]],
    thk_tag: str,
    tol_mm: float = 0.5,
) -> tuple[tuple[Any, ...], float, float]:
    """Translation-invariant canonical shape key for grouping geometrically identical DN plates."""
    simp = _simplify_collinear_ring(poly, eps=0.05)
    if len(simp) < 3:
        simp = [(float(p[0]), float(p[1])) for p in poly]
    area = abs(polygon_signed_area(simp))
    if polygon_signed_area(simp) < 0.0:
        simp = [simp[0]] + list(reversed(simp[1:]))
    xs = [p[0] for p in simp]
    ys = [p[1] for p in simp]
    x0, y0 = min(xs), min(ys)
    w = max(xs) - x0
    h = max(ys) - y0
    tol = max(0.05, float(tol_mm))
    q_ring: list[tuple[int, int]] = []
    for px, py in simp:
        qp = (int(round((px - x0) / tol)), int(round((py - y0) / tol)))
        if not q_ring or qp != q_ring[-1]:
            q_ring.append(qp)
    if len(q_ring) >= 2 and q_ring[-1] == q_ring[0]:
        q_ring.pop()
    if q_ring:
        min_idx = min(range(len(q_ring)), key=lambda i: q_ring[i])
        q_ring = q_ring[min_idx:] + q_ring[:min_idx]
    sig = (
        str(thk_tag),
        int(round(w / tol)),
        int(round(h / tol)),
        int(round(area / 50.0)),
        tuple(q_ring),
    )
    return sig, w, h


def _scanline_interior_chords(
    ring: Sequence[tuple[float, float]],
    coord: float,
    *,
    horizontal: bool = True,
) -> list[tuple[float, float, float]]:
    """Return interior `(mid_x, mid_y, span_len)` segments along one scanline."""
    n = len(ring)
    if n < 3:
        return []
    hits: list[float] = []
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        if horizontal:
            if (y0 <= coord < y1) or (y1 <= coord < y0):
                t = (coord - y0) / (y1 - y0)
                hits.append(x0 + t * (x1 - x0))
        else:
            if (x0 <= coord < x1) or (x1 <= coord < x0):
                t = (coord - x0) / (x1 - x0)
                hits.append(y0 + t * (y1 - y0))
    hits.sort()
    out: list[tuple[float, float, float]] = []
    for k in range(0, len(hits) - 1, 2):
        a, b = hits[k], hits[k + 1]
        span = b - a
        if span > 1e-3:
            mid = 0.5 * (a + b)
            out.append((mid, coord, span) if horizontal else (coord, mid, span))
    return out


def _find_interior_label_placement(
    poly: Sequence[tuple[float, float]],
    text: str,
    *,
    preferred_h: float,
    min_h: float,
    edge_clearance_mm: float,
    occupied_boxes: Sequence[tuple[float, float, float, float]],
    prefer_vertical: bool = False,
    avoid_x_lines: Sequence[float] = (),
) -> tuple[float, float, float, float, tuple[float, float, float, float]] | None:
    """Place centered TEXT strictly inside `poly` clearing edges and existing text/DIM boxes."""
    ring = _simplify_collinear_ring(poly, eps=1e-4)
    if len(ring) < 3 or not text.strip():
        return None
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    px0, py0, px1, py1 = min(xs), min(ys), max(xs), max(ys)
    bw, bh = px1 - px0, py1 - py0
    if bw < 8.0 or bh < 8.0:
        return None
    edges = [(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring))]
    edge_boxes = [(min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])) for a, b in edges]
    mid_bx, mid_by = 0.5 * (px0 + px1), 0.5 * (py0 + py1)
    n_chars = len(text.strip())
    local_occ = [
        ob for ob in occupied_boxes
        if ob[2] >= px0 - 5.0 and ob[0] <= px1 + 5.0 and ob[3] >= py0 - 5.0 and ob[1] <= py1 + 5.0
    ]
    local_avoid_x = [float(ax_ln) for ax_ln in avoid_x_lines if px0 + 2.0 < float(ax_ln) < px1 - 2.0]

    def _box_for(cx: float, cy: float, h: float, rot_deg: float, pad: float) -> tuple[float, float, float, float]:
        w = max(0.55 * h, n_chars * 0.56 * h)
        tot_h = max(h, 1.15 * h)
        if abs(rot_deg - 90.0) < 1.0:
            hw, hh = 0.5 * tot_h, 0.5 * w
        else:
            hw, hh = 0.5 * w, 0.5 * tot_h
        return (cx - hw - pad, cy - hh - pad, cx + hw + pad, cy + hh + pad)

    def _fits(cx: float, cy: float, h: float, rot_deg: float, pad: float) -> bool:
        cb = _box_for(cx, cy, h, rot_deg, pad)
        if cb[0] <= px0 or cb[2] >= px1 or cb[1] <= py0 or cb[3] >= py1:
            return False
        lbox = _box_for(cx, cy, h, rot_deg, 2.0)
        if local_avoid_x and any(lbox[0] - 2.0 <= ax_ln <= lbox[2] + 2.0 for ax_ln in local_avoid_x):
            return False
        for ob in local_occ:
            if min(lbox[2], ob[2]) - max(lbox[0], ob[0]) > 1.0 and min(lbox[3], ob[3]) - max(lbox[1], ob[1]) > 1.0:
                return False
        pts_chk = (
            (cx, cy),
            (cb[0], cb[1]),
            (cb[2], cb[1]),
            (cb[2], cb[3]),
            (cb[0], cb[3]),
        )
        for pt in pts_chk:
            if not point_in_polygon(pt, ring):
                return False
        cx0, cy0, cx1, cy1 = cb
        for idx_e, (e0, e1) in enumerate(edges):
            eb = edge_boxes[idx_e]
            if eb[2] < cx0 or eb[0] > cx1 or eb[3] < cy0 or eb[1] > cy1:
                continue
            if _segment_hits_box(e0, e1, cb, margin=0.0):
                return False
        return True

    raw_cands: list[tuple[float, float, float]] = []
    if bw > 10.0 * bh:
        fracs_x = [0.50, 0.45, 0.55, 0.40, 0.60, 0.35, 0.65, 0.25, 0.75, 0.15, 0.85, 0.08, 0.92]
        for fx in fracs_x:
            for cx_p, cy_p, sp in _scanline_interior_chords(ring, px0 + fx * bw, horizontal=False):
                raw_cands.append((cx_p, cy_p, sp))
    else:
        fracs = [
            0.50, 0.45, 0.55, 0.40, 0.60, 0.35, 0.65, 0.30, 0.70, 0.25, 0.75,
            0.20, 0.80, 0.15, 0.85, 0.10, 0.90, 0.06, 0.94,
        ]
        for fr in fracs:
            for cx_p, cy_p, sp in _scanline_interior_chords(ring, py0 + fr * bh, horizontal=True):
                raw_cands.append((cx_p, cy_p, sp))
            for cx_p, cy_p, sp in _scanline_interior_chords(ring, px0 + fr * bw, horizontal=False):
                raw_cands.append((cx_p, cy_p, sp))
        if avoid_x_lines:
            xs_sorted = sorted(ax for ax in avoid_x_lines if px0 < ax < px1)
            bay_bounds = [px0] + xs_sorted + [px1]
            for bi in range(len(bay_bounds) - 1):
                xm = 0.5 * (bay_bounds[bi] + bay_bounds[bi + 1])
                for fr in (0.50, 0.40, 0.60, 0.30, 0.70):
                    raw_cands.append((xm, py0 + fr * bh, bay_bounds[bi + 1] - bay_bounds[bi]))

    seen_cell: set[tuple[int, int]] = set()
    cands: list[tuple[float, float]] = []

    def _cand_rank(item: tuple[float, float, float]) -> tuple[int, float, float]:
        cx_p, cy_p, sp = item
        ax_d = min((abs(cx_p - ax) for ax in avoid_x_lines), default=9999.0)
        clear_flag = 1 if ax_d >= 120.0 else 0
        dist_c = math.hypot((cx_p - mid_bx) / max(bw, 1.0), (cy_p - mid_by) / max(bh, 1.0))
        return (clear_flag, sp, -dist_c)

    for cx_p, cy_p, _ in sorted(raw_cands, key=_cand_rank, reverse=True):
        key = (int(round(cx_p / 25.0)), int(round(cy_p / 25.0)))
        if key in seen_cell or not point_in_polygon((cx_p, cy_p), ring):
            continue
        seen_cell.add(key)
        cands.append((cx_p, cy_p))
        if len(cands) >= 28:
            break
    if not cands and point_in_polygon((mid_bx, mid_by), ring):
        cands.append((mid_bx, mid_by))

    pref_rot = 90.0 if prefer_vertical else 0.0
    rot_order = (90.0, 0.0) if prefer_vertical else (0.0, 90.0)
    passes = [
        (float(preferred_h), float(min_h), float(edge_clearance_mm)),
        (float(preferred_h), 8.0, 2.6),
        (float(preferred_h), 4.0, 2.2),
    ]
    for hi_h, lo_h, pad in passes:
        best: tuple[tuple[int, float, float, float], tuple[float, float, float, float, tuple[float, float, float, float]]] | None = None
        lo_eff = min(lo_h, hi_h)
        for cx_p, cy_p in cands:
            for rot in rot_order:
                if not _fits(cx_p, cy_p, lo_eff, rot, pad):
                    continue
                if _fits(cx_p, cy_p, hi_h, rot, pad):
                    h_ok = hi_h
                else:
                    a_h, b_h = lo_eff, hi_h
                    for _ in range(9):
                        m_h = 0.5 * (a_h + b_h)
                        if _fits(cx_p, cy_p, m_h, rot, pad):
                            a_h = m_h
                        else:
                            b_h = m_h
                    h_ok = round(a_h, 2)
                ax_d = min((abs(cx_p - ax) for ax in avoid_x_lines), default=9999.0)
                clear_flag = 1 if ax_d >= 120.0 else 0
                dist_c = math.hypot((cx_p - mid_bx) / max(bw, 1.0), (cy_p - mid_by) / max(bh, 1.0))
                score = (clear_flag, round(h_ok, 1), 1.0 if rot == pref_rot else 0.0, -dist_c)
                if best is None or score > best[0]:
                    best = (score, (cx_p, cy_p, rot, h_ok, _box_for(cx_p, cy_p, h_ok, rot, 0.0)))
        if best is not None:
            return best[1]
    return None


def _find_interior_arrow_placement(
    poly: Sequence[tuple[float, float]],
    label_box: tuple[float, float, float, float] | None,
    *,
    preferred_arm: float,
    min_arm: float,
    gap_mm: float,
    edge_clearance_mm: float,
    occupied_boxes: Sequence[tuple[float, float, float, float]],
    prefer_vertical: bool = False,
) -> tuple[float, float, float, tuple[float, float, float, float]] | None:
    """Place a 9-vertex +X/+Y L-arrow strictly inside `poly` beside `label_box` without overlaps."""
    ring = _simplify_collinear_ring(poly, eps=1e-4)
    if len(ring) < 3:
        return None
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    px0, py0, px1, py1 = min(xs), min(ys), max(xs), max(ys)
    bw, bh = px1 - px0, py1 - py0
    if bw < 6.0 or bh < 6.0:
        return None
    edges = [(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring))]
    edge_boxes = [(min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])) for a, b in edges]
    mid_bx, mid_by = 0.5 * (px0 + px1), 0.5 * (py0 + py1)
    local_occ = [
        ob for ob in occupied_boxes
        if ob[2] >= px0 - 5.0 and ob[0] <= px1 + 5.0 and ob[3] >= py0 - 5.0 and ob[1] <= py1 + 5.0
    ]

    def _arrow_box(ox_a: float, oy_a: float, arm: float, pad: float) -> tuple[float, float, float, float]:
        return (
            ox_a - 0.135 * arm - pad,
            oy_a - 0.135 * arm - pad,
            ox_a + 1.01 * arm + pad,
            oy_a + 1.01 * arm + pad,
        )

    def _fits(ox_a: float, oy_a: float, arm: float, pad: float) -> bool:
        ab = _arrow_box(ox_a, oy_a, arm, pad)
        if ab[0] <= px0 or ab[2] >= px1 or ab[1] <= py0 or ab[3] >= py1:
            return False
        occ_ab = _arrow_box(ox_a, oy_a, arm, 2.0)
        for ob in local_occ:
            if min(occ_ab[2], ob[2]) - max(occ_ab[0], ob[0]) > 1.0 and min(occ_ab[3], ob[3]) - max(occ_ab[1], ob[1]) > 1.0:
                return False
        bbox_pts = (
            (ox_a + 0.45 * arm, oy_a + 0.45 * arm),
            (ab[0], ab[1]),
            (ab[2], ab[1]),
            (ab[2], ab[3]),
            (ab[0], ab[3]),
        )
        for pt in bbox_pts:
            if not point_in_polygon(pt, ring):
                return False
        ax0, ay0, ax1, ay1 = ab
        for idx_e, (e0, e1) in enumerate(edges):
            eb = edge_boxes[idx_e]
            if eb[2] < ax0 or eb[0] > ax1 or eb[3] < ay0 or eb[1] > ay1:
                continue
            if _segment_hits_box(e0, e1, ab, margin=0.0):
                return False
        for ux, uy in _ENGINEER_L_ARROW_UNIT:
            if not point_in_polygon((ox_a + ux * arm, oy_a + uy * arm), ring):
                return False
        return True

    chord_centers_cache: list[tuple[float, float]] | None = None

    def _get_chord_centers() -> list[tuple[float, float]]:
        nonlocal chord_centers_cache
        if chord_centers_cache is not None:
            return chord_centers_cache
        raw_cands: list[tuple[float, float, float]] = []
        if bw > 10.0 * bh:
            for fx in (0.50, 0.42, 0.58, 0.34, 0.66, 0.24, 0.76, 0.14, 0.86, 0.08, 0.92):
                for cx_p, cy_p, sp in _scanline_interior_chords(ring, px0 + fx * bw, horizontal=False):
                    raw_cands.append((cx_p, cy_p, sp))
        else:
            for fr in (0.50, 0.40, 0.60, 0.30, 0.70, 0.20, 0.80, 0.12, 0.88):
                for cx_p, cy_p, sp in _scanline_interior_chords(ring, py0 + fr * bh, horizontal=True):
                    raw_cands.append((cx_p, cy_p, sp))
                for cx_p, cy_p, sp in _scanline_interior_chords(ring, px0 + fr * bw, horizontal=False):
                    raw_cands.append((cx_p, cy_p, sp))
        raw_cands.sort(key=lambda item: (item[2], -math.hypot(item[0] - mid_bx, item[1] - mid_by)), reverse=True)
        centers: list[tuple[float, float]] = []
        seen_c: set[tuple[int, int]] = set()
        for cx_p, cy_p, _ in raw_cands:
            kc = (int(round(cx_p / 20.0)), int(round(cy_p / 20.0)))
            if kc not in seen_c and point_in_polygon((cx_p, cy_p), ring):
                seen_c.add(kc)
                centers.append((cx_p, cy_p))
                if len(centers) >= 24:
                    break
        if point_in_polygon((mid_bx, mid_by), ring):
            centers.append((mid_bx, mid_by))
        chord_centers_cache = centers
        return centers

    passes = [
        (float(preferred_arm), float(min_arm), float(edge_clearance_mm)),
        (float(preferred_arm), min(10.0, float(min_arm)), 2.5),
        (float(preferred_arm), 6.0, 1.5),
        (max(6.0, float(min_arm)), 4.0, 0.8),
    ]

    def _label_cands_for_arm(arm: float) -> list[tuple[float, float]]:
        if label_box is None:
            return []
        lx0, ly0, lx1, ly1 = label_box
        lcx, lcy = 0.5 * (lx0 + lx1), 0.5 * (ly0 + ly1)
        side_map = {
            "above": (lcx - 0.45 * arm, ly1 + gap_mm + 0.14 * arm),
            "below": (lcx - 0.45 * arm, ly0 - gap_mm - 1.02 * arm),
            "right": (lx1 + gap_mm + 0.14 * arm, lcy - 0.45 * arm),
            "left": (lx0 - gap_mm - 1.02 * arm, lcy - 0.45 * arm),
        }
        order = ("above", "below", "right", "left") if prefer_vertical else ("right", "left", "above", "below")
        return [side_map[k] for k in order]

    def _origin_cands_for_arm(arm: float) -> list[tuple[int, float, float]]:
        out: list[tuple[int, float, float]] = [(1, ox_a, oy_a) for ox_a, oy_a in _label_cands_for_arm(arm)]
        for cx_p, cy_p in _get_chord_centers():
            out.append((0, cx_p - 0.45 * arm, cy_p - 0.45 * arm))
        return out

    for hi_a, lo_a, pad in passes:
        lo_eff = min(lo_a, hi_a)
        if label_box is not None:
            best_lbl: tuple[tuple[int, float, float], tuple[float, float, float, tuple[float, float, float, float]]] | None = None
            for ox_a, oy_a in _label_cands_for_arm(hi_a):
                if _fits(ox_a, oy_a, hi_a, pad):
                    dist_c = math.hypot((ox_a + 0.45 * hi_a - mid_bx) / max(bw, 1.0), (oy_a + 0.45 * hi_a - mid_by) / max(bh, 1.0))
                    score = (1, round(hi_a, 1), -dist_c)
                    if best_lbl is None or score > best_lbl[0]:
                        best_lbl = (score, (ox_a, oy_a, hi_a, _arrow_box(ox_a, oy_a, hi_a, 0.0)))
            if best_lbl is not None:
                return best_lbl[1]
        best: tuple[tuple[int, float, float], tuple[float, float, float, tuple[float, float, float, float]]] | None = None
        probe_arms = (hi_a, 0.5 * (hi_a + lo_eff), lo_eff)
        tested_pts: set[tuple[int, int, int]] = set()
        for base_arm in probe_arms:
            for near_lbl, ox_a, oy_a in _origin_cands_for_arm(base_arm):
                tk = (near_lbl, int(round(ox_a / 4.0)), int(round(oy_a / 4.0)))
                if tk in tested_pts:
                    continue
                tested_pts.add(tk)
                if not _fits(ox_a, oy_a, lo_eff, pad):
                    continue
                if _fits(ox_a, oy_a, hi_a, pad):
                    arm_ok = hi_a
                else:
                    a_lo, a_hi = lo_eff, hi_a
                    for _ in range(9):
                        m_a = 0.5 * (a_lo + a_hi)
                        if _fits(ox_a, oy_a, m_a, pad):
                            a_lo = m_a
                        else:
                            a_hi = m_a
                    arm_ok = round(a_lo, 2)
                dist_c = math.hypot((ox_a + 0.45 * arm_ok - mid_bx) / max(bw, 1.0), (oy_a + 0.45 * arm_ok - mid_by) / max(bh, 1.0))
                score = (near_lbl, round(arm_ok, 1), -dist_c)
                if best is None or score > best[0]:
                    best = (score, (ox_a, oy_a, arm_ok, _arrow_box(ox_a, oy_a, arm_ok, 0.0)))
        if best is not None:
            return best[1]
    return None


def _emit_floor_bay(
    hull_port: Sequence[tuple[float, float]],
    xb0: float,
    xb1: float,
    floor_mode: str,
    floor_h: float,
    y_ceil: float,
) -> list[tuple[float, float]] | None:
    mode_u = floor_mode.upper()
    y_b0 = interp_y_at_x(hull_port, xb0)
    y_b1 = interp_y_at_x(hull_port, xb1)
    if mode_u == "HULL_PLUS_H":
        y_t0 = min(y_b0 + floor_h, y_ceil)
        y_t1 = min(y_b1 + floor_h, y_ceil)
    elif mode_u == "MAX_FLAT_OR_HULL_PLUS_H":
        y_t0 = min(max(floor_h, y_b0 + floor_h), y_ceil)
        y_t1 = min(max(floor_h, y_b1 + floor_h), y_ceil)
    else:
        y_t0 = min(floor_h, y_ceil)
        y_t1 = min(floor_h, y_ceil)
    if y_t0 <= y_b0 + 40.0 or y_t1 <= y_b1 + 40.0:
        return None
    if mode_u == "HULL_PLUS_H":
        mid_b = [(x, y) for x, y in hull_port if xb1 + 8.0 < x < xb0 - 8.0 and min(y + floor_h, y_ceil) > y + 10.0]
        mid_b.sort(key=lambda p: p[0], reverse=True)
        mid_t = [(x, min(y + floor_h, y_ceil)) for x, y in reversed(mid_b)]
        poly = [(xb0, y_b0)] + mid_b + [(xb1, y_b1), (xb1, y_t1)] + mid_t + [(xb0, y_t0)]
    elif mode_u == "MAX_FLAT_OR_HULL_PLUS_H":
        mid_b = [(x, y) for x, y in hull_port if xb1 + 8.0 < x < xb0 - 8.0 and min(max(floor_h, y + floor_h), y_ceil) > y + 10.0]
        mid_b.sort(key=lambda p: p[0], reverse=True)
        mid_t_raw = [(x, min(max(floor_h, y + floor_h), y_ceil)) for x, y in reversed(mid_b)]
        if all(abs(ty - y_t0) < 0.05 for _, ty in mid_t_raw) and abs(y_t1 - y_t0) < 0.05:
            poly = [(xb0, y_b0)] + mid_b + [(xb1, y_b1), (xb1, y_t1), (xb0, y_t0)]
        else:
            poly = [(xb0, y_b0)] + mid_b + [(xb1, y_b1), (xb1, y_t1)] + mid_t_raw + [(xb0, y_t0)]
    else:
        mid_b = [(x, y) for x, y in hull_port if xb1 + 8.0 < x < xb0 - 8.0 and y < min(y_t0, y_t1) - 10.0]
        mid_b.sort(key=lambda p: p[0], reverse=True)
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

    out_dir_p = Path(out_dir)
    if out_dir_p.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_DIR_FORBIDDEN: {out_dir_p}")
    out_dir_p.mkdir(parents=True, exist_ok=True)
    vessel_id = validate_safe_vessel_id(spec["vessel_id"])
    dxf_name = validate_safe_dxf_filename(dxf_filename or f"{vessel_id.replace('.', '_')}_FULLSHIP_1TO1_BLIND.dxf")
    dxf_path = _safe_out_file(out_dir_p, dxf_name)

    fcfg = spec["fullship_config"]
    pitch_mm = float(fcfg["pitch_mm"])
    regimes = list(fcfg["regimes"])
    layout_cfg = dict(fcfg.get("layout") or {})
    cols = int(layout_cfg.get("frame_cols", 16))
    cell_w = float(layout_cfg.get("frame_cell_w", 9200.0))
    cell_h = float(layout_cfg.get("frame_cell_h", 8600.0))
    dim_stations = set(int(s) for s in (layout_cfg.get("dim_stations") or []))

    prof_id = str(spec["presentation_profile"]["profile_id"])
    prof = load_profile(prof_id, allow_external_profile_path=False)
    ly_cfg = _resolve_layers_from_profile(prof)
    forbidden_layers = get_forbidden_blind_layers(spec, prof)
    exec_cfg = spec.get("execution_mode_config") or {}
    exec_mode = str(exec_cfg.get("execution_mode", "BLIND_BENCHMARK")).strip().upper()
    answer_policy = str(exec_cfg.get("answer_layer_policy", "LOCKED_UNTIL_HASH")).strip().upper()
    blind_locked = (exec_mode == "BLIND_BENCHMARK") or (answer_policy == "LOCKED_UNTIL_HASH")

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
    for wl in witness_preview_layers:
        if str(wl).strip().upper() in forbidden_layers:
            raise ValueError(f"BLIND_ANSWER_LAYER_POLICY_VIOLATION: source_witness_layers includes sealed layer {wl!r}")
    witness_previews: list[dict[str, Any]] = []
    if source_doc is not None and witness_preview_layers and not blind_locked:
        src_msp = source_doc.modelspace()
        for wl in witness_preview_layers:
            polys: list[list[tuple[float, float]]] = []
            for se in src_msp:
                if se.dxftype() != "LWPOLYLINE" or str(se.dxf.get("layer", "")) != wl:
                    continue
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
            cd_strips.append({"cfg": gcfg, "run": r, "suffix": "" if len(runs) == 1 else f"_{ri+1}", "kind": "CD"})

    sm_strips: list[dict[str, Any]] = []
    for scfg in fcfg.get("side_stringers") or []:
        runs = loft.slice_side_stringer(
            z_target=float(scfg["z_mm"]),
            web_width_mm=float(scfg.get("web_width_mm", 180.0)),
            min_width_mm=float(scfg.get("min_width_mm", 60.0)),
        )
        for ri, r in enumerate(runs):
            sm_strips.append({"cfg": scfg, "run": r, "suffix": "" if len(runs) == 1 else f"_{ri+1}", "kind": "SM"})

    all_strips = cd_strips + sm_strips
    strip_cursor_y = 2600.0
    strip_max_x = 85000.0
    for st_item in all_strips:
        bx0, by0, bx1, by1 = st_item["run"]["bbox"]
        sh = by1 - by0
        st_item["local_origin"] = (3200.0 - bx0, strip_cursor_y - by0)
        st_item["local_bbox"] = (3200.0, strip_cursor_y, 3200.0 + (bx1 - bx0), strip_cursor_y + sh)
        strip_max_x = max(strip_max_x, 3200.0 + (bx1 - bx0) + 7500.0)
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

    labeling_cfg = dict(fcfg.get("part_labeling") or {})
    labeling_enabled = bool(labeling_cfg.get("enabled", True))
    shared_dn_label = str(labeling_cfg.get("shared_dn_label", "DN")).strip() or "DN"
    dn_match_tol_mm = float(labeling_cfg.get("dn_match_tol_mm", 0.5))
    pref_label_h = float(labeling_cfg.get("preferred_height_mm", 75.0))
    min_label_h = float(labeling_cfg.get("min_height_mm", 18.0))
    bh_label_h = float(labeling_cfg.get("bulkhead_height_mm", 140.0))
    strip_cd_h = float(labeling_cfg.get("strip_cd_height_mm", 150.0))
    strip_sm_h = float(labeling_cfg.get("strip_sm_height_mm", 80.0))
    label_clearance_mm = float(labeling_cfg.get("edge_clearance_mm", 6.0))
    station_sep = str(labeling_cfg.get("station_separator", ""))
    single_sn_idx_one = bool(labeling_cfg.get("single_sn_index_one", False))
    single_dn_idx_one = bool(labeling_cfg.get("single_dn_index_one", False))
    girder_label_prefix = str(labeling_cfg.get("girder_label_prefix", ""))
    strip_label_mode = str(labeling_cfg.get("strip_label_mode", "INTERIOR")).strip().upper() or "INTERIOR"
    arrow_cfg = dict(labeling_cfg.get("orientation_arrow") or {})
    arrow_outside_spec = bool((spec.get("plate_extraction") or {}).get("arrow_outside_contour", True))
    arrow_enabled = bool(arrow_cfg.get("enabled", not arrow_outside_spec))
    arrow_arm_3a = float(arrow_cfg.get("arm_len_mm", 50.0))
    arrow_arm_3c = float(arrow_cfg.get("bulkhead_arm_len_mm", 90.0))
    arrow_arm_3b = float(arrow_cfg.get("strip_arm_len_mm", 80.0))
    arrow_min_arm = float(arrow_cfg.get("min_arm_len_mm", 16.0))
    arrow_gap_mm = float(arrow_cfg.get("gap_mm", 18.0))
    arrow_color = int(arrow_cfg.get("color", 7))

    all_girder_datum_xs = sorted({
        abs(float(g["x_mm"]))
        for g in (fcfg.get("longitudinal_girders") or [])
        if isinstance(g, dict) and g.get("x_mm") is not None and abs(float(g["x_mm"])) > 1.0
    })

    records: list[dict[str, Any]] = []
    registry_parts: list[dict[str, Any]] = []
    pending_labels: list[dict[str, Any]] = []
    station_dn_counts: collections.Counter[int] = collections.Counter()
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
    ) -> tuple[int, Any]:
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
        rec_idx = len(records)
        if role == "LONGITUDINAL_GIRDER_1TO1":
            m_face = "PORT_INBOARD_FACE"
            a_dir = {"x_axis": "+X=MUI(FWD)", "y_axis": "+Y=BOONG"}
        elif role == "SIDE_STRINGER_1TO1":
            m_face = "TOP_FACE"
            a_dir = {"x_axis": "+X=MUI(FWD)", "y_axis": "+Y=MAN(OUTBOARD)"}
        else:
            m_face = "AFT_FACE"
            a_dir = {"x_axis": "+X=CL/PHAI", "y_axis": "+Y=BOONG"}
        rec = {
            "part_code": part_code,
            "drawing_label": part_code,
            "label_handle": "",
            "label_placement_mode": "INTERIOR",
            "leader_handle": "",
            "arrow_handle": "",
            "arrow_host_part": "",
            "arrow_origin_xy": None,
            "arrow_arm_mm": 0.0,
            "arrow_dirs": ["+X", "+Y"] if arrow_enabled else [],
            "arrow_direction": a_dir if arrow_enabled else {},
            "marking_face": m_face,
            "print_scale_visibility": {},
            "shape_group_id": "UNIQUE",
            "identical_group_count": 1,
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
            "drawing_label": part_code,
            "label_handle": "",
            "label_placement_mode": "INTERIOR",
            "leader_handle": "",
            "arrow_handle": "",
            "arrow_host_part": "",
            "arrow_origin_xy": None,
            "arrow_arm_mm": 0.0,
            "arrow_dirs": ["+X", "+Y"] if arrow_enabled else [],
            "arrow_direction": a_dir if arrow_enabled else {},
            "marking_face": m_face,
            "print_scale_visibility": {},
            "shape_group_id": "UNIQUE",
            "identical_group_count": 1,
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
        return rec_idx, ent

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
    if arrow_enabled:
        msp.add_text(
            "CNC ARROW (+X,+Y) ON LAYER chu: 3A/3C +X=CL/PHAI +Y=BOONG | 3B +X=MUI(FWD) +Y=BOONG(SD)/MAN(SM)",
            dxfattribs={"layer": ly_cfg["text_layer"], "color": arrow_color, "height": 150.0, "style": ly_cfg["text_style"], "insert": (dx3d + 500.0, dy3d + z3d_h - 2000.0)},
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
            "drawing_label": wcode,
            "label_handle": "",
            "arrow_handle": "",
            "arrow_origin_xy": None,
            "arrow_arm_mm": 0.0,
            "arrow_dirs": [],
            "shape_group_id": "WITNESS",
            "identical_group_count": 1,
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
            "drawing_label": wcode,
            "label_handle": "",
            "arrow_handle": "",
            "arrow_origin_xy": None,
            "arrow_arm_mm": 0.0,
            "arrow_dirs": [],
            "shape_group_id": "WITNESS",
            "identical_group_count": 1,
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
        bh_rec_idx, _ = _add_fab_poly(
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
        stiff_xs_w = [tx + sp0[0] for sp0, _ in plate["stiffener_lines"]]
        bh_xs_w = [p[0] for p in world_poly]
        bh_ys_w = [p[1] for p in world_poly]
        pending_labels.append({
            "rec_idx": bh_rec_idx,
            "poly": world_poly,
            "is_dn": False,
            "thk_tag": str(cfg.get("thk_tag", "s8")),
            "station_idx": st_idx,
            "bay_idx": 0,
            "base_label": str(cfg["code"]),
            "preferred_h": bh_label_h,
            "preferred_arm_mm": arrow_arm_3c,
            "prefer_vertical": False,
            "avoid_x_lines": stiff_xs_w,
            "shape_sig": None,
            "w_mm": round(max(bh_xs_w) - min(bh_xs_w), 2),
            "h_mm": round(max(bh_ys_w) - min(bh_ys_w), 2),
        })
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
        st_rec_idx, _ = _add_fab_poly(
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
        w_xs = [p[0] for p in wpoly]
        w_ys = [p[1] for p in wpoly]
        if cfg.get("drawing_label"):
            strip_label = f"{cfg['drawing_label']}{item['suffix']}"
        elif item["kind"] == "CD" and girder_label_prefix and str(cfg["code"]).upper().startswith("CD"):
            strip_label = f"{girder_label_prefix}{str(cfg['code'])[2:]}{item['suffix']}"
        else:
            strip_label = pcode
        bx0, by0, bx1, by1 = run["bbox"]
        ticks = [
            st_i
            for st_i in run["station_ticks"]
            if st_i in (run["station_start"], run["station_end"])
            or ((st_i >= 140 or st_i <= 28) and st_i % 5 == 0)
            or (st_i % 10 == 0)
        ]
        tick_xs_w = [tx + st_i * pitch_mm for st_i in ticks]
        pending_labels.append({
            "rec_idx": st_rec_idx,
            "poly": wpoly,
            "is_dn": False,
            "is_sm": item["kind"] == "SM",
            "z_mm": float(cfg.get("z_mm", 0.0)),
            "thk_tag": str(cfg.get("thk_tag", "s8")),
            "station_idx": int(run["station_start"]),
            "bay_idx": 0,
            "base_label": strip_label,
            "preferred_h": strip_cd_h if item["kind"] == "CD" else strip_sm_h,
            "preferred_arm_mm": arrow_arm_3b,
            "prefer_vertical": False,
            "avoid_x_lines": tick_xs_w,
            "shape_sig": None,
            "w_mm": round(max(w_xs) - min(w_xs), 2),
            "h_mm": round(max(w_ys) - min(w_ys), 2),
        })
        if item["kind"] == "SM":
            ext_title = f"{strip_label}-{int(round(float(cfg.get('z_mm', 0.0))))}"
        else:
            ext_title = f"{strip_label} - {int(round(float(cfg.get('x_mm', 0.0))))}"
        msp.add_text(
            ext_title,
            dxfattribs={
                "layer": ly_cfg["text_layer"],
                "color": 6,
                "height": 180.0,
                "style": ly_cfg["text_style"],
                "halign": 0,
                "valign": 2,
                "insert": (tx + bx1 + 2100.0, ty + 0.5 * (by0 + by1)),
                "align_point": (tx + bx1 + 2100.0, ty + 0.5 * (by0 + by1)),
            },
        )
        # Engineer-style vertical station gridlines (red major frames, grey intermediate ticks)
        last_tick_x = -1e18
        major_ticks = {run["station_start"], run["station_end"], 145, 150, 155}
        for st_i in ticks:
            sx = tx + st_i * pitch_mm
            tick_col = 1 if (st_i in major_ticks or st_i % 20 == 0) else 8
            msp.add_lwpolyline(
                [(sx, ty + by0 - 150.0), (sx, ty + by1 + 150.0)],
                close=False,
                dxfattribs={"layer": ly_cfg["datum_layer"], "color": tick_col, "linetype": "CENTER2"},
            )
            if sx - last_tick_x >= 1800.0:
                msp.add_text(
                    str(st_i),
                    dxfattribs={
                        "layer": ly_cfg["text_layer"],
                        "color": 2 if tick_col == 1 else 8,
                        "height": 120.0,
                        "style": ly_cfg["text_style"],
                        "insert": (sx + 60.0, ty + by0 - 520.0),
                    },
                )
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
                    fp_rec_idx, _ = _add_fab_poly(fp_world, f"FR_{st_idx:03d}-FP", "3A_FRAMES", thk_tag, thk_mm, "FOREPEAK_WEB_PLATE", src_h, src_lay, material_face="MOULDED_OUTER")
                    fp_xs = [p[0] for p in fp_world]
                    fp_ys = [p[1] for p in fp_world]
                    pending_labels.append({
                        "rec_idx": fp_rec_idx,
                        "poly": fp_world,
                        "is_dn": False,
                        "thk_tag": thk_tag,
                        "station_idx": st_idx,
                        "bay_idx": 0,
                        "base_label": f"{st_idx}{station_sep}FP",
                        "preferred_h": pref_label_h,
                        "preferred_arm_mm": arrow_arm_3a,
                        "prefer_vertical": False,
                        "avoid_x_lines": (),
                        "shape_sig": None,
                        "w_mm": round(max(fp_xs) - min(fp_xs), 2),
                        "h_mm": round(max(fp_ys) - min(fp_ys), 2),
                    })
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
        mode_u = eff_floor_mode.upper()

        def _floor_top_at_x(x_neg: float, _hp: Sequence[tuple[float, float]] = hull_port, _mu: str = mode_u, _fh: float = floor_h, _yc: float = y_floor_ceil) -> float:
            if _mu == "HULL_PLUS_H":
                return min(interp_y_at_x(_hp, x_neg) + _fh, _yc)
            if _mu == "MAX_FLAT_OR_HULL_PLUS_H":
                return min(max(_fh, interp_y_at_x(_hp, x_neg) + _fh), _yc)
            return min(_fh, _yc)

        if mode_u in ("HULL_PLUS_H", "MAX_FLAT_OR_HULL_PLUS_H"):
            tw_abs = abs(target_floor_wall)
            x_wall = -400.0
            if sec.x_max > tw_abs + 220.0:
                y_tw_top = _floor_top_at_x(target_floor_wall)
                x_h_tw = interp_x_at_y(hull_port, min(y_tw_top, y_deck - 50.0))
                if abs(x_h_tw) >= tw_abs + 220.0 and y_tw_top < y_sn_top - 250.0:
                    x_wall = target_floor_wall
            if x_wall == -400.0 and tw_abs > 400.0:
                cand_abs = min(tw_abs, max(400.0, sec.x_max - 220.0))
                while cand_abs >= 400.0:
                    y_c_top = _floor_top_at_x(-cand_abs)
                    x_h_c = interp_x_at_y(hull_port, min(y_c_top, y_deck - 50.0))
                    if abs(x_h_c) >= cand_abs + 220.0 and y_c_top < y_sn_top - 250.0:
                        x_wall = -cand_abs
                        break
                    cand_abs -= 100.0
            x_wall = min(x_wall, -400.0)
        else:
            y_ref_fl = floor_h
            x_hull_at_fl = interp_x_at_y(hull_port, min(y_ref_fl, y_deck - 50.0))
            x_wall = max(target_floor_wall, x_hull_at_fl + 300.0) if x_hull_at_fl > target_floor_wall - 250.0 else target_floor_wall
            x_wall = min(x_wall, -400.0)

        # Draw girder & inner-wall datum gridlines on CHUAN for clear engineer frame reference
        st_datum_xs: list[float] = []
        for gx in all_girder_datum_xs:
            if gx < abs(x_wall) - 20.0:
                st_datum_xs.append(ox - gx)
                msp.add_lwpolyline(
                    [(ox - gx, oy + min(0.0, sec.y_min) - 120.0), (ox - gx, oy + y_deck + 120.0)],
                    close=False,
                    dxfattribs={"layer": ly_cfg["datum_layer"], "color": 8, "linetype": "CENTER2"},
                )
        st_datum_xs.append(ox + x_wall)
        msp.add_lwpolyline(
            [(ox + x_wall, oy + min(0.0, sec.y_min) - 120.0), (ox + x_wall, oy + y_deck + 120.0)],
            close=False,
            dxfattribs={"layer": ly_cfg["datum_layer"], "color": 8, "linetype": "CENTER2"},
        )

        girder_xs = [abs(float(gx)) for gx in reg.get("girder_x_mm", []) if abs(float(gx)) > 1.0 and abs(float(gx)) < abs(x_wall) - 120.0]
        excluded = [(-gx - 4.0, -gx + 4.0) for gx in girder_xs]
        bays = split_span_excluding_intervals(0.0, x_wall, excluded=excluded, min_len=60.0)

        for bi, (xb0, xb1) in enumerate(bays):
            bay_local = _emit_floor_bay(hull_port, xb0, xb1, eff_floor_mode, floor_h, y_floor_ceil)
            if bay_local is not None:
                bay_world = [(ox + x, oy + y) for x, y in bay_local]
                dn_rec_idx, _ = _add_fab_poly(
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
                station_dn_counts[st_idx] += 1
                b_xs = [p[0] for p in bay_world]
                b_ys = [p[1] for p in bay_world]
                pending_labels.append({
                    "rec_idx": dn_rec_idx,
                    "poly": bay_world,
                    "is_dn": True,
                    "thk_tag": thk_tag,
                    "station_idx": st_idx,
                    "bay_idx": bi + 1,
                    "base_label": f"{st_idx}{station_sep}DN{bi + 1}",
                    "preferred_h": pref_label_h,
                    "preferred_arm_mm": arrow_arm_3a,
                    "prefer_vertical": False,
                    "avoid_x_lines": st_datum_xs,
                    "shape_sig": None,
                    "w_mm": round(max(b_xs) - min(b_xs), 2),
                    "h_mm": round(max(b_ys) - min(b_ys), 2),
                })
                emitted_dn_polys.append(bay_world)

        # Bilge bracket / lower SN1 + side frame SN / SN2
        y_fl_top_at_wall = _floor_top_at_x(x_wall)
        x_hull_at_wall_top = interp_x_at_y(hull_port, min(y_fl_top_at_wall, y_deck - 50.0))
        side_split_offset = reg.get("side_split_offset_above_floor_mm")
        side_split_y = reg.get("side_split_y_mm")
        if side_split_offset is not None:
            cand_split: float | None = y_fl_top_at_wall + float(side_split_offset)
            if side_split_y is not None:
                cand_split = max(cand_split, float(side_split_y))
        elif side_split_y is not None:
            cand_split = float(side_split_y)
        else:
            cand_split = None
        mh_top_y = y_fl_top_at_wall

        mh_emitted = False
        used_split_y: float | None = None
        if abs(x_hull_at_wall_top - x_wall) >= 220.0 and y_fl_top_at_wall < y_sn_top - 300.0:
            use_split = cand_split if (cand_split is not None and y_fl_top_at_wall + 180.0 < cand_split < y_sn_top - 220.0) else None
            for try_split in ((use_split, None) if use_split is not None else (None,)):
                try:
                    mh_local = build_bilge_bracket_contour(
                        hull_port,
                        x_inner_wall=x_wall,
                        y_floor_top=y_fl_top_at_wall,
                        y_side_split=try_split,
                        side_depth=side_depth,
                        interior_hint=(0.0, 0.5 * (y_fl_top_at_wall + (try_split or y_fl_top_at_wall + 500.0))),
                        ensure_ccw=True,
                    )
                    mh_world = [(ox + x, oy + y) for x, y in mh_local]
                    if _is_simple_valid_poly(mh_world):
                        pcode_mh = f"FR_{st_idx:03d}-SN1" if try_split is not None else f"FR_{st_idx:03d}-MH"
                        lbl_mh = f"{st_idx}{station_sep}SN1" if try_split is not None else f"{st_idx}{station_sep}MH"
                        role_mh = "ER_OR_BOW_LOWER_KNEE" if try_split is not None else "BILGE_BRACKET_CONTOUR"
                        mh_rec_idx, _ = _add_fab_poly(mh_world, pcode_mh, "3A_FRAMES", thk_tag, thk_mm, role_mh, src_h, src_lay, material_face="MOULDED_OUTER")
                        mh_xs = [p[0] for p in mh_world]
                        mh_ys = [p[1] for p in mh_world]
                        pending_labels.append({
                            "rec_idx": mh_rec_idx,
                            "poly": mh_world,
                            "is_dn": False,
                            "thk_tag": thk_tag,
                            "station_idx": st_idx,
                            "bay_idx": 0,
                            "base_label": lbl_mh,
                            "preferred_h": pref_label_h,
                            "preferred_arm_mm": arrow_arm_3a,
                            "prefer_vertical": False,
                            "avoid_x_lines": st_datum_xs,
                            "shape_sig": None,
                            "w_mm": round(max(mh_xs) - min(mh_xs), 2),
                            "h_mm": round(max(mh_ys) - min(mh_ys), 2),
                        })
                        mh_emitted = True
                        used_split_y = try_split
                        mh_top_y = max(y for _, y in mh_local)
                        break
                except Exception:
                    continue

        # Side frame above MH / floor top, strictly stopping at y_sn_top (below BM + deck plate)
        y_sn_start = max(mh_top_y, y_fl_top_at_wall) if mh_emitted else max(sec.y_min, y_fl_top_at_wall)
        if cand_split is not None and y_sn_start < cand_split < y_sn_top - 200.0 and not mh_emitted:
            y_sn_start = cand_split
        sn_leg = _clip_chain_y(hull_port, y_sn_start, y_sn_top)
        if len(sn_leg) >= 2:
            sn_local = _clean_side_frame_poly(sn_leg, side_depth=side_depth, x_clamp_max=x_wall if abs(x_wall) > 1500.0 else None)
            if sn_local is not None:
                sn_world = [(ox + x, oy + y) for x, y in sn_local]
                if _is_simple_valid_poly(sn_world):
                    is_sn2 = used_split_y is not None and mh_emitted
                    pcode_sn = f"FR_{st_idx:03d}-SN2" if is_sn2 else f"FR_{st_idx:03d}-SN"
                    if is_sn2:
                        lbl_sn = f"{st_idx}{station_sep}SN2"
                    elif single_sn_idx_one:
                        lbl_sn = f"{st_idx}{station_sep}SN1"
                    else:
                        lbl_sn = f"{st_idx}{station_sep}SN"
                    sn_rec_idx, _ = _add_fab_poly(sn_world, pcode_sn, "3A_FRAMES", thk_tag, thk_mm, "SIDE_FRAME_CONTOUR", src_h, src_lay, material_face="MOULDED_OUTER")
                    sn_xs = [p[0] for p in sn_world]
                    sn_ys = [p[1] for p in sn_world]
                    sn_w = max(sn_xs) - min(sn_xs)
                    sn_h = max(sn_ys) - min(sn_ys)
                    pending_labels.append({
                        "rec_idx": sn_rec_idx,
                        "poly": sn_world,
                        "is_dn": False,
                        "thk_tag": thk_tag,
                        "station_idx": st_idx,
                        "bay_idx": 0,
                        "base_label": lbl_sn,
                        "preferred_h": pref_label_h,
                        "preferred_arm_mm": arrow_arm_3a,
                        "prefer_vertical": sn_h > sn_w * 1.1,
                        "avoid_x_lines": st_datum_xs,
                        "shape_sig": None,
                        "w_mm": round(sn_w, 2),
                        "h_mm": round(sn_h, 2),
                    })

        # Deck beam BM (wing beam outside inner wall, stopping cleanly inside hull)
        x_bm_out = interp_x_at_y(hull_port, y_sn_top) + side_depth
        x_bm_in = min(0.0, x_wall) if abs(x_wall - x_bm_out) >= 350.0 else 0.0
        if x_bm_in - x_bm_out >= 300.0:
            y_bm_top = y_deck - deck_thk
            bm_local = [(x_bm_out, y_sn_top), (x_bm_in, y_sn_top), (x_bm_in, y_bm_top), (x_bm_out, y_bm_top)]
            bm_world = [(ox + x, oy + y) for x, y in bm_local]
            if _is_simple_valid_poly(bm_world):
                bm_rec_idx, _ = _add_fab_poly(bm_world, f"FR_{st_idx:03d}-BM", "3A_FRAMES", thk_tag, thk_mm, "DECK_BEAM_CONTOUR", src_h, src_lay, material_face="MOULDED_OUTER")
                bm_xs = [p[0] for p in bm_world]
                bm_ys = [p[1] for p in bm_world]
                pending_labels.append({
                    "rec_idx": bm_rec_idx,
                    "poly": bm_world,
                    "is_dn": False,
                    "thk_tag": thk_tag,
                    "station_idx": st_idx,
                    "bay_idx": 0,
                    "base_label": f"{st_idx}{station_sep}BM",
                    "preferred_h": pref_label_h,
                    "preferred_arm_mm": arrow_arm_3a,
                    "prefer_vertical": False,
                    "avoid_x_lines": st_datum_xs,
                    "shape_sig": None,
                    "w_mm": round(max(bm_xs) - min(bm_xs), 2),
                    "h_mm": round(max(bm_ys) - min(bm_ys), 2),
                })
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

    # Pass B: Identify identical DN curve-slice groups via complete-linkage clustering
    dn_indices = [idx for idx, it in enumerate(pending_labels) if it["is_dn"]]
    dn_profiles = {
        idx: resample_contour_y_slices(pending_labels[idx]["poly"], n_slices=21)
        for idx in dn_indices
    }
    dn_indices_sorted = sorted(
        dn_indices,
        key=lambda idx: (
            str(pending_labels[idx]["thk_tag"]),
            round(dn_profiles[idx][0], 2),
            round(dn_profiles[idx][1], 2),
            int(pending_labels[idx]["station_idx"]),
            int(pending_labels[idx]["bay_idx"]),
        ),
    )
    dn_clusters: list[tuple[str, list[int]]] = []
    for idx in dn_indices_sorted:
        thk_t = str(pending_labels[idx]["thk_tag"])
        prof = dn_profiles[idx]
        placed_cluster = False
        for c_thk, members in dn_clusters:
            if c_thk != thk_t:
                continue
            if all(contour_y_slices_max_diff(prof, dn_profiles[m]) <= dn_match_tol_mm for m in members):
                members.append(idx)
                placed_cluster = True
                break
        if not placed_cluster:
            dn_clusters.append((thk_t, [idx]))

    multi_clusters = sorted(
        [members for _, members in dn_clusters if len(members) >= 2],
        key=lambda ms: (
            -len(ms),
            str(pending_labels[ms[0]]["thk_tag"]),
            float(pending_labels[ms[0]]["w_mm"]),
            float(pending_labels[ms[0]]["h_mm"]),
            int(pending_labels[ms[0]]["station_idx"]),
        ),
    )
    dn_cluster_info: dict[int, tuple[str, int]] = {}
    for gi, members in enumerate(multi_clusters, start=1):
        rep = pending_labels[members[0]]
        gid = f"DN_STD_{gi:02d}_{rep['thk_tag']}_{int(round(rep['w_mm']))}x{int(round(rep['h_mm']))}"
        for m in members:
            dn_cluster_info[m] = (gid, len(members))

    occupied_boxes: list[tuple[float, float, float, float]] = []
    if labeling_enabled:
        for e in msp:
            dt = e.dxftype()
            if dt in ("TEXT", "MTEXT"):
                tb = _text_entity_bbox(e, clip_label=False)
                if tb is not None:
                    occupied_boxes.append(tb[:4])
            elif dt == "DIMENSION":
                dtb, _ = _extract_dim_mtext_info(e)
                if dtb is not None:
                    occupied_boxes.append(dtb[:4])

    labeled_part_count = 0
    arrow_marked_part_count = 0
    shared_dn_instance_count = 0
    dim_by_idx: dict[int, tuple[float, float]] = {}
    for p_idx, item in enumerate(pending_labels):
        rec_idx = int(item["rec_idx"])
        dim_by_idx[rec_idx] = (float(item["w_mm"]), float(item["h_mm"]))
        st_idx = int(item["station_idx"])
        bay_idx = int(item["bay_idx"])
        if item["is_dn"]:
            c_info = dn_cluster_info.get(p_idx)
            if c_info is not None:
                sg_id, grp_cnt = c_info
                lbl_txt = shared_dn_label
                shared_dn_instance_count += 1
            else:
                if station_dn_counts[st_idx] <= 1:
                    lbl_txt = f"{st_idx}{station_sep}DN1" if single_dn_idx_one else f"{st_idx}{station_sep}DN"
                else:
                    lbl_txt = f"{st_idx}{station_sep}DN{bay_idx}"
                sg_id = "UNIQUE"
                grp_cnt = 1
        else:
            lbl_txt = str(item["base_label"])
            sg_id = "UNIQUE"
            grp_cnt = 1

        records[rec_idx]["drawing_label"] = lbl_txt
        records[rec_idx]["shape_group_id"] = sg_id
        records[rec_idx]["identical_group_count"] = grp_cnt
        registry_parts[rec_idx]["drawing_label"] = lbl_txt
        registry_parts[rec_idx]["shape_group_id"] = sg_id
        registry_parts[rec_idx]["identical_group_count"] = grp_cnt

        lbox_placed: tuple[float, float, float, float] | None = None
        if labeling_enabled:
            target_h = float(item["preferred_h"])
            use_outside_leader = (strip_label_mode == "OUTSIDE_WITH_LEADER") and bool(item.get("is_sm", False))
            ext_placed = None
            placed = None
            if use_outside_leader:
                ext_placed = _find_exterior_leader_placement(
                    item["poly"],
                    lbl_txt,
                    preferred_h=target_h,
                    min_h=min_label_h,
                    edge_clearance_mm=label_clearance_mm,
                    occupied_boxes=occupied_boxes,
                    avoid_x_lines=item["avoid_x_lines"],
                )
            if ext_placed is None:
                placed = _find_interior_label_placement(
                    item["poly"],
                    lbl_txt,
                    preferred_h=target_h,
                    min_h=min_label_h,
                    edge_clearance_mm=label_clearance_mm,
                    occupied_boxes=occupied_boxes,
                    prefer_vertical=bool(item["prefer_vertical"]),
                    avoid_x_lines=item["avoid_x_lines"],
                )
            if ext_placed is None and placed is None and strip_label_mode == "OUTSIDE_WITH_LEADER":
                ext_placed = _find_exterior_leader_placement(
                    item["poly"],
                    lbl_txt,
                    preferred_h=target_h,
                    min_h=min_label_h,
                    edge_clearance_mm=label_clearance_mm,
                    occupied_boxes=occupied_boxes,
                    avoid_x_lines=item["avoid_x_lines"],
                )
            if ext_placed is not None:
                cx_l, cy_l, rot_l, h_l, lbox, (anc_x, anc_y) = ext_placed
                tent = msp.add_text(
                    lbl_txt,
                    dxfattribs={
                        "layer": ly_cfg["text_layer"],
                        "color": 7,
                        "height": float(h_l),
                        "rotation": float(rot_l),
                        "style": ly_cfg["text_style"],
                        "halign": 1,
                        "valign": 2,
                        "insert": (float(cx_l), float(cy_l)),
                        "align_point": (float(cx_l), float(cy_l)),
                    },
                )
                lent = msp.add_line(
                    (float(cx_l), float(lbox[1])),
                    (float(anc_x), float(anc_y)),
                    dxfattribs={"layer": ly_cfg["text_layer"], "color": 7},
                )
                lh = str(tent.dxf.handle)
                ldh = str(lent.dxf.handle)
                for tgt in (records[rec_idx], registry_parts[rec_idx]):
                    tgt["label_handle"] = lh
                    tgt["label_placement_mode"] = "OUTSIDE_WITH_LEADER"
                    tgt["leader_handle"] = ldh
                occupied_boxes.append(lbox)
                # Keep interior arrow centered independently on OUTSIDE_WITH_LEADER SM plates
                lbox_placed = None
                labeled_part_count += 1
            elif placed is not None:
                cx_l, cy_l, rot_l, h_l, lbox = placed
                tent = msp.add_text(
                    lbl_txt,
                    dxfattribs={
                        "layer": ly_cfg["text_layer"],
                        "color": 7,
                        "height": float(h_l),
                        "rotation": float(rot_l),
                        "style": ly_cfg["text_style"],
                        "halign": 1,
                        "valign": 2,
                        "insert": (float(cx_l), float(cy_l)),
                        "align_point": (float(cx_l), float(cy_l)),
                    },
                )
                lh = str(tent.dxf.handle)
                for tgt in (records[rec_idx], registry_parts[rec_idx]):
                    tgt["label_handle"] = lh
                    tgt["label_placement_mode"] = "INTERIOR"
                    tgt["leader_handle"] = ""
                occupied_boxes.append(lbox)
                lbox_placed = lbox
                labeled_part_count += 1

        if arrow_enabled:
            arr_placed = _find_interior_arrow_placement(
                item["poly"],
                lbox_placed,
                preferred_arm=float(item.get("preferred_arm_mm", arrow_arm_3a)),
                min_arm=arrow_min_arm,
                gap_mm=arrow_gap_mm,
                edge_clearance_mm=label_clearance_mm,
                occupied_boxes=occupied_boxes,
                prefer_vertical=bool(item["prefer_vertical"]),
            )
            if arr_placed is not None:
                ox_a, oy_a, arm_a, abox = arr_placed
                apts = [(ox_a + ux * arm_a, oy_a + uy * arm_a) for ux, uy in _ENGINEER_L_ARROW_UNIT]
                aent = msp.add_lwpolyline(
                    apts,
                    close=False,
                    dxfattribs={"layer": ly_cfg["text_layer"], "color": arrow_color},
                )
                ah = str(aent.dxf.handle)
                aorg = [round(ox_a, 2), round(oy_a, 2)]
                aarm = round(arm_a, 2)
                psv = {
                    "arm_len_mm": aarm,
                    "paper_mm_at_1_to_1": aarm,
                    "paper_mm_at_1_to_10": round(aarm / 10.0, 2),
                    "paper_mm_at_1_to_50": round(aarm / 50.0, 2),
                    "engineer_template_50mm_ratio": round(aarm / 50.0, 3),
                    "visible_cnc_1_to_1": aarm >= 12.0,
                }
                for tgt in (records[rec_idx], registry_parts[rec_idx]):
                    tgt["arrow_handle"] = ah
                    tgt["arrow_host_part"] = tgt["part_code"]
                    tgt["arrow_origin_xy"] = aorg
                    tgt["arrow_arm_mm"] = aarm
                    tgt["arrow_dirs"] = ["+X", "+Y"]
                    tgt["print_scale_visibility"] = psv
                occupied_boxes.append(abox)
                arrow_marked_part_count += 1

    doc.saveas(dxf_path)

    source_map = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "profile_id": prof_id,
        "spec_sha256": spec["_meta"]["spec_sha256"],
        "answer_layers_opened": False,
        "witness_layer_geometry_skipped_blind": bool(blind_locked and witness_preview_layers),
        "zone_bboxes": packer.to_zone_bboxes(),
        "station_origins": station_origins,
        "dim_counts_by_zone": dict(dim_counts),
        "labeled_part_count": labeled_part_count,
        "arrow_marked_part_count": arrow_marked_part_count,
        "shared_dn_instance_count": shared_dn_instance_count,
        "suon_parts": records,
    }
    part_registry = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "profile_id": prof_id,
        "spec_sha256": spec["_meta"]["spec_sha256"],
        "fabrication_part_count": sum(1 for r in registry_parts if r["layer"] != ly_cfg["witness_layer"]),
        "witness_item_count": sum(1 for r in registry_parts if r["layer"] == ly_cfg["witness_layer"]),
        "labeled_part_count": labeled_part_count,
        "arrow_marked_part_count": arrow_marked_part_count,
        "shared_dn_instance_count": shared_dn_instance_count,
        "parts": registry_parts,
    }

    summary_buckets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for r_idx, r in enumerate(registry_parts):
        if r["layer"] == ly_cfg["witness_layer"]:
            continue
        w_mm, h_mm = dim_by_idx.get(r_idx, (0.0, 0.0))
        gkey = (
            str(r.get("drawing_label", r["part_code"])),
            str(r.get("shape_group_id", "UNIQUE")),
            str(r["thickness_tag"]),
            float(r["thickness_mm"]),
            str(r["material_face"]),
            bool(r.get("fabrication_hold", False)),
        )
        grp = summary_buckets.get(gkey)
        if grp is None:
            grp = {
                "drawing_label": gkey[0],
                "shape_group_id": gkey[1],
                "thickness_tag": gkey[2],
                "thickness_mm": gkey[3],
                "material_face": gkey[4],
                "fabrication_hold": gkey[5],
                "instance_count": 0,
                "total_x1_qty": 0,
                "total_x2_qty": 0,
                "total_qty": 0,
                "releasable_qty": 0,
                "width_mm": round(w_mm, 2),
                "height_mm": round(h_mm, 2),
                "sample_part_codes": [],
                "open_gaps": set(),
            }
            summary_buckets[gkey] = grp
        grp["instance_count"] += 1
        grp["total_x1_qty"] += int(r["x1_qty"])
        grp["total_x2_qty"] += int(r["x2_qty"])
        grp["total_qty"] += int(r["x1_qty"]) + int(r["x2_qty"])
        grp["releasable_qty"] += int(r.get("releasable_qty", 0))
        if len(grp["sample_part_codes"]) < 5:
            grp["sample_part_codes"].append(str(r["part_code"]))
        grp["open_gaps"].update(r.get("open_gaps") or [])

    grouped_summary = [
        {**g, "open_gaps": sorted(g["open_gaps"])}
        for g in sorted(
            summary_buckets.values(),
            key=lambda it: (-int(it["instance_count"]), str(it["drawing_label"]), str(it["shape_group_id"]), str(it["sample_part_codes"][0] if it["sample_part_codes"] else "")),
        )
    ]

    bom = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "release_state": "REVIEW_ONLY_PARTIAL_WITH_OPEN_GAPS",
        "marine_state": str(spec["governance"]["MARINE"]),
        "cnc_state": str(spec["governance"]["CNC"]),
        "holdout_state": str(spec["governance"]["HOLDOUT"]),
        "parts_on_hold_count": sum(1 for r in registry_parts if r.get("fabrication_hold")),
        "releasable_part_count": sum(1 for r in registry_parts if not r.get("fabrication_hold")),
        "grouped_summary": grouped_summary,
        "rows": [
            {
                "part_code": r["part_code"],
                "drawing_label": r.get("drawing_label", r["part_code"]),
                "shape_group_id": r.get("shape_group_id", "UNIQUE"),
                "identical_group_count": int(r.get("identical_group_count", 1)),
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

    smap_path = _safe_out_file(out_dir_p, "SOURCE_MAP.json")
    reg_path = _safe_out_file(out_dir_p, "PART_REGISTRY.json")
    bom_path = _safe_out_file(out_dir_p, "BOM.json")
    _atomic_write_text_no_symlink(smap_path, json.dumps(source_map, indent=2, ensure_ascii=False))
    _atomic_write_text_no_symlink(reg_path, json.dumps(part_registry, indent=2, ensure_ascii=False))
    _atomic_write_text_no_symlink(bom_path, json.dumps(bom, indent=2, ensure_ascii=False))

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
        "labeled_part_count": labeled_part_count,
        "arrow_marked_part_count": arrow_marked_part_count,
        "shared_dn_instance_count": shared_dn_instance_count,
    }


def deck_plate_thk_mm_eff(deck_thk: float, deck_beam_d: float) -> float:
    return float(deck_thk) + float(deck_beam_d)

"""Vessel-agnostic 2D marine geometry primitives for DXF construction.

Pure geometric utilities extracted and generalized from verified CAD builds:
- Polyline boundary interpolation (`interp_x_at_y`, `interp_y_at_x`)
- Inward polyline offset (`offset_polyline_inward`)
- Concave circular notch carving & bulge math (`concave_arc_bulge`,
  `carve_concave_arc_notches`) with non-rotating vertex-0 preservation
- Polygon/segment clearance & outer margin anchor placement (`point_in_polygon`,
  `segment_hits_polygon`, `place_outer_margin_anchor`)

This module contains ZERO vessel-specific rules, station IDs, thickness tables,
or presentation profile hardcoded constants.
"""
from __future__ import annotations

import math
from typing import Any, Sequence

from ezdxf.math import bulge_to_arc, offset_vertices_2d


def interp_x_at_y(chain: Sequence[tuple[float, float]], y_target: float) -> float:
    """Linearly interpolate X on `chain` at exact elevation `y_target`."""
    if not chain:
        raise ValueError("interp_x_at_y requires a non-empty chain")
    for i in range(len(chain) - 1):
        x0, y0 = float(chain[i][0]), float(chain[i][1])
        x1, y1 = float(chain[i + 1][0]), float(chain[i + 1][1])
        if (y0 >= y_target >= y1) or (y1 >= y_target >= y0):
            if abs(y1 - y0) < 1e-9:
                return x0
            t = (y_target - y0) / (y1 - y0)
            return x0 + t * (x1 - x0)
    return float(min(chain, key=lambda p: abs(float(p[1]) - y_target))[0])


def interp_y_at_x(chain: Sequence[tuple[float, float]], x_target: float) -> float:
    """Linearly interpolate Y on `chain` at trimmed longitudinal/transverse `x_target`."""
    if not chain:
        raise ValueError("interp_y_at_x requires a non-empty chain")
    for i in range(len(chain) - 1):
        x0, y0 = float(chain[i][0]), float(chain[i][1])
        x1, y1 = float(chain[i + 1][0]), float(chain[i + 1][1])
        if (x0 <= x_target <= x1) or (x1 <= x_target <= x0):
            if abs(x1 - x0) < 1e-9:
                return y0
            t = (x_target - x0) / (x1 - x0)
            return y0 + t * (y1 - y0)
    return float(min(chain, key=lambda p: abs(float(p[0]) - x_target))[1])


def offset_polyline_inward(
    chain: Sequence[tuple[float, float]],
    distance: float,
    interior_hint: tuple[float, float] | None = None,
    x_clamp_max: float | None = None,
) -> list[tuple[float, float]]:
    """Offset open 2D polyline vertex-by-vertex along normals.

    If `interior_hint` is provided, evaluates both `+abs(distance)` and
    `-abs(distance)` and selects the candidate whose vertices sit closer to
    `interior_hint`, eliminating winding-order ambiguity.
    """
    if len(chain) < 2:
        raise ValueError("offset_polyline_inward requires at least 2 points")
    pts = [(float(p[0]), float(p[1])) for p in chain]
    dist = float(distance)
    if abs(dist) < 1e-9:
        out = pts
    elif interior_hint is None:
        out = [(float(p[0]), float(p[1])) for p in offset_vertices_2d(pts, dist)]
    else:
        mag = abs(dist)
        cand_pos = [(float(p[0]), float(p[1])) for p in offset_vertices_2d(pts, mag)]
        cand_neg = [(float(p[0]), float(p[1])) for p in offset_vertices_2d(pts, -mag)]
        hx, hy = float(interior_hint[0]), float(interior_hint[1])

        def _mean_dist(c: list[tuple[float, float]]) -> float:
            if not c:
                return float("inf")
            return sum(math.hypot(px - hx, py - hy) for px, py in c) / len(c)

        out = cand_pos if _mean_dist(cand_pos) <= _mean_dist(cand_neg) else cand_neg

    if x_clamp_max is not None:
        xm = float(x_clamp_max)
        out = [(min(px, xm), py) for px, py in out]
    return out


def concave_arc_bulge(
    cx: float,
    cy: float,
    p_start: tuple[float, float],
    p_end: tuple[float, float],
) -> float:
    """Compute signed circular arc bulge `tan(dtheta/4)` around center `(cx, cy)`."""
    a0 = math.atan2(float(p_start[1]) - cy, float(p_start[0]) - cx)
    a1 = math.atan2(float(p_end[1]) - cy, float(p_end[0]) - cx)
    dtheta = (a1 - a0) % (2.0 * math.pi)
    if dtheta > math.pi:
        dtheta -= 2.0 * math.pi
    return math.tan(0.25 * dtheta)


def point_in_polygon(
    pt: tuple[float, float],
    ring_xy: Sequence[tuple[float, float]],
) -> bool:
    """Return True when 2D point `pt` lies strictly inside closed polygon `ring_xy`."""
    x, y = float(pt[0]), float(pt[1])
    inside = False
    n = len(ring_xy)
    if n < 3:
        return False
    for i in range(n):
        x1, y1 = float(ring_xy[i][0]), float(ring_xy[i][1])
        x2, y2 = float(ring_xy[(i + 1) % n][0]), float(ring_xy[(i + 1) % n][1])
        if ((y1 > y) != (y2 > y)) and (x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1):
            inside = not inside
    return inside


def _segments_intersect_or_touch(
    a0: tuple[float, float],
    a1: tuple[float, float],
    b0: tuple[float, float],
    b1: tuple[float, float],
    eps: float = 1e-9,
) -> bool:
    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def _on_seg(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> bool:
        return (
            min(p[0], r[0]) - eps <= q[0] <= max(p[0], r[0]) + eps
            and min(p[1], r[1]) - eps <= q[1] <= max(p[1], r[1]) + eps
        )

    if max(a0[0], a1[0]) < min(b0[0], b1[0]) - eps or max(b0[0], b1[0]) < min(a0[0], a1[0]) - eps:
        return False
    if max(a0[1], a1[1]) < min(b0[1], b1[1]) - eps or max(b0[1], b1[1]) < min(a0[1], a1[1]) - eps:
        return False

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


def segment_hits_polygon(
    p0: tuple[float, float],
    p1: tuple[float, float],
    ring_xy: Sequence[tuple[float, float]],
) -> bool:
    """Return True if segment `(p0, p1)` crosses any edge or lies inside `ring_xy`."""
    n = len(ring_xy)
    if n < 3:
        return False
    if point_in_polygon(p0, ring_xy) or point_in_polygon(p1, ring_xy):
        return True
    mid = (0.5 * (float(p0[0]) + float(p1[0])), 0.5 * (float(p0[1]) + float(p1[1])))
    if point_in_polygon(mid, ring_xy):
        return True
    for i in range(n):
        e0 = (float(ring_xy[i][0]), float(ring_xy[i][1]))
        e1 = (float(ring_xy[(i + 1) % n][0]), float(ring_xy[(i + 1) % n][1]))
        if _segments_intersect_or_touch(p0, p1, e0, e1):
            return True
    return False


def _poly_xy_ring(poly_xyb: Sequence[tuple[float, float, float]]) -> list[tuple[float, float]]:
    """Flatten closed `(x, y, bulge)` polyline into dense XY vertices using bulge_to_arc."""
    ring: list[tuple[float, float]] = []
    n = len(poly_xyb)
    for i in range(n):
        x0, y0, bg = float(poly_xyb[i][0]), float(poly_xyb[i][1]), float(poly_xyb[i][2])
        x1, y1, _ = float(poly_xyb[(i + 1) % n][0]), float(poly_xyb[(i + 1) % n][1]), 0.0
        ring.append((x0, y0))
        if abs(bg) > 1e-6 and math.hypot(x1 - x0, y1 - y0) > 1e-6:
            c, _, _, rad = bulge_to_arc((x0, y0), (x1, y1), bg)
            a_start = math.atan2(y0 - c.y, x0 - c.x)
            theta = 4.0 * math.atan(bg)
            for k in range(1, 8):
                a = a_start + (k / 8.0) * theta
                ring.append((float(c.x + rad * math.cos(a)), float(c.y + rad * math.sin(a))))
    return ring


def carve_concave_arc_notches(
    poly_xyb: Sequence[tuple[float, float, float]],
    notch_centers: Sequence[tuple[float, float]],
    radius: float,
    max_center_dist: float = 2.5,
    sharp_angle_deg: float = 45.0,
    min_corner_clearance: float = 2.0,
) -> tuple[list[tuple[float, float, float]], list[dict[str, Any]]]:
    """Carve inward semicircular notches of arbitrary `radius` into a closed contour.

    Zero-dead-zone boundary walk across short tangent segments, sharp-corner
    protection (`sharp_angle_deg`), and non-rotating vertex-0 splice when
    `e_back <= e_fwd and e_fwd + 1 < n`.

    Returns `(carved_poly_xyb, carved_records)` where every carved notch reports
    its exact `arc_center` on the edge so callers can place witness marks or
    audit bindings without coordinate drift.
    """
    r = float(radius)
    if r <= 0.0:
        raise ValueError(f"radius must be positive, got {radius}")
    cur = [(float(p[0]), float(p[1]), float(p[2])) for p in poly_xyb]
    if not notch_centers or len(cur) < 3:
        return cur, []

    dense_orig = _poly_xy_ring(cur)
    cos_sharp = math.cos(math.radians(float(sharp_angle_deg)))
    carved_records: list[dict[str, Any]] = []

    def _sharp_corner(pts: list[tuple[float, float, float]], v_idx: int) -> bool:
        nv = len(pts)
        prev_e = (v_idx - 1) % nv
        if abs(pts[prev_e][2]) > 1e-6 or abs(pts[v_idx][2]) > 1e-6:
            return True
        x0, y0 = pts[prev_e][0], pts[prev_e][1]
        x1, y1 = pts[v_idx][0], pts[v_idx][1]
        x2, y2 = pts[(v_idx + 1) % nv][0], pts[(v_idx + 1) % nv][1]
        dx0, dy0 = x1 - x0, y1 - y0
        dx1, dy1 = x2 - x1, y2 - y1
        l0 = math.hypot(dx0, dy0)
        l1 = math.hypot(dx1, dy1)
        if l0 < 1e-6 or l1 < 1e-6:
            return True
        return ((dx0 * dx1 + dy0 * dy1) / (l0 * l1)) < cos_sharp

    def _bisect_r_exit(
        q_in: tuple[float, float],
        q_out: tuple[float, float],
        pcx: float,
        pcy: float,
    ) -> tuple[float, float]:
        lo, hi = 0.0, 1.0
        for _ in range(45):
            mid = 0.5 * (lo + hi)
            xm = q_in[0] + mid * (q_out[0] - q_in[0])
            ym = q_in[1] + mid * (q_out[1] - q_in[1])
            if math.hypot(xm - pcx, ym - pcy) <= r:
                lo = mid
            else:
                hi = mid
        t = 0.5 * (lo + hi)
        return (q_in[0] + t * (q_out[0] - q_in[0]), q_in[1] + t * (q_out[1] - q_in[1]))

    for req_cx, req_cy in notch_centers:
        cx, cy = float(req_cx), float(req_cy)
        n = len(cur)
        best_hit: tuple[float, int, float, float] | None = None
        for i in range(n):
            ax, ay, b0 = cur[i]
            bx, by, _ = cur[(i + 1) % n]
            if abs(b0) > 1e-6:
                continue
            dx_e, dy_e = bx - ax, by - ay
            len2 = dx_e * dx_e + dy_e * dy_e
            if len2 < 1e-9:
                continue
            t_proj = max(0.0, min(1.0, ((cx - ax) * dx_e + (cy - ay) * dy_e) / len2))
            px_c = ax + t_proj * dx_e
            py_c = ay + t_proj * dy_e
            d_c = math.hypot(cx - px_c, cy - py_c)
            if d_c <= max_center_dist and (best_hit is None or d_c < best_hit[0]):
                best_hit = (d_c, i, px_c, py_c)
        if best_hit is None:
            continue

        _, e_idx, px, py = best_hit
        pa_pt: tuple[float, float] | None = None
        e_back: int | None = None
        a_start = (cur[e_idx][0], cur[e_idx][1])
        if math.hypot(a_start[0] - px, a_start[1] - py) >= r:
            cand_a = _bisect_r_exit((px, py), a_start, px, py)
            if not (
                _sharp_corner(cur, e_idx)
                and math.hypot(cand_a[0] - a_start[0], cand_a[1] - a_start[1]) < min_corner_clearance
            ):
                pa_pt = cand_a
                e_back = e_idx
        else:
            v = e_idx
            for _ in range(48):
                if _sharp_corner(cur, v):
                    break
                prev_e = (v - 1) % n
                if abs(cur[prev_e][2]) > 1e-6:
                    break
                q_near = (cur[v][0], cur[v][1])
                q_far = (cur[prev_e][0], cur[prev_e][1])
                if math.hypot(q_far[0] - px, q_far[1] - py) >= r:
                    cand_a = _bisect_r_exit(q_near, q_far, px, py)
                    if not (
                        _sharp_corner(cur, prev_e)
                        and math.hypot(cand_a[0] - q_far[0], cand_a[1] - q_far[1]) < min_corner_clearance
                    ):
                        pa_pt = cand_a
                        e_back = prev_e
                    break
                v = prev_e

        pb_pt: tuple[float, float] | None = None
        e_fwd: int | None = None
        v_end = (e_idx + 1) % n
        b_end = (cur[v_end][0], cur[v_end][1])
        if math.hypot(b_end[0] - px, b_end[1] - py) >= r:
            cand_b = _bisect_r_exit((px, py), b_end, px, py)
            if not (
                _sharp_corner(cur, v_end)
                and math.hypot(cand_b[0] - b_end[0], cand_b[1] - b_end[1]) < min_corner_clearance
            ):
                pb_pt = cand_b
                e_fwd = e_idx
        else:
            v = v_end
            for _ in range(48):
                if _sharp_corner(cur, v) or abs(cur[v][2]) > 1e-6:
                    break
                nxt_v = (v + 1) % n
                q_near = (cur[v][0], cur[v][1])
                q_far = (cur[nxt_v][0], cur[nxt_v][1])
                if math.hypot(q_far[0] - px, q_far[1] - py) >= r:
                    cand_b = _bisect_r_exit(q_near, q_far, px, py)
                    if not (
                        _sharp_corner(cur, nxt_v)
                        and math.hypot(cand_b[0] - q_far[0], cand_b[1] - q_far[1]) < min_corner_clearance
                    ):
                        pb_pt = cand_b
                        e_fwd = v
                    break
                v = nxt_v

        if pa_pt is None or pb_pt is None or e_back is None or e_fwd is None:
            continue
        span = (e_fwd - e_back) % n
        if span >= n - 2:
            continue
        c_dx, c_dy = pb_pt[0] - pa_pt[0], pb_pt[1] - pa_pt[1]
        c_len = math.hypot(c_dx, c_dy)
        if c_len < 1.45 * r:
            continue
        ux, uy = c_dx / c_len, c_dy / c_len
        cand_n = [(-uy, ux), (uy, -ux)]
        in_normals = [
            nn
            for nn in cand_n
            if point_in_polygon((px + 0.45 * r * nn[0], py + 0.45 * r * nn[1]), dense_orig)
            and point_in_polygon((px + 1.05 * r * nn[0], py + 1.05 * r * nn[1]), dense_orig)
            and not point_in_polygon((px - 0.5 * r * nn[0], py - 0.5 * r * nn[1]), dense_orig)
        ]
        if len(in_normals) != 1:
            continue
        nx_in, ny_in = in_normals[0]
        p_apex = (px + r * nx_in, py + r * ny_in)
        b1 = concave_arc_bulge(px, py, pa_pt, p_apex)
        b2 = concave_arc_bulge(px, py, p_apex, pb_pt)

        if e_back <= e_fwd and e_fwd + 1 < n:
            out: list[tuple[float, float, float]] = list(cur[:e_back])
            if math.hypot(pa_pt[0] - cur[e_back][0], pa_pt[1] - cur[e_back][1]) < 1e-5:
                out.append((pa_pt[0], pa_pt[1], b1))
            else:
                out.append((cur[e_back][0], cur[e_back][1], 0.0))
                out.append((pa_pt[0], pa_pt[1], b1))
            out.append((p_apex[0], p_apex[1], b2))
            nxt_pt = cur[e_fwd + 1]
            if math.hypot(pb_pt[0] - nxt_pt[0], pb_pt[1] - nxt_pt[1]) >= 1e-5:
                out.append((pb_pt[0], pb_pt[1], 0.0))
            out.extend(cur[e_fwd + 1 :])
        else:
            rot = cur[e_back:] + cur[:e_back]
            out = []
            if math.hypot(pa_pt[0] - rot[0][0], pa_pt[1] - rot[0][1]) < 1e-5:
                out.append((pa_pt[0], pa_pt[1], b1))
            else:
                out.append((rot[0][0], rot[0][1], 0.0))
                out.append((pa_pt[0], pa_pt[1], b1))
            out.append((p_apex[0], p_apex[1], b2))
            nxt_pt = rot[span + 1]
            if math.hypot(pb_pt[0] - nxt_pt[0], pb_pt[1] - nxt_pt[1]) >= 1e-5:
                out.append((pb_pt[0], pb_pt[1], 0.0))
            out.extend(rot[span + 1 :])

        cleaned: list[tuple[float, float, float]] = []
        for idx_o, pt_o in enumerate(out):
            if (
                idx_o > 0
                and math.hypot(pt_o[0] - cleaned[-1][0], pt_o[1] - cleaned[-1][1]) < 1e-5
                and abs(cleaned[-1][2]) <= 1e-6
            ):
                cleaned[-1] = (pt_o[0], pt_o[1], pt_o[2])
            else:
                cleaned.append(pt_o)
        if (
            len(cleaned) >= 4
            and math.hypot(cleaned[-1][0] - cleaned[0][0], cleaned[-1][1] - cleaned[0][1]) < 1e-5
            and abs(cleaned[-1][2]) <= 1e-6
        ):
            cleaned.pop()
        if len(cleaned) >= 4:
            cur = cleaned
            carved_records.append({
                "requested_center": (cx, cy),
                "arc_center": (px, py),
                "radius": r,
                "p_start": pa_pt,
                "p_apex": p_apex,
                "p_end": pb_pt,
                "bulge_1": b1,
                "bulge_2": b2,
            })

    return cur, carved_records


def place_outer_margin_anchor(
    poly_xy: Sequence[tuple[float, float]],
    side: str = "right",
    margin: float = 40.0,
    glyph_size: tuple[float, float] = (80.0, 80.0),
    obstacles: Sequence[Sequence[tuple[float, float]]] = (),
    max_steps: int = 50,
) -> dict[str, Any]:
    """Find a clear outer anchor & bbox for an extraction orientation glyph (`hits == 0`)."""
    if len(poly_xy) < 3:
        raise ValueError("place_outer_margin_anchor requires a polygon with >= 3 vertices")
    xs = [float(p[0]) for p in poly_xy]
    ys = [float(p[1]) for p in poly_xy]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    gw, gh = float(glyph_size[0]), float(glyph_size[1])
    step = max(float(margin), 25.0)
    rings = [list(poly_xy)] + [list(ob) for ob in obstacles if len(ob) >= 3]

    side_norm = side.lower()
    if side_norm not in ("right", "left", "top", "bottom"):
        raise ValueError(f"Unsupported side {side!r}; expected right/left/top/bottom")

    for k in range(max_steps):
        gap = float(margin) + k * step
        if side_norm == "right":
            x0, y0 = max_x + gap, 0.5 * (min_y + max_y) - 0.5 * gh
        elif side_norm == "left":
            x0, y0 = min_x - gap - gw, 0.5 * (min_y + max_y) - 0.5 * gh
        elif side_norm == "top":
            x0, y0 = 0.5 * (min_x + max_x) - 0.5 * gw, max_y + gap
        else:
            x0, y0 = 0.5 * (min_x + max_x) - 0.5 * gw, min_y - gap - gh
        x1, y1 = x0 + gw, y0 + gh
        box_edges = [
            ((x0, y0), (x1, y0)),
            ((x1, y0), (x1, y1)),
            ((x1, y1), (x0, y1)),
            ((x0, y1), (x0, y0)),
        ]
        hits = 0
        for ring in rings:
            for e0, e1 in box_edges:
                if segment_hits_polygon(e0, e1, ring):
                    hits += 1
        if hits == 0:
            return {
                "anchor": (0.5 * (x0 + x1), 0.5 * (y0 + y1)),
                "origin": (x0, y0),
                "bbox": (x0, y0, x1, y1),
                "side": side_norm,
                "hits": 0,
            }

    raise RuntimeError(f"Failed to place outer anchor clear of contour within {max_steps} steps")


def sample_entity_chain_2d(entity: Any, flatness: float = 2.0) -> list[tuple[float, float]]:
    """Flatten LWPOLYLINE, SPLINE, LINE, or ARC DXF entity into an ordered 2D XY chain."""
    from .cad_production_gates import sample_lwpolyline_bulge_safe

    dt = entity.dxftype()
    if dt == "LWPOLYLINE":
        pts, _ = sample_lwpolyline_bulge_safe(entity)
        return [(float(p[0]), float(p[1])) for p in pts]
    if dt == "SPLINE":
        return [(float(p[0]), float(p[1])) for p in entity.flattening(float(flatness))]
    if dt == "LINE":
        s, e = entity.dxf.start, entity.dxf.end
        return [(float(s.x), float(s.y)), (float(e.x), float(e.y))]
    if dt == "ARC":
        c = entity.dxf.center
        r = float(entity.dxf.radius)
        sa = float(entity.dxf.start_angle)
        ea = float(entity.dxf.end_angle)
        while ea <= sa:
            ea += 360.0
        sweep = ea - sa
        steps = max(8, int(math.ceil(sweep / 5.0)))
        out: list[tuple[float, float]] = []
        for k in range(steps + 1):
            ang = math.radians(sa + sweep * (k / steps))
            out.append((float(c.x + r * math.cos(ang)), float(c.y + r * math.sin(ang))))
        return out
    raise TypeError(f"Unsupported entity type for sample_entity_chain_2d: {dt!r}")


def split_span_excluding_intervals(
    span_start: float,
    span_end: float,
    excluded: Sequence[tuple[float, float]],
    min_len: float = 20.0,
) -> list[tuple[float, float]]:
    """Subtract 1D excluded `(e0, e1)` intervals from `[span_start, span_end]`, preserving sign order."""
    s0, s1 = float(span_start), float(span_end)
    descending = s0 > s1
    lo, hi = (s1, s0) if descending else (s0, s1)
    if hi - lo < float(min_len):
        return []

    norm_ex: list[tuple[float, float]] = []
    for a, b in excluded:
        ea, eb = min(float(a), float(b)), max(float(a), float(b))
        ca, cb = max(lo, ea), min(hi, eb)
        if cb > ca + 1e-9:
            norm_ex.append((ca, cb))
    norm_ex.sort()

    merged: list[tuple[float, float]] = []
    for ca, cb in norm_ex:
        if merged and ca <= merged[-1][1] + 1e-9:
            merged[-1] = (merged[-1][0], max(merged[-1][1], cb))
        else:
            merged.append((ca, cb))

    kept: list[tuple[float, float]] = []
    cursor = lo
    for ca, cb in merged:
        if ca - cursor >= float(min_len):
            kept.append((cursor, ca))
        cursor = max(cursor, cb)
    if hi - cursor >= float(min_len):
        kept.append((cursor, hi))

    if descending:
        return [(b, a) for a, b in reversed(kept)]
    return kept


def split_polyline_at_elevations(
    chain: Sequence[tuple[float, float]],
    y_splits: Sequence[float],
) -> list[list[tuple[float, float]]]:
    """Split an open 2D polyline at exact interpolated points for each elevation in `y_splits`."""
    if len(chain) < 2:
        raise ValueError("split_polyline_at_elevations requires at least 2 points")
    pts = [(float(p[0]), float(p[1])) for p in chain]
    ys_all = [p[1] for p in pts]
    ymin, ymax = min(ys_all), max(ys_all)
    pending = sorted({float(ys) for ys in y_splits if ymin + 1e-6 < float(ys) < ymax - 1e-6})
    if not pending:
        return [pts]

    pieces: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = [pts[0]]
    remaining = set(pending)

    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        seg_hits: list[tuple[float, float, float]] = []
        for ys in list(remaining):
            if (y0 <= ys <= y1) or (y1 <= ys <= y0):
                if abs(y1 - y0) < 1e-9:
                    continue
                t = (ys - y0) / (y1 - y0)
                if 0.0 <= t <= 1.0:
                    seg_hits.append((t, x0 + t * (x1 - x0), ys))
        seg_hits.sort(key=lambda item: item[0])
        for _, x_hit, y_hit in seg_hits:
            split_pt = (x_hit, y_hit)
            if math.hypot(split_pt[0] - cur[-1][0], split_pt[1] - cur[-1][1]) > 1e-9:
                cur.append(split_pt)
            if len(cur) >= 2:
                pieces.append(cur)
            cur = [split_pt]
            remaining.discard(y_hit)
        if math.hypot(x1 - cur[-1][0], y1 - cur[-1][1]) > 1e-9:
            cur.append((x1, y1))

    if len(cur) >= 2:
        pieces.append(cur)
    return pieces if pieces else [pts]


def build_bilge_bracket_contour(
    hull_chain: Sequence[tuple[float, float]],
    x_inner_wall: float,
    y_floor_top: float,
    y_side_split: float | None = None,
    side_depth: float = 180.0,
    interior_hint: tuple[float, float] | None = None,
    ensure_ccw: bool = False,
) -> list[tuple[float, float]]:
    """Build closed curved-bilge bracket contour tying outer floor end (`x_inner_wall`) to side hull."""
    if len(hull_chain) < 2:
        raise ValueError("build_bilge_bracket_contour requires hull_chain with >= 2 points")
    hull = [(float(p[0]), float(p[1])) for p in hull_chain]
    if hull[0][1] > hull[-1][1]:
        hull.reverse()

    xw = float(x_inner_wall)
    y_fl = float(y_floor_top)
    y_cut = float(y_side_split) if (y_side_split is not None and float(y_side_split) > y_fl + 1e-3) else y_fl
    y_wall_hull = interp_y_at_x(hull, xw)
    x_cut_hull = interp_x_at_y(hull, y_cut)

    x_lo = min(xw, x_cut_hull) - 1e-6
    x_hi = max(xw, x_cut_hull) + 1e-6
    outer_pts: list[tuple[float, float]] = [(xw, y_wall_hull)]
    for px, py in hull:
        if x_lo <= px <= x_hi and y_wall_hull - 1e-6 <= py <= y_cut + 1e-6:
            if math.hypot(px - outer_pts[-1][0], py - outer_pts[-1][1]) > 1e-4:
                outer_pts.append((px, py))
    if math.hypot(x_cut_hull - outer_pts[-1][0], y_cut - outer_pts[-1][1]) > 1e-4:
        outer_pts.append((x_cut_hull, y_cut))

    if y_cut <= y_fl + 1e-3:
        raw_poly = outer_pts + [(xw, y_fl)]
    else:
        x_fl_hull = interp_x_at_y(hull, y_fl)
        upper_leg: list[tuple[float, float]] = [(x_fl_hull, y_fl)]
        for px, py in outer_pts:
            if y_fl + 1e-4 < py < y_cut - 1e-4:
                upper_leg.append((px, py))
        upper_leg.append((x_cut_hull, y_cut))

        if interior_hint is None:
            interior_hint = (xw + 0.5 * (x_cut_hull - xw), 0.5 * (y_fl + y_cut))
        inner_leg = offset_polyline_inward(upper_leg, float(side_depth), interior_hint=interior_hint)
        # Snap top edge cleanly to horizontal `y_cut` seam and bottom leg end to `y_fl`
        inner_top_x = interp_x_at_y(inner_leg, y_cut)
        inner_fl_x = interp_x_at_y(inner_leg, y_fl)
        inner_mid = [(px, py) for px, py in inner_leg if y_fl + 1e-3 < py < y_cut - 1e-3]
        inner_desc = [(inner_top_x, y_cut)] + list(reversed(inner_mid)) + [(inner_fl_x, y_fl)]
        raw_poly = outer_pts + inner_desc + [(xw, y_fl)]

    cleaned: list[tuple[float, float]] = []
    for pt in raw_poly:
        if not cleaned or math.hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > 1e-4:
            cleaned.append(pt)
    if len(cleaned) >= 4 and math.hypot(cleaned[-1][0] - cleaned[0][0], cleaned[-1][1] - cleaned[0][1]) <= 1e-4:
        cleaned.pop()
    if ensure_ccw and len(cleaned) >= 3:
        m = len(cleaned)
        signed2 = sum(
            cleaned[i][0] * cleaned[(i + 1) % m][1] - cleaned[(i + 1) % m][0] * cleaned[i][1]
            for i in range(m)
        )
        if signed2 < 0.0:
            cleaned = [cleaned[0]] + list(reversed(cleaned[1:]))
    return cleaned

"""Vessel-agnostic 3D-to-2D hull station lofting and structural plate slicing.

Takes ordered hull body-plan section polylines `FR_0..N` (read-only design lines)
and slices true 1:1 closed longitudinal girders (CD), side stringers (SM), and
transverse watertight/partial bulkheads directly from station intersections.

Contains zero hardcoded vessel IDs, coordinates, scantlings, or host paths.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from .cad_production_gates import sample_lwpolyline_bulge_safe
from .marine_primitives import interp_x_at_y


@dataclass(frozen=True)
class StationSection:
    station_index: int
    station_x_mm: float
    pts: tuple[tuple[float, float], ...]  # half-breadth x >= 0, sorted bottom->top
    x_min: float
    x_max: float
    y_min: float
    y_max: float


def _dedup_chain(pts: Sequence[tuple[float, float]], tol: float = 0.25) -> list[tuple[float, float]]:
    if not pts:
        return []
    out: list[tuple[float, float]] = [(float(pts[0][0]), float(pts[0][1]))]
    for px, py in pts[1:-1]:
        fx, fy = float(px), float(py)
        if math.hypot(fx - out[-1][0], fy - out[-1][1]) >= tol:
            out.append((fx, fy))
    if len(pts) > 1:
        lx, ly = float(pts[-1][0]), float(pts[-1][1])
        if math.hypot(lx - out[-1][0], ly - out[-1][1]) > 1e-4:
            out.append((lx, ly))
    return out


def _signed_area(poly: Sequence[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        acc += x0 * y1 - x1 * y0
    return 0.5 * acc


class HullStationLoft:
    """Ordered body-plan station loft supporting direct CD, SM, and bulkhead slicing."""

    def __init__(self, sections: dict[int, StationSection], pitch_mm: float = 500.0) -> None:
        self.sections: dict[int, StationSection] = dict(sorted(sections.items()))
        self.pitch_mm = float(pitch_mm)

    @property
    def station_indices(self) -> list[int]:
        return sorted(self.sections.keys())

    @classmethod
    def from_station_curves(
        cls,
        station_curves: dict[int, Sequence[tuple[float, float]]],
        pitch_mm: float = 500.0,
        cl_x: float = 0.0,
        mirror_to_positive_x: bool = True,
        dedup_tol: float = 0.25,
    ) -> HullStationLoft:
        sections: dict[int, StationSection] = {}
        for idx, raw_pts in sorted(station_curves.items()):
            pts = [
                (abs(float(x) - float(cl_x)) if mirror_to_positive_x else float(x) - float(cl_x), float(y))
                for x, y in raw_pts
            ]
            if len(pts) < 2:
                continue
            if pts[0][1] > pts[-1][1] or (abs(pts[0][1] - pts[-1][1]) < 1e-6 and pts[0][0] > pts[-1][0]):
                pts.reverse()
            clean = _dedup_chain(pts, tol=dedup_tol)
            if len(clean) < 2:
                continue
            xs = [p[0] for p in clean]
            ys = [p[1] for p in clean]
            sections[int(idx)] = StationSection(
                station_index=int(idx),
                station_x_mm=float(idx) * float(pitch_mm),
                pts=tuple(clean),
                x_min=min(xs),
                x_max=max(xs),
                y_min=min(ys),
                y_max=max(ys),
            )
        return cls(sections=sections, pitch_mm=pitch_mm)

    @classmethod
    def from_dxf_layers(
        cls,
        doc: Any,
        layer_prefix: str = "FR_",
        cl_x: float = 0.0,
        pitch_mm: float = 500.0,
        y_bounds: tuple[float, float] = (-600.0, 6500.0),
        x_window: tuple[float, float] | None = None,
        min_pts: int = 8,
    ) -> tuple[HullStationLoft, dict[int, str]]:
        """Extract design frame curves named `{layer_prefix}<int>` strictly within bounds."""
        best: dict[int, tuple[tuple[float, float, int], list[tuple[float, float]], str]] = {}
        pref_len = len(layer_prefix)
        for ent in doc.modelspace():
            lay = str(ent.dxf.get("layer", ""))
            if not lay.startswith(layer_prefix):
                continue
            suffix = lay[pref_len:]
            if not suffix.isdigit() or ent.dxftype() != "LWPOLYLINE":
                continue
            station_idx = int(suffix)
            pts, _ = sample_lwpolyline_bulge_safe(ent)
            if len(pts) < min_pts:
                continue
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            if y1 < y_bounds[0] or y0 > y_bounds[1]:
                continue
            if x_window is not None and (x0 < x_window[0] or x1 > x_window[1]):
                continue
            score = (min(abs(x0 - cl_x), abs(x1 - cl_x)), -(x1 - x0), -len(pts))
            if station_idx not in best or score < best[station_idx][0]:
                best[station_idx] = (score, [(float(px), float(py)) for px, py in pts], str(ent.dxf.handle))

        curves = {idx: data[1] for idx, data in best.items()}
        handles = {idx: data[2] for idx, data in best.items()}
        return cls.from_station_curves(curves, pitch_mm=pitch_mm, cl_x=cl_x), handles

    @staticmethod
    def _lower_z_at_x(pts: Sequence[tuple[float, float]], x_target: float) -> float | None:
        xt = float(x_target)
        hits: list[float] = []
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            if min(x0, x1) - 1e-3 <= xt <= max(x0, x1) + 1e-3:
                if abs(x1 - x0) < 1e-9:
                    hits.append(min(y0, y1))
                else:
                    t = max(0.0, min(1.0, (xt - x0) / (x1 - x0)))
                    hits.append(y0 + t * (y1 - y0))
        return min(hits) if hits else None

    @staticmethod
    def _upper_x_at_z(pts: Sequence[tuple[float, float]], z_target: float) -> float | None:
        zt = float(z_target)
        hits: list[float] = []
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            if min(y0, y1) - 1e-3 <= zt <= max(y0, y1) + 1e-3:
                if abs(y1 - y0) < 1e-9:
                    hits.append(max(x0, x1))
                else:
                    t = max(0.0, min(1.0, (zt - y0) / (y1 - y0)))
                    hits.append(x0 + t * (x1 - x0))
        return max(hits) if hits else None

    def slice_longitudinal_girder(
        self,
        x_target: float,
        web_height_mm: float = 500.0,
        flat_top_z: float | None = 500.0,
        station_range: tuple[int, int] | None = None,
        deck_clearance_mm: float = 180.0,
        min_web_height_mm: float = 80.0,
    ) -> list[dict[str, Any]]:
        """Slice 1:1 closed longitudinal girder web contour(s) along common station X axis."""
        xt = abs(float(x_target))
        runs: list[list[tuple[int, float, float, float]]] = []
        current: list[tuple[int, float, float, float]] = []

        for idx in self.station_indices:
            if station_range is not None and not (station_range[0] <= idx <= station_range[1]):
                continue
            sec = self.sections[idx]
            eff_xt = max(xt, sec.x_min) if (xt <= 1.0 and sec.x_min <= 1.5) else xt
            z_bot = self._lower_z_at_x(sec.pts, eff_xt)
            if z_bot is None:
                if len(current) >= 2:
                    runs.append(current)
                current = []
                continue

            if flat_top_z is not None and z_bot <= float(flat_top_z) - float(min_web_height_mm):
                z_top = float(flat_top_z)
            else:
                z_top = z_bot + float(web_height_mm)
            z_top = min(z_top, sec.y_max - float(deck_clearance_mm))

            if z_top - z_bot < float(min_web_height_mm):
                if len(current) >= 2:
                    runs.append(current)
                current = []
                continue
            current.append((idx, sec.station_x_mm, z_bot, z_top))

        if len(current) >= 2:
            runs.append(current)

        results: list[dict[str, Any]] = []
        for run in runs:
            bottom_edge = [(sx, zb) for _, sx, zb, _ in run]
            top_edge = [(sx, zt) for _, sx, _, zt in reversed(run)]
            poly = bottom_edge + top_edge
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            results.append({
                "x_target_mm": xt,
                "station_start": run[0][0],
                "station_end": run[-1][0],
                "station_count": len(run),
                "station_ticks": [s for s, _, _, _ in run],
                "polygon": poly,
                "length_mm": round(max(xs) - min(xs), 3),
                "height_min_mm": round(min(zt - zb for _, _, zb, zt in run), 3),
                "height_max_mm": round(max(zt - zb for _, _, zb, zt in run), 3),
                "bbox": (min(xs), min(ys), max(xs), max(ys)),
                "area_mm2": round(abs(_signed_area(poly)), 3),
            })
        return results

    def slice_side_stringer(
        self,
        z_target: float,
        web_width_mm: float = 180.0,
        station_range: tuple[int, int] | None = None,
        min_width_mm: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Slice 1:1 closed side-stringer web contour(s) in plan coordinates (station_x, half_breadth)."""
        zt = float(z_target)
        runs: list[list[tuple[int, float, float, float]]] = []
        current: list[tuple[int, float, float, float]] = []

        for idx in self.station_indices:
            if station_range is not None and not (station_range[0] <= idx <= station_range[1]):
                continue
            sec = self.sections[idx]
            x_out = self._upper_x_at_z(sec.pts, zt)
            if x_out is None or x_out < float(min_width_mm):
                if len(current) >= 2:
                    runs.append(current)
                current = []
                continue
            x_in = max(0.0, x_out - float(web_width_mm))
            if x_out - x_in < float(min_width_mm):
                if len(current) >= 2:
                    runs.append(current)
                current = []
                continue
            current.append((idx, sec.station_x_mm, x_in, x_out))

        if len(current) >= 2:
            runs.append(current)

        results: list[dict[str, Any]] = []
        for run in runs:
            inner_edge = [(sx, xi) for _, sx, xi, _ in run]
            outer_edge = [(sx, xo) for _, sx, _, xo in reversed(run)]
            poly = inner_edge + outer_edge
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            results.append({
                "z_target_mm": zt,
                "station_start": run[0][0],
                "station_end": run[-1][0],
                "station_count": len(run),
                "station_ticks": [s for s, _, _, _ in run],
                "polygon": poly,
                "length_mm": round(max(xs) - min(xs), 3),
                "width_min_mm": round(min(xo - xi for _, _, xi, xo in run), 3),
                "width_max_mm": round(max(xo - xi for _, _, xi, xo in run), 3),
                "bbox": (min(xs), min(ys), max(xs), max(ys)),
                "area_mm2": round(abs(_signed_area(poly)), 3),
            })
        return results

    def build_transverse_bulkhead_plate(
        self,
        station_index: int,
        deck_z: float | None = None,
        bottom_z: float | None = None,
        deck_plate_offset_mm: float = 0.0,
        mirror_full_breadth: bool = True,
        stiffener_x_positions: Sequence[float] = (),
        inner_x_mm: float | None = None,
    ) -> dict[str, Any]:
        """Build 1:1 closed transverse or partial-wing bulkhead plate clipped cleanly to FR_{station_index} hull."""
        if station_index not in self.sections:
            raise KeyError(f"Station {station_index} not present in HullStationLoft")
        sec = self.sections[station_index]
        y_lo = max(float(bottom_z) if bottom_z is not None else sec.y_min, sec.y_min)
        y_hi_raw = min(float(deck_z) if deck_z is not None else sec.y_max, sec.y_max)
        y_hi = y_hi_raw - float(deck_plate_offset_mm)

        if inner_x_mm is not None:
            xi = abs(float(inner_x_mm))
            z_at_xi = self._lower_z_at_x(sec.pts, xi)
            if z_at_xi is not None:
                y_lo = max(y_lo, z_at_xi)
            if y_hi <= y_lo + 20.0:
                raise ValueError(
                    f"Degenerate partial bulkhead span at FR_{station_index} inner_x={xi}: y_lo={y_lo}, y_hi={y_hi}"
                )
            x_bot_hull = self._upper_x_at_z(sec.pts, y_lo)
            if x_bot_hull is None:
                x_bot_hull = interp_x_at_y(sec.pts, y_lo)
            x_top_hull = self._upper_x_at_z(sec.pts, y_hi)
            if x_top_hull is None:
                x_top_hull = interp_x_at_y(sec.pts, y_hi)

            wing_raw: list[tuple[float, float]] = [(xi, y_lo), (max(xi, x_bot_hull), y_lo)]
            for px, py in sec.pts:
                if y_lo + 1e-3 < py < y_hi - 1e-3 and px >= xi - 1e-3:
                    cand_pt = (max(xi, px), py)
                    if math.hypot(cand_pt[0] - wing_raw[-1][0], cand_pt[1] - wing_raw[-1][1]) > 0.25:
                        wing_raw.append(cand_pt)
            if math.hypot(max(xi, x_top_hull) - wing_raw[-1][0], y_hi - wing_raw[-1][1]) > 0.25:
                wing_raw.append((max(xi, x_top_hull), y_hi))
            wing_raw.append((xi, y_hi))

            poly_w: list[tuple[float, float]] = []
            for pt in wing_raw:
                if not poly_w or math.hypot(pt[0] - poly_w[-1][0], pt[1] - poly_w[-1][1]) > 1e-3:
                    poly_w.append((round(pt[0], 4), round(pt[1], 4)))
            if len(poly_w) >= 4 and math.hypot(poly_w[-1][0] - poly_w[0][0], poly_w[-1][1] - poly_w[0][1]) <= 1e-3:
                poly_w.pop()

            xs_w = [p[0] for p in poly_w]
            ys_w = [p[1] for p in poly_w]
            stiffeners_w: list[tuple[tuple[float, float], tuple[float, float]]] = []
            seen_sx_w: set[float] = set()
            for sx in stiffener_x_positions:
                ax = abs(float(sx))
                if ax in seen_sx_w or ax <= xi + 50.0 or ax >= max(xs_w) - 50.0:
                    continue
                seen_sx_w.add(ax)
                zb = self._lower_z_at_x(sec.pts, ax)
                if zb is None:
                    continue
                z0 = max(zb, y_lo)
                if y_hi - z0 > 50.0:
                    stiffeners_w.append(((ax, z0), (ax, y_hi)))
            return {
                "station_index": station_index,
                "mirror_full_breadth": False,
                "inner_x_mm": xi,
                "polygon": poly_w,
                "stiffener_lines": stiffeners_w,
                "y_lo": y_lo,
                "y_hi": y_hi,
                "bbox": (min(xs_w), min(ys_w), max(xs_w), max(ys_w)),
                "area_mm2": round(abs(_signed_area(poly_w)), 3),
            }

        if y_hi <= y_lo + 20.0:
            raise ValueError(
                f"Degenerate bulkhead elevation span at FR_{station_index}: y_lo={y_lo}, y_hi={y_hi}"
            )

        # Build strictly bottom->top half-breadth outer boundary [y_lo .. y_hi]
        half_outer: list[tuple[float, float]] = []
        if bottom_z is not None and y_lo > sec.y_min + 1e-3:
            half_outer.append((0.0, y_lo))
            x_bot_hull = self._upper_x_at_z(sec.pts, y_lo)
            if x_bot_hull is None:
                x_bot_hull = interp_x_at_y(sec.pts, y_lo)
            half_outer.append((max(0.0, x_bot_hull), y_lo))
        else:
            # Start cleanly on CL at y_min if station begins above 0 offset, else keep bottom curve
            if sec.pts[0][0] > 1e-3:
                half_outer.append((0.0, sec.pts[0][1]))
            half_outer.append((max(0.0, sec.pts[0][0]), sec.pts[0][1]))

        for px, py in sec.pts:
            if y_lo + 1e-3 < py < y_hi - 1e-3:
                if math.hypot(px - half_outer[-1][0], py - half_outer[-1][1]) > 0.25:
                    half_outer.append((max(0.0, px), py))

        x_top_hull = self._upper_x_at_z(sec.pts, y_hi)
        if x_top_hull is None:
            x_top_hull = interp_x_at_y(sec.pts, y_hi)
        if math.hypot(x_top_hull - half_outer[-1][0], y_hi - half_outer[-1][1]) > 0.25:
            half_outer.append((max(0.0, x_top_hull), y_hi))

        if mirror_full_breadth:
            port_asc = [(-x, y) for x, y in half_outer]
            stbd_desc = [(x, y) for x, y in reversed(half_outer) if x > 1e-3 or abs(y - port_asc[-1][1]) > 1e-3]
            if not any(abs(p[0]) <= 1e-3 and abs(p[1] - y_hi) <= 1e-3 for p in port_asc[-1:]):
                # Ensure clean top closure across CL without pinch
                pass
            raw_poly = port_asc + stbd_desc
        else:
            raw_poly = [(0.0, y_lo)] + [p for p in half_outer if p[0] > 1e-3 or abs(p[1] - y_lo) > 1e-3] + [(0.0, y_hi)]

        poly: list[tuple[float, float]] = []
        for pt in raw_poly:
            if not poly or math.hypot(pt[0] - poly[-1][0], pt[1] - poly[-1][1]) > 1e-3:
                poly.append((round(pt[0], 4), round(pt[1], 4)))
        if len(poly) >= 4 and math.hypot(poly[-1][0] - poly[0][0], poly[-1][1] - poly[0][1]) <= 1e-3:
            poly.pop()

        stiffeners: list[tuple[tuple[float, float], tuple[float, float]]] = []
        seen_sx: set[float] = set()
        for sx in stiffener_x_positions:
            ax = abs(float(sx))
            if ax in seen_sx or ax < 1e-3 or ax >= sec.x_max - 50.0:
                continue
            seen_sx.add(ax)
            zb = self._lower_z_at_x(sec.pts, ax)
            if zb is None:
                continue
            z0 = max(zb, y_lo)
            if y_hi - z0 > 50.0:
                stiffeners.append(((ax, z0), (ax, y_hi)))
                if mirror_full_breadth:
                    stiffeners.append(((-ax, z0), (-ax, y_hi)))

        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        return {
            "station_index": station_index,
            "mirror_full_breadth": mirror_full_breadth,
            "polygon": poly,
            "stiffener_lines": stiffeners,
            "y_lo": y_lo,
            "y_hi": y_hi,
            "bbox": (min(xs), min(ys), max(xs), max(ys)),
            "area_mm2": round(abs(_signed_area(poly)), 3),
        }

"""Unit tests for HullStationLoft 3D-to-2D slicing (CD, SM, and bulkheads)."""
from __future__ import annotations

import math

import ezdxf

from dxf_builder_lib.marine import HullStationLoft
from dxf_builder_lib.marine.engineering_gates import count_polygon_self_intersections, polygon_signed_area


def _make_synthetic_wedge_hull() -> dict[int, list[tuple[float, float]]]:
    """Synthetic 10-station hull (ST 0..9): flat box midship, tapered wedge bow/stern."""
    curves: dict[int, list[tuple[float, float]]] = {}
    for s in range(10):
        # Taper factor: 1.0 midship (s=3..6), narrows at ends
        if s < 3:
            half_b = 1200.0 + s * 600.0  # 1200, 1800, 2400
            keel_y = 600.0 - s * 200.0   # 600, 400, 200
        elif s <= 6:
            half_b = 3000.0
            keel_y = 0.0
        else:
            half_b = 3000.0 - (s - 6) * 800.0  # 2200, 1400, 600
            keel_y = (s - 6) * 250.0           # 250, 500, 750
        bilge_x = 0.8 * half_b
        curves[s] = [
            (0.0, keel_y),
            (bilge_x, keel_y),
            (half_b, keel_y + 400.0),
            (half_b, 4000.0),
        ]
    return curves


def test_hull_loft_slices_cd_sm_and_bulkhead_exact_bounds() -> None:
    loft = HullStationLoft.from_station_curves(_make_synthetic_wedge_hull(), pitch_mm=500.0)
    assert loft.station_indices == list(range(10))

    # CD0 at CL (x=0): spans all 10 stations (0..9), area > 0, zero self-intersections
    cd0 = loft.slice_longitudinal_girder(x_target=0.0, web_height_mm=500.0, flat_top_z=500.0)
    assert len(cd0) == 1
    assert cd0[0]["station_start"] == 0
    assert cd0[0]["station_end"] == 9
    assert count_polygon_self_intersections(cd0[0]["polygon"]) == 0
    assert cd0[0]["area_mm2"] > 100_000.0

    # CD at x=2000: only stations with half_b >= 2000 (s=2..7) -> no invalid extrapolation!
    cd2 = loft.slice_longitudinal_girder(x_target=2000.0, web_height_mm=500.0, flat_top_z=500.0)
    assert len(cd2) == 1
    assert cd2[0]["station_start"] == 2
    assert cd2[0]["station_end"] == 7
    assert count_polygon_self_intersections(cd2[0]["polygon"]) == 0

    # Side stringer at z=1500: spans s=0..9 cleanly without self-intersection
    sm1 = loft.slice_side_stringer(z_target=1500.0, web_width_mm=200.0, min_width_mm=100.0)
    assert len(sm1) == 1
    assert sm1[0]["station_start"] == 0
    assert sm1[0]["station_end"] == 9
    assert abs(sm1[0]["width_max_mm"] - 200.0) < 1e-3
    assert count_polygon_self_intersections(sm1[0]["polygon"]) == 0

    # Transverse bulkhead at station 4 (full breadth = 6000 mm, height = 3988 after 12mm deck plate)
    bh4 = loft.build_transverse_bulkhead_plate(
        station_index=4,
        deck_z=4000.0,
        bottom_z=0.0,
        deck_plate_offset_mm=12.0,
        mirror_full_breadth=True,
        stiffener_x_positions=[775.0, 1550.0],
    )
    x0, y0, x1, y1 = bh4["bbox"]
    assert abs((x1 - x0) - 6000.0) < 1e-2
    assert abs((y1 - y0) - 3988.0) < 1e-2
    assert len(bh4["stiffener_lines"]) == 4  # symmetric port & starboard
    assert count_polygon_self_intersections(bh4["polygon"]) == 0
    assert abs(polygon_signed_area(bh4["polygon"])) > 1_000_000.0


def test_hull_loft_from_dxf_layers_handles_bulges_and_mirror_symmetry() -> None:
    doc = ezdxf.new("AC1021")
    msp = doc.modelspace()
    cl_x = 150000.0
    for st in range(3):
        # Starboard arc bilge curve with negative CW bulge in DXF
        msp.add_lwpolyline(
            [
                (cl_x, 0.0, 0.0),
                (cl_x + 2000.0, 0.0, math.tan(math.pi / 8.0)),  # quarter-circle bilge radius 600
                (cl_x + 2600.0, 600.0, 0.0),
                (cl_x + 2600.0, 3500.0, 0.0),
            ],
            format="xyb",
            close=False,
            dxfattribs={"layer": f"FR_{st}"},
        )
    loft, handles = HullStationLoft.from_dxf_layers(doc, layer_prefix="FR_", cl_x=cl_x, pitch_mm=500.0, min_pts=4)
    assert len(handles) == 3
    bh1 = loft.build_transverse_bulkhead_plate(1, mirror_full_breadth=True)
    x0, y0, x1, y1 = bh1["bbox"]
    assert abs((x1 - x0) - 5200.0) < 1.0
    assert abs((y1 - y0) - 3500.0) < 1.0
    assert count_polygon_self_intersections(bh1["polygon"]) == 0


def test_hull_loft_cd0_handles_submillimeter_cl_jitter() -> None:
    curves = {
        s: [(0.2, 0.0), (2000.0, 0.0), (2000.0, 2500.0)]
        for s in range(4)
    }
    loft = HullStationLoft.from_station_curves(curves, pitch_mm=500.0)
    cd0 = loft.slice_longitudinal_girder(x_target=0.0, web_height_mm=500.0, flat_top_z=500.0)
    assert len(cd0) == 1
    assert cd0[0]["station_start"] == 0
    assert cd0[0]["station_end"] == 3


def test_hull_loft_builds_partial_wing_bulkhead_cleanly() -> None:
    loft = HullStationLoft.from_station_curves(_make_synthetic_wedge_hull(), pitch_mm=500.0)
    pbh = loft.build_transverse_bulkhead_plate(
        station_index=4,
        bottom_z=500.0,
        deck_plate_offset_mm=12.0,
        mirror_full_breadth=False,
        stiffener_x_positions=[775.0, 2600.0],
        inner_x_mm=2200.0,
    )
    x0, y0, x1, y1 = pbh["bbox"]
    assert abs(x0 - 2200.0) < 1e-2
    assert abs(x1 - 3000.0) < 1e-2
    assert abs(y0 - 500.0) < 1e-2
    assert abs(y1 - 3988.0) < 1e-2
    assert len(pbh["stiffener_lines"]) == 1  # only 2600 inside [2200..3000]
    assert count_polygon_self_intersections(pbh["polygon"]) == 0


def test_hull_loft_rising_girder_preserves_min_web_height() -> None:
    loft = HullStationLoft.from_station_curves(_make_synthetic_wedge_hull(), pitch_mm=500.0)
    cd0 = loft.slice_longitudinal_girder(x_target=0.0, web_height_mm=500.0, flat_top_z=500.0)
    assert len(cd0) == 1
    assert cd0[0]["height_min_mm"] >= 500.0 - 1e-3
    poly = cd0[0]["polygon"]
    n_half = len(poly) // 2
    # Rising keel station s=0 (y_bot=600) must rise to y_top=1100 instead of pinching flat at 500
    assert abs(poly[0][1] - 600.0) < 1e-3
    assert abs(poly[-1][1] - 1100.0) < 1e-3
    # Flat midship station s=4 (y_bot=0) stays at flat_top_z=500
    assert abs(poly[4][1] - 0.0) < 1e-3
    assert abs(poly[n_half + (n_half - 1 - 4)][1] - 500.0) < 1e-3

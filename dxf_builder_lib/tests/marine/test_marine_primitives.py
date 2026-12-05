"""Independent geometry, bulge, DIM, layer, immutability, and cross-profile tests for marine_primitives."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from dxf_builder_lib.marine import (
    DEFAULT_THK_COLORS,
    add_uniform_linear_dim,
    build_bilge_bracket_contour,
    carve_concave_arc_notches,
    compute_geometry_fingerprint,
    concave_arc_bulge,
    create_clean_cad_doc,
    interp_x_at_y,
    interp_y_at_x,
    load_profile,
    offset_polyline_inward,
    place_outer_margin_anchor,
    point_in_polygon,
    run_universal_cad_gates,
    sample_entity_chain_2d,
    sample_lwpolyline_bulge_safe,
    segment_hits_polygon,
    split_polyline_at_elevations,
    split_span_excluding_intervals,
    verify_concave_notches,
)
from dxf_builder_lib.marine.cad_production_gates import sha256_file


def test_interp_boundaries_and_inward_offset_deterministic() -> None:
    chain = [(100.0, 0.0), (500.0, 100.0), (900.0, 500.0), (1000.0, 1200.0)]
    assert abs(interp_y_at_x(chain, 300.0) - 50.0) < 1e-6
    assert abs(interp_x_at_y(chain, 300.0) - 700.0) < 1e-6

    off_in = offset_polyline_inward(chain, 150.0, interior_hint=(200.0, 900.0))
    assert len(off_in) == len(chain)
    # Normal offset moves vertices toward interior_hint (smaller x, larger y on sloped leg)
    assert off_in[1][0] < chain[1][0]
    assert off_in[1][1] > chain[1][1]

    # Reversed traversal with the SAME interior_hint still offsets inward to the same side
    off_in_rev = offset_polyline_inward(list(reversed(chain)), 150.0, interior_hint=(200.0, 900.0))
    assert off_in_rev[-2][0] < chain[1][0]
    assert off_in_rev[-2][1] > chain[1][1]

    # Explicit x_clamp_max caps X cleanly
    off_clamped = offset_polyline_inward(chain, 150.0, interior_hint=(1500.0, 100.0), x_clamp_max=950.0)
    assert max(px for px, _ in off_clamped) <= 950.0 + 1e-9


@pytest.mark.parametrize("radius", [8.0, 30.0, 50.0])
def test_carve_concave_notches_preserves_index0_and_reports_exact_centers(radius: float) -> None:
    # CCW closed rectangular plate with short chamfered-free straight bottom edge and vertical/top edges
    plate: list[tuple[float, float, float]] = [
        (0.0, 0.0, 0.0),
        (250.0, 0.0, 0.0),
        (500.0, 0.0, 0.0),
        (500.0, 400.0, 0.0),
        (0.0, 400.0, 0.0),
    ]
    carved, records = carve_concave_arc_notches(
        plate,
        notch_centers=[(250.0, 0.3), (250.0, 399.8)],
        radius=radius,
    )
    assert len(records) == 2
    # Vertex 0 must remain intact (non-rotating splice preserved start index)
    assert math.hypot(carved[0][0] - plate[0][0], carved[0][1] - plate[0][1]) < 1e-6

    for rec in records:
        cx, cy = rec["arc_center"]
        assert abs(math.hypot(rec["p_start"][0] - cx, rec["p_start"][1] - cy) - radius) < 1e-6
        assert abs(math.hypot(rec["p_apex"][0] - cx, rec["p_apex"][1] - cy) - radius) < 1e-6
        assert abs(math.hypot(rec["p_end"][0] - cx, rec["p_end"][1] - cy) - radius) < 1e-6

    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    ent = msp.add_lwpolyline(carved, format="xyb", close=True)
    res = verify_concave_notches(ent, target_radii=(radius,))
    assert res["all_concave"] is True
    assert res["concave_count"] == 4  # 2 notches * 2 quarter-arcs each
    assert res["convex_count"] == 0


def test_bulge_edge_cases_convex_concave_near_0_and_near_360() -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()

    # Near 0 deg CW and CCW (tiny sweep must NOT wrap to ~359 deg)
    for tiny_b in (-0.005, 0.005):
        e = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, tiny_b), (200.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb", close=False)
        pts, arcs = sample_lwpolyline_bulge_safe(e)
        assert len(arcs) == 1
        assert max(abs(y) for _, y in pts) < 1.0

    # Near 180 deg semicircle: CCW (+0.99) bows downward (-49.5), CW (-0.99) bows upward (+49.5)
    semi_ccw = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, 0.99), (100.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb", close=False)
    pts_semi_ccw, _ = sample_lwpolyline_bulge_safe(semi_ccw)
    assert -52.0 < min(y for _, y in pts_semi_ccw) < -48.0

    semi_cw = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, -0.99), (100.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb", close=False)
    pts_semi_cw, _ = sample_lwpolyline_bulge_safe(semi_cw)
    assert 48.0 < max(y for _, y in pts_semi_cw) < 52.0

    # Major arc near 360 deg (|b| = 20 => theta = 4*atan(20) ~ 348.55 deg)
    major_ccw = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, 20.0), (10.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb", close=False)
    pts_major_ccw, _ = sample_lwpolyline_bulge_safe(major_ccw)
    assert min(y for _, y in pts_major_ccw) < -90.0

    major_cw = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, -20.0), (10.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb", close=False)
    pts_major_cw, _ = sample_lwpolyline_bulge_safe(major_cw)
    assert max(y for _, y in pts_major_cw) > 90.0

    # Concave vs convex bulge helper sign check
    b_ccw = concave_arc_bulge(0.0, 0.0, (10.0, 0.0), (0.0, 10.0))
    b_cw = concave_arc_bulge(0.0, 0.0, (0.0, 10.0), (10.0, 0.0))
    assert abs(b_ccw - math.tan(math.pi / 8.0)) < 1e-9
    assert abs(b_cw + math.tan(math.pi / 8.0)) < 1e-9


def test_outer_margin_anchor_clearance_and_hit_detection() -> None:
    plate_xy = [(0.0, 0.0), (600.0, 0.0), (600.0, 400.0), (0.0, 400.0)]
    obstacle_xy = [(620.0, 120.0), (760.0, 120.0), (760.0, 280.0), (620.0, 280.0)]
    assert point_in_polygon((300.0, 200.0), plate_xy) is True
    assert point_in_polygon((700.0, 50.0), plate_xy) is False
    assert segment_hits_polygon((-10.0, 200.0), (10.0, 200.0), plate_xy) is True

    placement = place_outer_margin_anchor(
        plate_xy,
        side="right",
        margin=40.0,
        glyph_size=(80.0, 80.0),
        obstacles=[obstacle_xy],
    )
    assert placement["hits"] == 0
    x0, _, _, _ = placement["bbox"]
    assert x0 > 760.0  # stepped completely clear of obstacle_xy as well as plate_xy


@pytest.mark.parametrize("profile_id", ["MHH26_189_ENGINEER_STYLE", "DH2607_05", "GENERIC_MARINE_2D", "DH2604_02_PILOT", "DH2604_02_ENGINEER", "LS70_2615SD_PILOT", "LS70_2615SD_ENGINEER"])
def test_primitives_fixture_passes_cross_profile_gates_and_preserves_source(tmp_path: Path, profile_id: str) -> None:
    prof = load_profile(profile_id)
    fab_layer = prof["closed_fabrication_contour_layers"][0]
    open_layer = prof["open_structural_profile_layers"][0]
    datum_layer = prof["centerline_or_datum_layers"][0]
    ref_layer = (prof.get("reference_graphic_layers") or ["CHU"])[0]
    witness_layer = prof["source_witness_layers"][0]
    thk_colors = prof.get("thk_colors") or {}
    fab_color = int(thk_colors.get("s8", DEFAULT_THK_COLORS["s8"]))
    txt_style = str((prof.get("header_expectations") or {}).get("$DIMTXSTY", "MHH_REVIEW"))

    src_file = tmp_path / "immutable_source.dxf"
    src_file.write_text("0\nSECTION\n2\nEOF\n", encoding="utf-8")
    src_sha_before = sha256_file(src_file)

    doc = create_clean_cad_doc(text_style=txt_style)
    for lyr, col, lt in (
        (fab_layer, fab_color, "CONTINUOUS"),
        (open_layer, 1, "CONTINUOUS"),
        (datum_layer, 8, "CENTER2"),
        (ref_layer, 7, "CONTINUOUS"),
        (witness_layer, 3, "CONTINUOUS"),
    ):
        if lyr not in doc.layers:
            doc.layers.add(lyr, color=col, linetype=lt)
    msp = doc.modelspace()

    # Open hull line + inward offset + carved R8 notch contour + outer L glyph + uniform DIM
    hull = [(0.0, 0.0), (500.0, 0.0), (500.0, 600.0)]
    msp.add_lwpolyline(hull, close=False, dxfattribs={"layer": open_layer, "color": 1})
    msp.add_lwpolyline([(0.0, -50.0), (0.0, 650.0)], close=False, dxfattribs={"layer": datum_layer, "color": 8, "linetype": "CENTER2"})

    raw_plate = [(0.0, 0.0, 0.0), (400.0, 0.0, 0.0), (400.0, 300.0, 0.0), (0.0, 300.0, 0.0)]
    carved_plate, recs = carve_concave_arc_notches(raw_plate, [(200.0, 0.0)], radius=8.0)
    assert len(recs) == 1
    plate_ent = msp.add_lwpolyline(carved_plate, format="xyb", close=True, dxfattribs={"layer": fab_layer, "color": fab_color})

    anchor = place_outer_margin_anchor([(p[0], p[1]) for p in raw_plate], side="right", margin=30.0)
    ax0, ay0, ax1, ay1 = anchor["bbox"]
    msp.add_line((ax0, ay0), (ax0, ay1), dxfattribs={"layer": ref_layer, "color": 7})
    msp.add_line((ax0, ay0), (ax1, ay0), dxfattribs={"layer": ref_layer, "color": 7})

    dim_ent = add_uniform_linear_dim(msp, (0.0, 300.0), (400.0, 300.0), (200.0, 380.0), angle=0.0)
    assert float(doc.header["$DIMLFAC"]) == 1.0
    assert abs(float(dim_ent.get_measurement()) - 400.0) < 1e-6

    # Isolated witness box must stay strictly off fabrication layer
    msp.add_lwpolyline([(800.0, 0.0), (900.0, 0.0), (900.0, 100.0), (800.0, 100.0)], close=True, dxfattribs={"layer": witness_layer, "color": 3})

    dxf_path = tmp_path / f"fixture_{profile_id}.dxf"
    doc.saveas(dxf_path)

    src_map = tmp_path / f"src_map_{profile_id}.json"
    src_map.write_text(
        json.dumps({
            "suon_parts": [
                {
                    "handle": plate_ent.dxf.handle,
                    "geometry_fingerprint": compute_geometry_fingerprint(plate_ent),
                    "panel": "PILOT_Z1",
                    "part_code": "P-S8-1",
                    "layer": fab_layer,
                    "thickness_tag": "s8",
                    "authority_status": "PASS_WITH_SCOPE",
                }
            ]
        }),
        encoding="utf-8",
    )

    rep = run_universal_cad_gates(
        dxf_path=dxf_path,
        source_map_path=src_map,
        profile=profile_id,
        source_files=[src_file],
        source_manifest={str(src_file): src_sha_before},
        claimed_status="PARTIAL",
    )
    assert rep["source_immutability"]["status"] == "PASS"
    assert sha256_file(src_file) == src_sha_before
    for gid in (
        "G01_CLEAN_STYLES_AND_COUNTS",
        "G02_HEADER_DIMSTYLE_SYNC",
        "G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES",
        "G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8",
        "G06_STRUCTURAL_CONTOUR_INTEGRITY",
        "G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC",
        "G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY",
        "G09_CLAIM_LEVEL_MATRIX",
    ):
        assert rep["gates"][gid]["status"] == "PASS", f"{profile_id} {gid}: {rep['gates'][gid]}"


def test_sample_entity_chain_2d_handles_spline_lwpolyline_line_arc() -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()

    sp = msp.add_spline([(0.0, 0.0), (400.0, 40.0), (800.0, 300.0), (1000.0, 900.0)])
    sp_pts = sample_entity_chain_2d(sp, flatness=1.5)
    assert len(sp_pts) >= 6
    assert abs(sp_pts[0][0] - 0.0) < 1e-6 and abs(sp_pts[-1][1] - 900.0) < 1e-6

    ln = msp.add_line((10.0, 20.0), (110.0, 20.0))
    assert sample_entity_chain_2d(ln) == [(10.0, 20.0), (110.0, 20.0)]

    arc = msp.add_arc((0.0, 0.0), 100.0, 0.0, 90.0)
    arc_pts = sample_entity_chain_2d(arc)
    assert len(arc_pts) >= 9
    assert abs(arc_pts[0][0] - 100.0) < 1e-6 and abs(arc_pts[-1][1] - 100.0) < 1e-6

    lw = msp.add_lwpolyline([(0.0, 0.0), (200.0, 0.0), (200.0, 200.0)], close=False)
    lw_pts = sample_entity_chain_2d(lw)
    assert len(lw_pts) == 3


def _polygon_area_abs(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    return 0.5 * abs(sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)))


def test_split_span_split_polyline_and_bilge_bracket_contours() -> None:
    # Descending floor span subtracting girder gaps & engine bed plate width
    spans = split_span_excluding_intervals(
        0.0,
        -4000.0,
        excluded=[(-804.0, -796.0), (-622.5, -422.5), (-1604.0, -1596.0)],
        min_len=50.0,
    )
    assert spans == [
        (0.0, -422.5),
        (-622.5, -796.0),
        (-804.0, -1596.0),
        (-1604.0, -4000.0),
    ]
    # Zero overlap with excluded bed [-622.5, -422.5]
    for a, b in spans:
        lo, hi = min(a, b), max(a, b)
        assert not (lo < -422.5 and hi > -622.5)

    # Multi-elevation split on curved hull chain preserves zero gap between pieces
    hull = [
        (0.0, 0.0),
        (-4000.0, 20.0),
        (-5000.0, 80.0),
        (-5500.0, 500.0),
        (-5700.0, 1550.0),
        (-5750.0, 4800.0),
    ]
    pieces = split_polyline_at_elevations(hull, [500.0, 1550.0])
    assert len(pieces) == 3
    assert abs(pieces[0][-1][1] - 500.0) < 1e-9
    assert math.hypot(pieces[0][-1][0] - pieces[1][0][0], pieces[0][-1][1] - pieces[1][0][1]) < 1e-9
    assert abs(pieces[1][-1][1] - 1550.0) < 1e-9
    assert math.hypot(pieces[1][-1][0] - pieces[2][0][0], pieces[1][-1][1] - pieces[2][0][1]) < 1e-9

    # Case A: flat-top bilge bracket (133MH-style)
    mh_flat = build_bilge_bracket_contour(hull, x_inner_wall=-4000.0, y_floor_top=500.0)
    assert len(mh_flat) >= 4
    assert _polygon_area_abs(mh_flat) > 50_000.0
    assert any(abs(p[0] + 4000.0) < 1e-6 and abs(p[1] - 500.0) < 1e-6 for p in mh_flat)

    # Case B: curved bilge-knee lower segment (21SN1-style) stopping cleanly at y_side_split=1550
    mh_knee = build_bilge_bracket_contour(
        hull,
        x_inner_wall=-4000.0,
        y_floor_top=500.0,
        y_side_split=1550.0,
        side_depth=180.0,
        interior_hint=(-4000.0, 1000.0),
    )
    assert len(mh_knee) >= 5
    assert _polygon_area_abs(mh_knee) > 50_000.0
    assert max(p[1] for p in mh_knee) <= 1550.0 + 1e-6


def _signed_area(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    return 0.5 * sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))


def test_build_bilge_bracket_contour_generalization_edge_cases() -> None:
    # Arbitrary non-DH2604 vessel dimensions + reversed input invariance + port/starboard parity + bulge flattening
    port_hull = [
        (0.0, 0.0),
        (-4650.0, 0.0),
        (-5200.0, 90.0),
        (-5650.0, 420.0),
        (-5860.0, 620.0),
        (-5980.0, 1280.0),
        (-6000.0, 1950.0),
        (-6000.0, 4900.0),
    ]
    stbd_hull = [(-x, y) for x, y in port_hull]

    p_ccw = build_bilge_bracket_contour(
        port_hull, x_inner_wall=-4650.0, y_floor_top=620.0, y_side_split=1950.0, side_depth=220.0, ensure_ccw=True
    )
    p_rev = build_bilge_bracket_contour(
        list(reversed(port_hull)), x_inner_wall=-4650.0, y_floor_top=620.0, y_side_split=1950.0, side_depth=220.0, ensure_ccw=True
    )
    s_ccw = build_bilge_bracket_contour(
        stbd_hull, x_inner_wall=4650.0, y_floor_top=620.0, y_side_split=1950.0, side_depth=220.0, ensure_ccw=True
    )

    assert len(p_ccw) == len(p_rev)
    for (ax, ay), (bx, by) in zip(p_ccw, p_rev):
        assert math.hypot(ax - bx, ay - by) < 1e-9

    # Mirror symmetry + positive CCW winding on BOTH port & starboard without losing bottom-inner anchor
    assert _signed_area(p_ccw) > 50_000.0
    assert _signed_area(s_ccw) > 50_000.0
    assert abs(_polygon_area_abs(p_ccw) - _polygon_area_abs(s_ccw)) < 1e-6
    assert abs(p_ccw[0][0] + 4650.0) < 1e-6 and abs(s_ccw[0][0] - 4650.0) < 1e-6
    assert abs(max(y for _, y in p_ccw) - 1950.0) < 1e-6
    assert abs(max(y for _, y in s_ccw) - 1950.0) < 1e-6

    # Bulged LWPOLYLINE bilge chain (near-0 and 90-deg quarter-arc segments) via sample_entity_chain_2d
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    lw_hull = msp.add_lwpolyline(
        [
            (0.0, 0.0, 0.0),
            (-4500.0, 0.0, 0.005),      # near-0 deg gentle rise
            (-5200.0, 60.0, -0.41421356),  # smooth bilge arc into side
            (-5900.0, 760.0, 0.0),
            (-5950.0, 2200.0, 0.0),
            (-5950.0, 4800.0, 0.0),
        ],
        format="xyb",
        close=False,
    )
    sampled_hull = sample_entity_chain_2d(lw_hull)
    mh_bulged = build_bilge_bracket_contour(
        sampled_hull, x_inner_wall=-4500.0, y_floor_top=520.0, y_side_split=2200.0, side_depth=190.0, ensure_ccw=True
    )
    assert len(mh_bulged) >= 6
    assert _signed_area(mh_bulged) > 50_000.0
    assert any(abs(p[0] + 4500.0) < 1e-6 and abs(p[1] - 520.0) < 1e-6 for p in mh_bulged)
    assert abs(max(y for _, y in mh_bulged) - 2200.0) < 1e-6

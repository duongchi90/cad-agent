"""Independent unit & negative tests for G10-G15 marine engineering gates."""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
import pytest

from dxf_builder_lib.marine import (
    add_uniform_linear_dim,
    compute_geometry_fingerprint,
    create_clean_cad_doc,
    merge_gate_reports,
    run_artifact_coherence_gate,
    run_cross_zone_3d_consistency_gate,
    run_engineering_gates,
    run_universal_cad_gates,
)
from dxf_builder_lib.marine.engineering_gates import REQUIRED_G15_CORE_ROSTER


def _build_clean_engineering_fixture(tmp_path: Path, profile_id: str = "GENERIC_MARINE_2D") -> dict[str, Path]:
    # Independent source DXF containing reference entities with matching 1:1 dimensions
    src_doc = create_clean_cad_doc(layers=[("CURVES", 1, "CONTINUOUS")])
    smsp = src_doc.modelspace()
    sp1 = smsp.add_lwpolyline([(100.0, 100.0), (1600.0, 100.0), (1600.0, 600.0), (100.0, 600.0)], close=False, dxfattribs={"layer": "CURVES"})
    sp2 = smsp.add_lwpolyline([(2000.0, 100.0), (3500.0, 100.0), (3500.0, 600.0), (2000.0, 600.0)], close=False, dxfattribs={"layer": "CURVES"})
    sp3 = smsp.add_lwpolyline([(100.0, 5200.0), (2100.0, 5200.0), (2100.0, 5700.0), (100.0, 5700.0)], close=False, dxfattribs={"layer": "CURVES"})
    src_dxf = tmp_path / "source_ref.dxf"
    src_doc.saveas(src_dxf)

    doc = create_clean_cad_doc(
        dimstyle_name="1-50",
        text_style="Standard",
        active_layer="Dim",
        layers=[
            ("SUON", 7, "CONTINUOUS"),
            ("CURVES", 1, "CONTINUOUS"),
            ("CHUAN", 8, "CENTER2"),
            ("DOTHI", 8, "CONTINUOUS"),
            ("REVIEW_WITNESS", 30, "CONTINUOUS"),
            ("Dim", 8, "CONTINUOUS"),
        ],
    )
    msp = doc.modelspace()

    # Touching fabrication plates in ZONE_A (p1 right x=1600 touches p2 left x=1600) and ZONE_B
    p1 = msp.add_lwpolyline([(100.0, 100.0), (1600.0, 100.0), (1600.0, 600.0), (100.0, 600.0)], close=True, dxfattribs={"layer": "SUON", "color": 4})
    p2 = msp.add_lwpolyline([(1600.0, 100.0), (3100.0, 100.0), (3100.0, 600.0), (1600.0, 600.0)], close=True, dxfattribs={"layer": "SUON", "color": 4})
    p3 = msp.add_lwpolyline([(100.0, 5200.0), (2100.0, 5200.0), (2100.0, 5700.0), (100.0, 5700.0)], close=True, dxfattribs={"layer": "SUON", "color": 4})

    # Reference CURVES linked via source_handle for independent 1:1 check
    c1 = msp.add_lwpolyline([(100.0, 100.0), (1600.0, 100.0), (1600.0, 600.0), (100.0, 600.0)], close=False, dxfattribs={"layer": "CURVES", "color": 1})
    c2 = msp.add_lwpolyline([(2000.0, 100.0), (3500.0, 100.0), (3500.0, 600.0), (2000.0, 600.0)], close=False, dxfattribs={"layer": "CURVES", "color": 1})
    c3 = msp.add_lwpolyline([(100.0, 5200.0), (2100.0, 5200.0), (2100.0, 5700.0), (100.0, 5700.0)], close=False, dxfattribs={"layer": "CURVES", "color": 1})

    # Well-separated TEXT labels (well above contours)
    msp.add_text("PART_A1", dxfattribs={"layer": "DOTHI", "color": 7, "height": 80.0, "style": "Standard", "insert": (150.0, 950.0)})
    msp.add_text("PART_A2", dxfattribs={"layer": "DOTHI", "color": 7, "height": 80.0, "style": "Standard", "insert": (1650.0, 950.0)})
    msp.add_text("PART_B1", dxfattribs={"layer": "DOTHI", "color": 7, "height": 80.0, "style": "Standard", "insert": (150.0, 6050.0)})

    # 10 vertex-bound DIMENSION entities snapped directly to contour vertices (dist = 0.0)
    dim_specs_a = [
        ((100.0, 100.0), (1600.0, 100.0), (850.0, -350.0), 0.0),
        ((1600.0, 100.0), (3100.0, 100.0), (2350.0, -350.0), 0.0),
        ((100.0, 600.0), (1600.0, 600.0), (850.0, 1450.0), 0.0),
        ((1600.0, 600.0), (3100.0, 600.0), (2350.0, 1450.0), 0.0),
        ((100.0, 100.0), (100.0, 600.0), (-250.0, 350.0), 90.0),
    ]
    dim_specs_b = [
        ((100.0, 5200.0), (2100.0, 5200.0), (1100.0, 4800.0), 0.0),
        ((100.0, 5700.0), (2100.0, 5700.0), (1100.0, 6500.0), 0.0),
        ((100.0, 5200.0), (100.0, 5700.0), (-250.0, 5450.0), 90.0),
        ((2100.0, 5200.0), (2100.0, 5700.0), (2550.0, 5450.0), 90.0),
        ((100.0, 5700.0), (2100.0, 5700.0), (1100.0, 7050.0), 0.0),
    ]
    for p1d, p2d, bsd, ang in dim_specs_a + dim_specs_b:
        add_uniform_linear_dim(msp, p1d, p2d, bsd, angle=ang, dimstyle="1-50", layer="Dim")

    dxf_path = tmp_path / "clean_eng.dxf"
    doc.saveas(dxf_path)

    zone_bboxes = {
        "ZONE_A": [-400.0, -500.0, 4800.0, 2200.0],
        "ZONE_B": [-400.0, 4600.0, 4800.0, 7600.0],
    }
    records = [
        {"part_code": "A1", "panel": "ZONE_A", "layer": "SUON", "handle": p1.dxf.handle, "dwg_handle": "D1", "geometry_fingerprint": compute_geometry_fingerprint(p1), "authority_status": "PASS_WITH_SCOPE", "role": "CLOSED_FABRICATION_CONTOUR"},
        {"part_code": "A2", "panel": "ZONE_A", "layer": "SUON", "handle": p2.dxf.handle, "dwg_handle": "D2", "geometry_fingerprint": compute_geometry_fingerprint(p2), "authority_status": "PASS_WITH_SCOPE", "role": "CLOSED_FABRICATION_CONTOUR"},
        {"part_code": "B1", "panel": "ZONE_B", "layer": "SUON", "handle": p3.dxf.handle, "dwg_handle": "D3", "geometry_fingerprint": compute_geometry_fingerprint(p3), "authority_status": "PASS_WITH_SCOPE", "role": "CLOSED_FABRICATION_CONTOUR"},
        {"part_code": "C1", "panel": "ZONE_A", "layer": "CURVES", "handle": c1.dxf.handle, "dwg_handle": "D4", "source_handle": sp1.dxf.handle, "geometry_fingerprint": compute_geometry_fingerprint(c1), "authority_status": "PASS_WITH_SCOPE", "role": "SOURCE_ENTITY"},
        {"part_code": "C2", "panel": "ZONE_A", "layer": "CURVES", "handle": c2.dxf.handle, "dwg_handle": "D5", "source_handle": sp2.dxf.handle, "geometry_fingerprint": compute_geometry_fingerprint(c2), "authority_status": "PASS_WITH_SCOPE", "role": "SOURCE_ENTITY"},
        {"part_code": "C3", "panel": "ZONE_B", "layer": "CURVES", "handle": c3.dxf.handle, "dwg_handle": "D6", "source_handle": sp3.dxf.handle, "geometry_fingerprint": compute_geometry_fingerprint(c3), "authority_status": "PASS_WITH_SCOPE", "role": "SOURCE_ENTITY"},
    ]
    smap = {
        "run_id": "RUN_CLEAN_1",
        "vessel_id": "SYNTHETIC_VESSEL",
        "zone_bboxes": zone_bboxes,
        "suon_parts": records,
    }
    reg = {"vessel_id": "SYNTHETIC_VESSEL", "parts": [
        {"part_code": r["part_code"], "layer": r["layer"], "authority_status": r["authority_status"]} for r in records
    ]}
    bom = {"vessel_id": "SYNTHETIC_VESSEL", "rows": [
        {"part_code": r["part_code"], "layer": r["layer"], "X1": 1, "X2": 1} for r in records
    ]}

    smap_p = tmp_path / "SOURCE_MAP.json"
    reg_p = tmp_path / "PART_REGISTRY.json"
    bom_p = tmp_path / "BOM.json"
    smap_p.write_text(json.dumps(smap, indent=2), encoding="utf-8")
    reg_p.write_text(json.dumps(reg, indent=2), encoding="utf-8")
    bom_p.write_text(json.dumps(bom, indent=2), encoding="utf-8")
    return {
        "dxf": dxf_path,
        "source_dxf": src_dxf,
        "source_map": smap_p,
        "part_registry": reg_p,
        "bom": bom_p,
        "profile": profile_id,
        "p1_handle": p1.dxf.handle,
        "p2_handle": p2.dxf.handle,
    }


def test_g10_g13_clean_fixture_passes_and_merges_with_independent_source(tmp_path: Path) -> None:
    fx = _build_clean_engineering_fixture(tmp_path)
    g10_13 = run_engineering_gates(
        dxf_path=fx["dxf"],
        source_map_path=fx["source_map"],
        part_registry_path=fx["part_registry"],
        bom_path=fx["bom"],
        profile=fx["profile"],
        source_scale_check_dxf=fx["source_dxf"],
        seam_pairs=[{"id": "A1_TO_A2", "handle_a": fx["p1_handle"], "handle_b": fx["p2_handle"]}],
        min_closed_contours=3,
        min_group_counts={"ZONE_A": 2, "ZONE_B": 1},
        min_total_dims=10,
        min_dims_per_zone={"ZONE_A": 4, "ZONE_B": 4},
        require_native_dwg_handles=True,
    )
    assert g10_13["overall_pass"] is True, g10_13
    assert g10_13["gates"]["G10_TRUE_SCALE_AND_FABRICATION_COVERAGE"]["builder_expected_dims_ignored"] is True
    assert g10_13["gates"]["G12_STRUCTURAL_TOPOLOGY_AND_SEAM"]["builder_seam_metadata_ignored"] is True
    assert g10_13["gates"]["G13_DIM_COMPLETENESS_AND_SYNC"]["bound_dimension_count"] == 10

    g01_09 = run_universal_cad_gates(
        dxf_path=fx["dxf"],
        source_map_path=fx["source_map"],
        profile=fx["profile"],
        skip_autocad=True,
        claimed_status="PARTIAL",
    )
    merged = merge_gate_reports(g01_09, g10_13, run_id="RUN_CLEAN_1")
    assert merged["overall_pass"] is False
    assert merged["offline_executed_pass"] is True
    assert merged["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"


def test_g10_requires_independent_source_and_rejects_anisotropic_scale(tmp_path: Path) -> None:
    fx = _build_clean_engineering_fixture(tmp_path)
    # 1) Calling G10 WITHOUT any independent source DXF must FAIL even if expected_dims existed
    rep_no_src = run_engineering_gates(dxf_path=fx["dxf"], source_map_path=fx["source_map"], profile=fx["profile"])
    assert rep_no_src["gates"]["G10_TRUE_SCALE_AND_FABRICATION_COVERAGE"]["status"] == "FAIL"
    assert rep_no_src["gates"]["G10_TRUE_SCALE_AND_FABRICATION_COVERAGE"]["scale_verification_mode"] == "MISSING_INDEPENDENT_SOURCE"

    # 2) Scaled-down CURVES entity vs independent source must FAIL G10
    sdoc = ezdxf.readfile(fx["source_dxf"])
    for e in sdoc.modelspace().query("LWPOLYLINE"):
        pts = list(e.get_points("xy"))
        e.set_points([(x * 2.0, y * 1.5) for x, y in pts], format="xy")
        break
    bad_src = tmp_path / "distorted_src.dxf"
    sdoc.saveas(bad_src)
    rep_scale = run_engineering_gates(
        dxf_path=fx["dxf"], source_map_path=fx["source_map"], profile=fx["profile"], source_scale_check_dxf=bad_src
    )
    assert rep_scale["gates"]["G10_TRUE_SCALE_AND_FABRICATION_COVERAGE"]["status"] == "FAIL"
    assert rep_scale["gates"]["G10_TRUE_SCALE_AND_FABRICATION_COVERAGE"]["scale_violation_count"] == 1


def test_g11_catches_dim_mtext_vs_text_and_contour_edge_collision(tmp_path: Path) -> None:
    fx = _build_clean_engineering_fixture(tmp_path)
    doc = ezdxf.readfile(fx["dxf"])
    msp = doc.modelspace()
    # Place TEXT colliding with DIMENSION MTEXT ("1500") at (850, -350) AND another TEXT cutting contour p1
    msp.add_text("DIM_COLLIDER", dxfattribs={"layer": "DOTHI", "color": 7, "height": 90.0, "insert": (840.0, -350.0)})
    msp.add_text("EDGE_CUTTER", dxfattribs={"layer": "DOTHI", "color": 7, "height": 120.0, "insert": (400.0, 560.0)})
    bad_dxf = tmp_path / "g11_collisions.dxf"
    doc.saveas(bad_dxf)

    rep = run_engineering_gates(
        dxf_path=bad_dxf,
        source_map_path=fx["source_map"],
        profile=fx["profile"],
        source_scale_check_dxf=fx["source_dxf"],
    )
    g11 = rep["gates"]["G11_LAYOUT_AND_TEXT_COLLISION"]
    assert g11["status"] == "FAIL"
    assert g11["dim_vs_text_collision_count"] >= 1
    assert g11["text_or_dim_edge_collision_count"] >= 1


def test_g12_ignores_fake_seam_metadata_and_measures_real_dxf_gap(tmp_path: Path) -> None:
    fx = _build_clean_engineering_fixture(tmp_path)
    doc = ezdxf.readfile(fx["dxf"])
    msp = doc.modelspace()
    # Shift p2 25mm right so real DXF gap A1->A2 is 25mm
    p2 = msp.entitydb.get(fx["p2_handle"])
    pts = [(x + 25.0, y) for x, y in p2.get_points("xy")]
    p2.set_points(pts, format="xy")
    bad_dxf = tmp_path / "shifted_gap.dxf"
    doc.saveas(bad_dxf)

    # Inject lying metadata gap_mm=0.0 into SOURCE_MAP — G12 MUST ignore it and FAIL!
    smap = json.loads(fx["source_map"].read_text(encoding="utf-8"))
    smap["seam_checks"] = [{"id": "A1_TO_A2", "gap_mm": 0.0, "max_tol_mm": 2.0}]
    smap["suon_parts"][1]["geometry_fingerprint"] = compute_geometry_fingerprint(p2)
    bad_smap = tmp_path / "LYING_SMAP.json"
    bad_smap.write_text(json.dumps(smap), encoding="utf-8")

    rep = run_engineering_gates(
        dxf_path=bad_dxf,
        source_map_path=bad_smap,
        profile=fx["profile"],
        source_scale_check_dxf=fx["source_dxf"],
        seam_pairs=[{"id": "A1_TO_A2", "handle_a": fx["p1_handle"], "handle_b": fx["p2_handle"]}],
    )
    g12 = rep["gates"]["G12_STRUCTURAL_TOPOLOGY_AND_SEAM"]
    assert g12["status"] == "FAIL"
    assert g12["seam_failure_count"] == 1
    assert abs(g12["seam_failures"][0]["gap_mm"] - 25.0) < 0.1


def test_g13_rejects_unbound_floating_dim_even_when_dim_count_sufficient(tmp_path: Path) -> None:
    fx = _build_clean_engineering_fixture(tmp_path)
    doc = ezdxf.readfile(fx["dxf"])
    msp = doc.modelspace()
    # Add 11th DIM anchored in empty air (not touching any contour vertex)
    add_uniform_linear_dim(msp, (2200.0, 1200.0), (3500.0, 1200.0), (2850.0, 1450.0), angle=0.0, dimstyle="1-50", layer="Dim")
    bad_dxf = tmp_path / "floating_dim.dxf"
    doc.saveas(bad_dxf)

    rep = run_engineering_gates(
        dxf_path=bad_dxf,
        source_map_path=fx["source_map"],
        part_registry_path=fx["part_registry"],
        bom_path=fx["bom"],
        profile=fx["profile"],
        source_scale_check_dxf=fx["source_dxf"],
        min_total_dims=10,
        require_native_dwg_handles=True,
    )
    g13 = rep["gates"]["G13_DIM_COMPLETENESS_AND_SYNC"]
    assert g13["status"] == "FAIL"
    assert g13["dimension_count"] == 11
    assert g13["unbound_dimension_count"] == 1


def test_g15_catches_stale_artifact_run_id_mismatch(tmp_path: Path) -> None:
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps({"run_id": "RUN_NEW", "candidate_dxf_sha256": "abc"}), encoding="utf-8")
    b.write_text(json.dumps({"run_id": "RUN_OLD", "candidate_dxf_sha256": "abc"}), encoding="utf-8")

    rep_bad = run_artifact_coherence_gate("RUN_NEW", {"a": a, "b": b}, {"candidate_dxf_sha256": "abc"})
    assert rep_bad["status"] == "FAIL"
    assert rep_bad["coherence_verdict"] == "STALE_ARTIFACT_SET"

    b.write_text(json.dumps({"run_id": "RUN_NEW", "candidate_dxf_sha256": "abc"}), encoding="utf-8")
    rep_ok = run_artifact_coherence_gate(
        "RUN_NEW",
        {"a": a, "b": b},
        {"candidate_dxf_sha256": "abc"},
        required_artifacts=("a", "b"),
    )
    assert rep_ok["status"] == "PASS"
    assert rep_ok["coherence_verdict"] == "COHERENT"


def test_g15_catches_stale_dxf_path_and_corrupted_zoom_png_hash(tmp_path: Path) -> None:
    from dxf_builder_lib.marine.cad_production_gates import sha256_file

    new_dxf = tmp_path / "new.dxf"
    old_dxf = tmp_path / "old.dxf"
    png_file = tmp_path / "view1.png"
    new_dxf.write_bytes(b"NEW_DXF_BYTES")
    old_dxf.write_bytes(b"OLD_DXF_BYTES")
    png_file.write_bytes(b"FAKE_PNG_BYTES")

    new_sha = sha256_file(new_dxf)
    png_sha = sha256_file(png_file)

    zoom_manifest = tmp_path / "ZOOM_MANIFEST.json"
    zoom_manifest.write_text(
        json.dumps({
            "run_id": "RUN_1",
            "dxf_path": str(old_dxf),
            "views": [{"name": "view1.png", "path": str(png_file), "sha256": "deadbeef"}],
        }),
        encoding="utf-8",
    )
    rep_bad = run_artifact_coherence_gate(
        expected_run_id="RUN_1",
        artifact_paths={"ZOOM_MANIFEST": zoom_manifest},
        expected_hashes={"candidate_dxf_sha256": new_sha},
        expected_paths={"dxf_path": new_dxf},
        expected_view_hashes={"view1.png": png_sha},
    )
    assert rep_bad["status"] == "FAIL"
    assert rep_bad["coherence_verdict"] == "STALE_ARTIFACT_SET"
    reasons = {it["reason"] for it in rep_bad["stale_items"]}
    assert "PATH_MISMATCH:dxf_path" in reasons
    assert "REFERENCED_FILE_HASH_MISMATCH:dxf_path" in reasons
    assert "VIEW_HASH_MISMATCH:view1.png" in reasons

    zoom_manifest.write_text(
        json.dumps({
            "run_id": "RUN_1",
            "dxf_path": str(new_dxf),
            "views": [{"name": "view1.png", "path": str(png_file), "sha256": png_sha}],
        }),
        encoding="utf-8",
    )
    rep_ok = run_artifact_coherence_gate(
        expected_run_id="RUN_1",
        artifact_paths={"ZOOM_MANIFEST": zoom_manifest},
        expected_hashes={"candidate_dxf_sha256": new_sha},
        expected_paths={"dxf_path": new_dxf},
        expected_view_hashes={"view1.png": png_sha},
        required_artifacts=("ZOOM_MANIFEST",),
    )
    assert rep_ok["status"] == "PASS"
    assert rep_ok["checked_nested_files_count"] == 2


def test_g14_catches_bulkhead_3d_mismatch_and_undeclared_witness_gap(tmp_path: Path) -> None:
    from dxf_builder_lib.marine import build_fullship_1to1, load_and_validate_vessel_spec, run_cross_zone_3d_consistency_gate
    from .test_fullship_builder import _make_v2_spec_and_loft

    spec, loft = _make_v2_spec_and_loft()
    load_and_validate_vessel_spec(spec)
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="RUN_G14")

    # Mutate bulkhead BH_S0 width in DXF and inject undeclared open_gap_id in SOURCE_MAP
    doc = ezdxf.readfile(res["dxf_path"])
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    for rec in smap["suon_parts"]:
        if rec["part_code"] == "BH_S0":
            be = doc.entitydb.get(rec["handle"])
            pts = list(be.get_points("xy"))
            mid_x = 0.5 * (min(x for x, _ in pts) + max(x for x, _ in pts))
            be.set_points([(x + (500.0 if x > mid_x else 0.0), y) for x, y in pts], format="xy")
        elif rec["layer"] == "REVIEW_WITNESS":
            rec["open_gaps"] = ["UNDECLARED_FAKE_GAP"]
    bad_dxf = tmp_path / "bad_g14.dxf"
    doc.saveas(bad_dxf)
    bad_smap = tmp_path / "bad_g14_smap.json"
    bad_smap.write_text(json.dumps(smap), encoding="utf-8")

    g14 = run_cross_zone_3d_consistency_gate(bad_dxf, bad_smap, spec, loft)
    assert g14["status"] == "FAIL"
    checks = {m["check"] for m in g14["mismatches"]}
    assert "3C_BH_EXACT_MATCH_3A" in checks
    assert "3D_WITNESS_GAP_DECLARED" in checks


def test_g12_distinguishes_touching_gap_and_overlap(tmp_path: Path) -> None:
    from dxf_builder_lib.marine.engineering_gates import classify_seam_pair_2d

    poly_a = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    poly_touch = [(100.0, 0.0), (200.0, 0.0), (200.0, 100.0), (100.0, 100.0)]
    poly_gap = [(115.0, 0.0), (215.0, 0.0), (215.0, 100.0), (115.0, 100.0)]
    poly_overlap = [(80.0, 10.0), (180.0, 10.0), (180.0, 90.0), (80.0, 90.0)]

    assert classify_seam_pair_2d(poly_a, poly_touch)["relation"] == "TOUCHING"
    assert classify_seam_pair_2d(poly_a, poly_gap)["relation"] == "GAP"
    assert classify_seam_pair_2d(poly_a, poly_overlap)["relation"] == "OVERLAP"

    # Full DXF check: overlap seam fails G12 even though min_distance == 0.0!
    fx = _build_clean_engineering_fixture(tmp_path)
    doc = ezdxf.readfile(fx["dxf"])
    msp = doc.modelspace()
    p2 = msp.entitydb.get(fx["p2_handle"])
    p2.set_points([(x - 40.0, y) for x, y in p2.get_points("xy")], format="xy")
    bad_dxf = tmp_path / "overlap_seam.dxf"
    doc.saveas(bad_dxf)

    rep = run_engineering_gates(
        dxf_path=bad_dxf,
        source_map_path=fx["source_map"],
        profile=fx["profile"],
        source_scale_check_dxf=fx["source_dxf"],
        seam_pairs=[{"id": "A1_OVERLAP_A2", "handle_a": fx["p1_handle"], "handle_b": fx["p2_handle"]}],
    )
    g12 = rep["gates"]["G12_STRUCTURAL_TOPOLOGY_AND_SEAM"]
    assert g12["status"] == "FAIL"
    assert g12["seam_overlap_count"] == 1


def test_g14_fails_when_cd1_girder_height_is_doubled(tmp_path: Path) -> None:
    from dxf_builder_lib.marine import build_fullship_1to1, load_and_validate_vessel_spec, run_cross_zone_3d_consistency_gate
    from .test_fullship_builder import _make_v2_spec_and_loft

    spec, loft = _make_v2_spec_and_loft()
    load_and_validate_vessel_spec(spec)
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="RUN_CD1")
    doc = ezdxf.readfile(res["dxf_path"])
    msp = doc.modelspace()
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))

    # Double top-edge height of CD1 in 3B -> G14 MUST catch 3B_CD_HEIGHT_MATCH_3A!
    cd1_rec = next(r for r in smap["suon_parts"] if r["part_code"] == "CD1")
    ent = msp.entitydb.get(cd1_rec["handle"])
    pts = list(ent.get_points("xy"))
    y_bot = min(y for _, y in pts)
    n_half = len(pts) // 2
    doubled = [pts[i] if i < n_half else (pts[i][0], y_bot + 2.0 * (pts[i][1] - y_bot)) for i in range(len(pts))]
    ent.set_points(doubled, format="xy")
    bad_dxf = tmp_path / "doubled_cd1.dxf"
    doc.saveas(bad_dxf)

    g14 = run_cross_zone_3d_consistency_gate(bad_dxf, res["source_map_path"], spec, loft)
    assert g14["status"] == "FAIL"
    assert any(m["check"] == "3B_CD_HEIGHT_MATCH_3A" and m.get("code") == "CD1" for m in g14["mismatches"])


def test_g15_rejects_tampered_bom_content_and_run_id_only_artifact(tmp_path: Path) -> None:
    from dxf_builder_lib.marine.cad_production_gates import sha256_file

    bom_p = tmp_path / "BOM.json"
    hs_p = tmp_path / "HANDOFF_SUMMARY.json"
    dxf_p = tmp_path / "cand.dxf"
    src_p = tmp_path / "src.dxf"
    dxf_p.write_bytes(b"CAND_DXF")
    src_p.write_bytes(b"SRC_DXF")

    bom_p.write_text(json.dumps({"run_id": "RUN_1", "vessel_id": "V1", "rows": [{"part_code": "P1"}]}), encoding="utf-8")
    bom_sha = sha256_file(bom_p)
    hs_p.write_text(
        json.dumps({
            "run_id": "RUN_1",
            "vessel_id": "V1",
            "candidate_dxf_sha256": sha256_file(dxf_p),
            "source_dxf_sha256": sha256_file(src_p),
            "artifact_sha256_map": {"BOM": bom_sha},
        }),
        encoding="utf-8",
    )

    rep_ok = run_artifact_coherence_gate(
        "RUN_1",
        {"BOM": bom_p, "HANDOFF_SUMMARY": hs_p},
        {"candidate_dxf_sha256": sha256_file(dxf_p), "source_dxf_sha256": sha256_file(src_p)},
        required_artifacts=("BOM", "HANDOFF_SUMMARY"),
    )
    assert rep_ok["status"] == "PASS"
    assert rep_ok["artifact_sha256_map"]["BOM"] == bom_sha

    # Tamper BOM content while preserving run_id -> MUST FAIL G15!
    bom_p.write_text(json.dumps({"run_id": "RUN_1", "vessel_id": "V1", "rows": [{"part_code": "TAMPERED"}]}), encoding="utf-8")
    rep_tamper = run_artifact_coherence_gate(
        "RUN_1",
        {"BOM": bom_p, "HANDOFF_SUMMARY": hs_p},
        {"candidate_dxf_sha256": sha256_file(dxf_p), "source_dxf_sha256": sha256_file(src_p)},
    )
    assert rep_tamper["status"] == "FAIL"
    assert any("HANDOFF_ARTIFACT_HASH_MISMATCH:BOM" in str(it["reason"]) for it in rep_tamper["stale_items"])

    # Run-id-only stripped BOM -> MUST FAIL G15 with MISSING_MANDATORY_FIELD!
    bom_p.write_text(json.dumps({"run_id": "RUN_1"}), encoding="utf-8")
    rep_stripped = run_artifact_coherence_gate(
        "RUN_1",
        {"BOM": bom_p},
        {},
    )
    assert rep_stripped["status"] == "FAIL"
    assert any(it["reason"] == "MISSING_MANDATORY_FIELD:rows" for it in rep_stripped["stale_items"])


def _build_full_gate_evidence_fixture() -> tuple[dict, dict, dict]:
    """Return realistic evidence-backed g01_09, g10_13, extra_ok payloads for fail-closed merger tests."""
    zero_dim = {
        "unjustified_text_overrides": 0,
        "override_hiding_mismatch": 0,
        "unjustified_dstyle_dims": 0,
        "wrong_dimstyle": 0,
        "missing_block": 0,
    }
    rec_g05 = {
        "primary_dwg_sha256_before": "a" * 64,
        "primary_dwg_sha256_after": "a" * 64,
        "input_sha256": "a" * 64,
        "input_sha256_after": "a" * 64,
        "read_only_mask_used": False,
        "input_immutable": True,
        "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED",
        "exit_code": 0,
        "output_sha256": "b" * 64,
        "reconciliation": {
            "status": "VERIFIED",
            "fab_contours_reconciled": True,
            "dwg_input_sha256": "a" * 64,
            "output_dxf_sha256": "b" * 64,
            "source_dxf_sha256": "s" * 64,
            "dim_delta": 0,
            "distinct_from_audit_dxf": True,
            "ordered_signed_bulge_verified": True,
        },
    }
    rec_g04 = {
        "primary_dwg_sha256_before": "a" * 64,
        "primary_dwg_sha256_after": "a" * 64,
        "input_sha256": "a" * 64,
        "input_sha256_after": "a" * 64,
        "read_only_mask_used": False,
        "input_immutable": True,
        "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED",
        "exit_code": 0,
        "output_sha256": "c" * 64,
        "reconciliation": {
            "status": "VERIFIED",
            "fab_contours_reconciled": True,
            "dwg_input_sha256": "a" * 64,
            "output_dxf_sha256": "c" * 64,
            "source_dxf_sha256": "s" * 64,
            "dim_delta": 1,
            "distinct_from_audit_dxf": True,
            "ordered_signed_bulge_verified": True,
        },
    }
    g01_09 = {
        "overall_pass": True,
        "profile_id": "GENERIC_MARINE_2D",
        "source_immutability": {
            "status": "PASS",
            "files": [{"path": "src.dxf", "sha256_before": "s" * 64, "sha256_after": "s" * 64, "unchanged": True, "manifest_match": True}],
        },
        "status_buckets": {"quarantined_open_gap_count": 0},
        "gates": {
            "G01_CLEAN_STYLES_AND_COUNTS": {"status": "PASS", "disallowed_dimstyles": [], "disallowed_text_styles": []},
            "G02_HEADER_DIMSTYLE_SYNC": {"status": "PASS", "dxf_header_mismatches": {}, "roundtrip_header_mismatches": {}, "roundtrip_disallowed_dimstyles": []},
            "G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES": {"status": "PASS", "dxf_dim_audit": zero_dim, "roundtrip_dim_audit": {**zero_dim, "nonuniform_mtext": 0}},
            "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE": {"status": "PASS", "found": True, "unjustified_dstyle_overrides": [], "native_receipt": rec_g04},
            "G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8": {"status": "PASS", "dxf_utf8_status": "PASS", "native_audit_status": "PASS_0_0", "roundtrip_question_mark_count": 0, "native_receipt": rec_g05},
            "G06_STRUCTURAL_CONTOUR_INTEGRITY": {"status": "PASS", "open_fabrication_contour_count": 0, "bulge_sample_errors": 0},
            "G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC": {"status": "PASS", "fingerprint_mismatch_count": 0, "missing_dxf_entities": 0, "fabrication_color_thickness_mismatches": 0, "missing_or_mismatched_dwg_handles": 0, "zone1_duplicate_part_codes": {}},
            "G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY": {"status": "PASS", "provisional_items_on_fabrication_layers": [], "dishonest_audit_claims": []},
            "G09_CLAIM_LEVEL_MATRIX": {"status": "PASS", "claimed_status": "PARTIAL", "open_gap_count": 0, "stale_primary_dwg_warning": None},
        },
    }
    g10_13 = {
        "overall_pass": True,
        "gates": {
            "G10_TRUE_SCALE_AND_FABRICATION_COVERAGE": {"status": "PASS", "scale_violation_count": 0, "missing_group_counts": {}, "closed_fabrication_contour_count": 20, "min_closed_contours": 20},
            "G11_LAYOUT_AND_TEXT_COLLISION": {"status": "PASS", "zone_overlap_count": 0, "panel_overlap_count": 0, "text_collision_count": 0, "dim_mtext_collision_count": 0, "dim_vs_text_collision_count": 0, "text_or_dim_edge_collision_count": 0, "out_of_zone_count": 0},
            "G12_STRUCTURAL_TOPOLOGY_AND_SEAM": {"status": "PASS", "self_intersection_count": 0, "degenerate_contour_count": 0, "seam_failure_count": 0, "seam_overlap_count": 0, "sn_clearance_failure_count": 0},
            "G13_DIM_COMPLETENESS_AND_SYNC": {"status": "PASS", "unbound_dimension_count": 0, "missing_dxf_handle_count": 0, "sync_mismatches": [], "missing_zone_dims": {}, "dimension_count": 10, "min_total_dims": 10},
        },
    }
    extra_ok = {
        "G00A_INTAKE_AND_SOURCE_HASH": {"status": "PASS", "hashed_source_count": 1, "missing_files": [], "source_hashes": {"src.dxf": "s" * 64}},
        "G00B_DESIGN_INVENTORY_COVERAGE": {"status": "PASS", "station_count": 2, "PRESENT_IN_DESIGN_MISSING_FROM_SPEC": [], "PRESENT_IN_SPEC_NOT_FOUND_IN_DESIGN": [], "AMBIGUOUS_SOURCE": [], "VALUE_MISMATCHES": [], "MISSING_REQUIRED_STATIONS": []},
        "G14_CROSS_ZONE_3D_CONSISTENCY": {"status": "PASS", "mismatch_count": 0, "checks_performed": 12},
        "G15_ARTIFACT_SET_COHERENCE": {
            "status": "PASS",
            "coherence_verdict": "COHERENT",
            "stale_count": 0,
            "missing_required_artifacts": [],
            "checked_artifacts": list(REQUIRED_G15_CORE_ROSTER),
            "artifact_sha256_map": {k: "d" * 64 for k in REQUIRED_G15_CORE_ROSTER},
        },
    }
    return g01_09, g10_13, extra_ok


def test_merge_gate_reports_fails_closed_on_missing_or_skipped_or_unverified_source() -> None:
    all_pass_g01_09, all_pass_g10_13, extra_ok = _build_full_gate_evidence_fixture()

    # 0A) Forged bare {"status": "PASS"} stubs without underlying evidence -> MUST FAIL SEC-03!
    forged_g10_13 = {"overall_pass": True, "gates": {k: {"status": "PASS"} for k in all_pass_g10_13["gates"]}}
    m_forged = merge_gate_reports(all_pass_g01_09, forged_g10_13, extra_gates=extra_ok, run_id="R_FORGE")
    assert m_forged["overall_pass"] is False
    assert m_forged["offline_executed_pass"] is False
    assert m_forged["summary_verdict"] == "FAIL"
    assert len(m_forged["status_buckets"]["evidence_failures"]) >= 4

    # 0B) Forged governance admitting MARINE -> MUST FAIL SEC-02!
    m_gov = merge_gate_reports(
        all_pass_g01_09,
        all_pass_g10_13,
        extra_gates=extra_ok,
        run_id="R_GOV",
        governance={"MARINE": "ADMITTED", "CNC": "HOLD", "HOLDOUT": "SEALED", "OUTPUT": "REVIEW_ONLY"},
    )
    assert m_gov["overall_pass"] is False
    assert m_gov["offline_executed_pass"] is False
    assert m_gov["summary_verdict"] == "FAIL"
    assert m_gov["status_buckets"]["governance_violations"] == ["governance.MARINE!=NOT_ADMITTED"]

    # 1) Missing extra gates -> CANNOT be overall_pass or VERIFIED_COMPLETE
    m_missing = merge_gate_reports(all_pass_g01_09, all_pass_g10_13, extra_gates=None, run_id="R1")
    assert m_missing["overall_pass"] is False
    assert m_missing["summary_verdict"] != "VERIFIED_COMPLETE"
    assert len(m_missing["status_buckets"]["missing_required_gates"]) == 4

    # 2) source_immutability == NOT RUN -> overall_pass MUST be False (INT-02)
    no_src = json.loads(json.dumps(all_pass_g01_09))
    no_src["source_immutability"] = {"status": "NOT RUN", "files": []}
    m_nosrc = merge_gate_reports(no_src, all_pass_g10_13, extra_gates=extra_ok, run_id="R2")
    assert m_nosrc["overall_pass"] is False
    assert m_nosrc["offline_executed_pass"] is True
    assert m_nosrc["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"

    # 3) Skipped / NOT RUN G04 -> overall_pass MUST be False (INT-02)
    skip_g04 = json.loads(json.dumps(all_pass_g01_09))
    skip_g04["gates"]["G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE"] = {"status": "SKIP"}
    m_skip = merge_gate_reports(skip_g04, all_pass_g10_13, extra_gates=extra_ok, run_id="R3")
    assert m_skip["overall_pass"] is False
    assert m_skip["offline_executed_pass"] is True
    assert m_skip["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"

    # 4) Full clean 17/17 PASS with reconciled native evidence & enforced governance -> VERIFIED_COMPLETE
    m_full = merge_gate_reports(
        all_pass_g01_09,
        all_pass_g10_13,
        extra_gates=extra_ok,
        run_id="R4",
        governance={"MARINE": "NOT_ADMITTED", "CNC": "HOLD", "HOLDOUT": "SEALED", "OUTPUT": "REVIEW_ONLY"},
    )
    assert m_full["overall_pass"] is True
    assert m_full["offline_executed_pass"] is True
    assert m_full["summary_verdict"] == "VERIFIED_COMPLETE"


def test_g15_blocks_untrusted_paths_and_self_authenticated_hashes(tmp_path: Path) -> None:
    from dxf_builder_lib.marine.cad_production_gates import sha256_file

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.dxf"
    outside_secret.write_bytes(b"SECRET_OUTSIDE_ROOT")
    secret_sha = sha256_file(outside_secret)

    # 1) Untrusted outside path & UNC path in HANDOFF_SUMMARY -> rejected BEFORE reading outside file
    hs = out_dir / "HANDOFF_SUMMARY.json"
    hs.write_text(json.dumps({
        "run_id": "R1",
        "vessel_id": "V1",
        "candidate_dxf_sha256": "a" * 64,
        "source_dxf_sha256": secret_sha,
        "source_dxf_path": str(outside_secret),
        "dxf_path": r"\\attacker\share\evil.dxf",
    }), encoding="utf-8")
    rep_untrusted = run_artifact_coherence_gate(
        "R1",
        {"HANDOFF_SUMMARY": hs},
        {"candidate_dxf_sha256": "a" * 64, "source_dxf_sha256": secret_sha},
        allowed_roots=[out_dir],
    )
    assert rep_untrusted["status"] == "FAIL"
    reasons = {it["reason"] for it in rep_untrusted["stale_items"]}
    assert "UNTRUSTED_REFERENCED_PATH:source_dxf_path" in reasons
    assert "UNTRUSTED_REFERENCED_PATH:dxf_path" in reasons

    # 2) Self-authenticated oracle / ZOOM_MANIFEST / SOURCE_HASH_MANIFEST without caller pins -> rejected!
    zoom_png = out_dir / "view1.png"
    zoom_png.write_bytes(b"PNG")
    zoom_sha = sha256_file(zoom_png)
    cand_dxf = out_dir / "cand.dxf"
    cand_dxf.write_bytes(b"CAND")
    cand_sha = sha256_file(cand_dxf)
    zm = out_dir / "ZOOM_MANIFEST.json"
    zm.write_text(json.dumps({
        "run_id": "R1",
        "dxf_path": str(cand_dxf),
        "views": [{"name": "view1.png", "path": str(zoom_png), "sha256": zoom_sha}],
    }), encoding="utf-8")
    shm = out_dir / "SOURCE_HASH_MANIFEST.json"
    shm.write_text(json.dumps({
        "run_id": "R1",
        "vessel_id": "V1",
        "files": [{"name": "cand.dxf", "path": str(cand_dxf), "sha256": cand_sha, "protection_status": "BASELINE_HASH_CAPTURED_UNVERIFIED"}],
    }), encoding="utf-8")
    rep_self = run_artifact_coherence_gate(
        "R1",
        {"ZOOM_MANIFEST": zm, "SOURCE_HASH_MANIFEST": shm},
        {"candidate_dxf_sha256": cand_sha},
        expected_paths={"dxf_path": cand_dxf},
        allowed_roots=[out_dir],
    )
    assert rep_self["status"] == "FAIL"
    reasons_self = {it["reason"] for it in rep_self["stale_items"]}
    assert "UNPINNED_VIEW_HASH:view1.png" in reasons_self
    assert "UNPINNED_REFERENCED_SOURCE:files:cand.dxf" in reasons_self


def test_g15_enforces_default_core_roster_and_rejects_out_of_root_or_symlink_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dxf_builder_lib.marine.cad_production_gates import sha256_file

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    unreadable_outside = outside_dir / "bad_outside.json"
    unreadable_outside.write_text("{NOT VALID JSON — MUST NEVER BE READ!", encoding="utf-8")

    cand = out_dir / "cand.dxf"
    src = out_dir / "src.dxf"
    cand.write_bytes(b"CAND")
    src.write_bytes(b"SRC")
    bom_p = out_dir / "BOM.json"
    bom_p.write_text(json.dumps({"run_id": "R1"}), encoding="utf-8")
    hs_p = out_dir / "HANDOFF_SUMMARY.json"
    hs_p.write_text(json.dumps({"run_id": "R1", "artifact_sha256_map": {"BOM": sha256_file(bom_p)}}), encoding="utf-8")

    # SEC-P1-5: omitting required_artifacts uses REQUIRED_G15_CORE_ROSTER fail-closed
    rep_partial = run_artifact_coherence_gate(
        "R1",
        {"BOM": bom_p, "HANDOFF_SUMMARY": hs_p},
        {"candidate_dxf_sha256": sha256_file(cand), "source_dxf_sha256": sha256_file(src)},
        expected_artifact_hashes={"BOM": sha256_file(bom_p), "HANDOFF_SUMMARY": sha256_file(hs_p)},
        allowed_roots=[out_dir],
    )
    assert rep_partial["status"] == "FAIL"
    assert "INTAKE_MANIFEST" in rep_partial["missing_required_artifacts"]
    assert any(it["reason"] == "MISSING_REQUIRED_ARTIFACT" for it in rep_partial["stale_items"])

    # SEC-P1-5 in merge_gate_reports: incomplete G15 roster fails evidence validation
    g01_09, g10_13, extra_ok = _build_full_gate_evidence_fixture()
    extra_incomplete = json.loads(json.dumps(extra_ok))
    extra_incomplete["G15_ARTIFACT_SET_COHERENCE"]["checked_artifacts"] = ["BOM"]
    m_inc = merge_gate_reports(g01_09, g10_13, extra_gates=extra_incomplete, run_id="R_INC")
    assert m_inc["overall_pass"] is False
    assert "G15:coherence_evidence" in m_inc["status_buckets"]["evidence_failures"]

    # SEC-P1-6: out-of-root and UNC artifact_paths rejected BEFORE .read_text()/.exists()
    rep_untrusted = run_artifact_coherence_gate(
        "R1",
        {
            "BOM": bom_p,
            "OUTSIDE": unreadable_outside,
            "UNC_EVIL": Path(r"\\attacker\share\BOM.json"),
        },
        {"candidate_dxf_sha256": sha256_file(cand)},
        expected_artifact_hashes={"BOM": sha256_file(bom_p)},
        allowed_roots=[out_dir],
        required_artifacts=("BOM", "OUTSIDE", "UNC_EVIL"),
    )
    assert rep_untrusted["status"] == "FAIL"
    reasons = {it["reason"] for it in rep_untrusted["stale_items"]}
    assert "UNTRUSTED_ARTIFACT_PATH" in reasons
    assert not any("JSON" in r for r in reasons)

    # SEC-P1-6: caller pinning omits HANDOFF_SUMMARY hash -> UNPINNED_ARTIFACT_HASH
    rep_unpinned = run_artifact_coherence_gate(
        "R1",
        {"BOM": bom_p, "HANDOFF_SUMMARY": hs_p},
        {"candidate_dxf_sha256": sha256_file(cand)},
        expected_artifact_hashes={"BOM": sha256_file(bom_p)},
        allowed_roots=[out_dir],
        required_artifacts=("BOM", "HANDOFF_SUMMARY"),
    )
    assert rep_unpinned["status"] == "FAIL"
    assert any(it["reason"] == "UNPINNED_ARTIFACT_HASH" for it in rep_unpinned["stale_items"])

    # SEC-P1-6: symlink inside out_dir rejected cleanly
    real_sub = out_dir / "sub"
    real_sub.mkdir()
    real_sub.joinpath("nested.json").write_text('{"run_id": "R1"}', encoding="utf-8")
    link_path = out_dir / "link_nested.json"
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == real_sub else orig_is_symlink(self))
    rep_sym = run_artifact_coherence_gate(
        "R1",
        {"BOM": real_sub / "nested.json"},
        {"candidate_dxf_sha256": sha256_file(cand)},
        expected_artifact_hashes={"BOM": sha256_file(real_sub / "nested.json")},
        allowed_roots=[out_dir],
        required_artifacts=("BOM",),
    )
    assert rep_sym["status"] == "FAIL"
    assert any(it["reason"] == "UNTRUSTED_ARTIFACT_PATH" for it in rep_sym["stale_items"])
    assert not link_path.exists()


def test_g14_catches_sm_out_of_zone_run_count_length_width_and_profile_shape(tmp_path: Path) -> None:
    from dxf_builder_lib.marine import build_fullship_1to1
    from .test_fullship_builder import _make_v2_spec_and_loft

    spec, loft = _make_v2_spec_and_loft()
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_G14_SM")
    assert run_cross_zone_3d_consistency_gate(res["dxf_path"], res["source_map_path"], spec, loft)["status"] == "PASS"

    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    sm1_handle = next(r["handle"] for r in smap["suon_parts"] if r["part_code"] == "SM1")

    def _run_mut(mutator) -> set[str]:
        doc = ezdxf.readfile(res["dxf_path"])
        ent = doc.entitydb.get(sm1_handle)
        mutator(ent)
        out_p = tmp_path / "mut.dxf"
        doc.saveas(out_p)
        rep = run_cross_zone_3d_consistency_gate(out_p, res["source_map_path"], spec, loft)
        assert rep["status"] == "FAIL"
        return {m["check"] for m in rep["mismatches"]}

    # 1) Wrong overall longitudinal length
    def _shorten(ent):
        pts = list(ent.get_points("xyb"))
        mx = max(p[0] for p in pts)
        ent.set_points([(mx - 200.0 if abs(p[0] - mx) < 1e-6 else p[0], p[1], 0.0, 0.0, p[2]) for p in pts])
    assert "3B_SM_LENGTH_MATCH_3A" in _run_mut(_shorten)

    # 2) Wrong inner/web breadth (shift top/inner contour outward)
    def _shift_web(ent):
        pts = list(ent.get_points("xyb"))
        my = max(p[1] for p in pts)
        ent.set_points([(p[0], p[1] + 120.0 if abs(p[1] - my) < 1e-6 else p[1], 0.0, 0.0, p[2]) for p in pts])
    assert {"3B_SM_BREADTH_MATCH_3A", "3B_SM_PROFILE_SHAPE_MATCH_3A"} <= _run_mut(_shift_web)

    # 3) Mutated interior curved edge leaving overall length & bbox height intact -> profile shape mismatch
    def _skew_interior(ent):
        pts = list(ent.get_points("xyb"))
        pts[2] = (pts[2][0], pts[2][1] - 150.0, pts[2][2])
        ent.set_points([(p[0], p[1], 0.0, 0.0, p[2]) for p in pts])
    assert "3B_SM_PROFILE_SHAPE_MATCH_3A" in _run_mut(_skew_interior)

    # 4) Translated out of 3B_LONGITUDINAL zone
    def _move_out_of_zone(ent):
        pts = list(ent.get_points("xyb"))
        ent.set_points([(p[0], p[1] - 40000.0, 0.0, 0.0, p[2]) for p in pts])
    assert "3B_SM_OUT_OF_ZONE" in _run_mut(_move_out_of_zone)


def test_audit_cnc_labels_and_arrows_passes_clean_and_catches_faults(tmp_path: Path) -> None:
    from dxf_builder_lib.marine import build_fullship_1to1
    from dxf_builder_lib.marine.engineering_gates import audit_cnc_labels_and_arrows
    from .test_fullship_builder import _make_v2_spec_and_loft

    spec, loft = _make_v2_spec_and_loft()
    spec["plate_extraction"] = {"arrow_outside_contour": False}
    spec["fullship_config"]["part_labeling"] = {
        "enabled": True,
        "shared_dn_label": "DN",
        "dn_match_tol_mm": 0.5,
        "preferred_height_mm": 50.0,
        "min_height_mm": 18.0,
        "strip_label_mode": "OUTSIDE_WITH_LEADER",
        "station_separator": ".",
        "single_sn_index_one": True,
        "single_dn_index_one": True,
        "girder_label_prefix": "SD ",
        "orientation_arrow": {"enabled": True, "arm_len_mm": 50.0, "bulkhead_arm_len_mm": 80.0, "strip_arm_len_mm": 80.0, "min_arm_len_mm": 12.0, "gap_mm": 4.0, "color": 7},
    }
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_CNC_AUD")
    out_audit = tmp_path / "CNC_AUDIT.json"
    rep = audit_cnc_labels_and_arrows(res["dxf_path"], res["source_map_path"], spec, run_id="TEST_CNC_AUD", out_path=out_audit)
    assert rep["status"] == "PASS", rep
    assert rep["label_outside_leader_count"] >= 2
    assert rep["label_interior_count"] >= 50
    assert rep["arrow_verified_count"] == rep["fabrication_part_count"]
    assert rep["sm_duplicate_curve_count"] == 0
    assert len(rep["dn_unique_exceptions"]) == rep["dn_unique_count"]
    req_arrow_keys = {"arrow_host_part", "arrow_tip_inside_host", "arrow_direction", "marking_face", "material_face", "print_scale_visibility", "source_locator"}
    assert all(req_arrow_keys <= set(ar.keys()) for ar in rep["arrow_records"])
    assert out_audit.exists()

    # Spatial fallback still passes even if DXF handles were renumbered / cleared (e.g. post-AutoCAD DXFOUT)
    smap_no_handles = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    for r in smap_no_handles["suon_parts"]:
        r["label_handle"] = ""
        r["arrow_handle"] = ""
        r["leader_handle"] = ""
    smap_nh_p = tmp_path / "SMAP_NH.json"
    smap_nh_p.write_text(json.dumps(smap_no_handles), encoding="utf-8")
    rep_nh = audit_cnc_labels_and_arrows(res["dxf_path"], smap_nh_p, spec, run_id="TEST_NH")
    assert rep_nh["status"] == "PASS", rep_nh

    # Fault 1: Arrow moved outside contour -> FAIL
    doc1 = ezdxf.readfile(res["dxf_path"])
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    rec_a = next(r for r in smap["suon_parts"] if r.get("arrow_handle"))
    aent = doc1.entitydb.get(rec_a["arrow_handle"])
    aent.set_points([(p[0], p[1] + 5000.0, 0.0, 0.0, 0.0) for p in aent.get_points("xy")])
    f1_dxf = tmp_path / "f1_arrow.dxf"
    doc1.saveas(f1_dxf)
    assert audit_cnc_labels_and_arrows(f1_dxf, res["source_map_path"], spec)["arrow_failure_count"] >= 1

    # Fault 2: Shared DN renamed to unique station label while identical -> FAIL
    smap_f2 = json.loads(json.dumps(smap))
    shared_dn = next(r for r in smap_f2["suon_parts"] if r.get("drawing_label") == "DN")
    shared_dn["drawing_label"] = "99.DN1"
    shared_dn["shape_group_id"] = "UNIQUE"
    f2_smap = tmp_path / "f2_smap.json"
    f2_smap.write_text(json.dumps(smap_f2), encoding="utf-8")
    doc2 = ezdxf.readfile(res["dxf_path"])
    doc2.entitydb.get(shared_dn["label_handle"]).dxf.text = "99.DN1"
    f2_dxf = tmp_path / "f2_dn.dxf"
    doc2.saveas(f2_dxf)
    assert audit_cnc_labels_and_arrows(f2_dxf, f2_smap, spec)["dn_missed_identical_count"] >= 1

    # Fault 3: Vertical CHUAN datum line cutting across a label box -> FAIL
    doc3 = ezdxf.readfile(res["dxf_path"])
    rec_t = next(r for r in smap["suon_parts"] if r.get("label_handle"))
    tent = doc3.entitydb.get(rec_t["label_handle"])
    tx = float(tent.dxf.align_point.x)
    ty = float(tent.dxf.align_point.y)
    doc3.modelspace().add_line((tx, ty - 500.0), (tx, ty + 500.0), dxfattribs={"layer": "CHUAN"})
    f3_dxf = tmp_path / "f3_chuan.dxf"
    doc3.saveas(f3_dxf)
    assert audit_cnc_labels_and_arrows(f3_dxf, res["source_map_path"], spec)["label_chuan_hit_count"] >= 1

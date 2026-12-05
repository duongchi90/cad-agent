"""Unit and fault-injection tests for 3-tier dxf_builder_lib.cad_production_gates (G01-G09)."""
from __future__ import annotations

import json
import math
from pathlib import Path

import ezdxf

from dxf_builder_lib.marine.cad_production_gates import (
    DEFAULT_THK_COLORS,
    add_uniform_linear_dim,
    compute_geometry_fingerprint,
    create_clean_cad_doc,
    run_universal_cad_gates,
    sample_lwpolyline_bulge_safe,
    sha256_file,
    verify_concave_notches,
)


def _write_clean_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (1000.0, 0.0), dxfattribs={"layer": "CURVES", "color": 1})
    add_uniform_linear_dim(msp, (0.0, 0.0), (1000.0, 0.0), (500.0, 400.0), angle=0.0)
    poly = msp.add_lwpolyline(
        [(0.0, 0.0), (500.0, 0.0), (500.0, 300.0), (0.0, 300.0)],
        close=True,
        dxfattribs={"layer": "SUON", "color": DEFAULT_THK_COLORS["s8"]},
    )
    dxf_path = tmp_path / "clean.dxf"
    doc.saveas(dxf_path)

    src_map = tmp_path / "source_map.json"
    src_map.write_text(
        json.dumps({
            "suon_parts": [{
                "handle": poly.dxf.handle,
                "geometry_fingerprint": compute_geometry_fingerprint(poly),
                "panel": "Z1_S56",
                "part_code": "56DN-1",
                "layer": "SUON",
                "thickness_tag": "s8",
                "authority_status": "PASS_WITH_SCOPE",
            }]
        }),
        encoding="utf-8",
    )

    audit_clean = tmp_path / "audit_clean.json"
    audit_clean.write_text(
        json.dumps({"summary": {"unexplained_gaps": 0}, "status": "PASS"}),
        encoding="utf-8",
    )
    return dxf_path, src_map, audit_clean


def test_clean_fixture_passes_mhh_profile_partial_and_blocks_complete_without_g04(tmp_path: Path) -> None:
    dxf_path, src_map, audit_clean = _write_clean_fixture(tmp_path)

    # Without live AutoCAD G04, claiming COMPLETE must fail G09 honestly (native_verification_incomplete=True).
    rep_complete = run_universal_cad_gates(
        dxf_path=dxf_path,
        source_map_path=src_map,
        audit_json_paths=[audit_clean],
        profile="MHH26_189_ENGINEER_STYLE",
        claimed_status="COMPLETE",
    )
    assert rep_complete["overall_pass"] is False
    g09_c = rep_complete["gates"]["G09_CLAIM_LEVEL_MATRIX"]
    assert g09_c["status"] == "FAIL"
    assert g09_c["native_verification_incomplete"] is True
    assert g09_c["max_permitted_presentation_status"] == "PARTIAL"

    # Claiming PARTIAL when G04 is NOT RUN passes all executed gates truthfully.
    rep = run_universal_cad_gates(
        dxf_path=dxf_path,
        source_map_path=src_map,
        audit_json_paths=[audit_clean],
        profile="MHH26_189_ENGINEER_STYLE",
        claimed_status="PARTIAL",
    )
    assert rep["overall_pass"] is True
    assert rep["profile_id"] == "MHH26_189_ENGINEER_STYLE"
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
        assert rep["gates"][gid]["status"] == "PASS", f"{gid} failed: {rep['gates'][gid]}"
    assert rep["gates"]["G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE"]["status"] == "NOT RUN"
    assert "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE" in rep["status_buckets"]["not_run_gates"]


def test_fault_ezdxf_setup_true_fails_mhh_profile_g01_and_g02(tmp_path: Path) -> None:
    doc = ezdxf.new("AC1021", setup=True)
    dxf_path = tmp_path / "polluted_setup_true.dxf"
    doc.saveas(dxf_path)

    rep = run_universal_cad_gates(dxf_path=dxf_path, profile="MHH26_189_ENGINEER_STYLE")
    assert rep["overall_pass"] is False
    assert rep["gates"]["G01_CLEAN_STYLES_AND_COUNTS"]["status"] == "FAIL"
    assert len(rep["gates"]["G01_CLEAN_STYLES_AND_COUNTS"]["disallowed_dimstyles"]) > 0
    assert rep["gates"]["G02_HEADER_DIMSTYLE_SYNC"]["status"] == "FAIL"
    assert "$DIMLFAC" in rep["gates"]["G02_HEADER_DIMSTYLE_SYNC"]["dxf_header_mismatches"]


def test_fault_dim_dstyle_override_and_hardcoded_text_fail_mhh_g03(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    dim = msp.add_linear_dim(
        base=(500.0, 400.0), p1=(0.0, 0.0), p2=(1000.0, 0.0),
        dimstyle="1-50", text="999", override={"dimtxt": 1.3},
        dxfattribs={"layer": "Dim", "color": 256},
    )
    dim.render()
    dxf_path = tmp_path / "dim_override.dxf"
    doc.saveas(dxf_path)

    rep = run_universal_cad_gates(dxf_path=dxf_path, profile="MHH26_189_ENGINEER_STYLE")
    g03 = rep["gates"]["G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES"]
    assert g03["status"] == "FAIL"
    assert g03["dxf_dim_audit"]["unjustified_text_overrides"] == 1
    assert g03["dxf_dim_audit"]["override_hiding_mismatch"] == 1
    assert g03["dxf_dim_audit"]["unjustified_dstyle_dims"] == 1


def test_bulge_safe_sampler_tiny_cw_sweep_and_concave_notch_direction(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()

    tiny_cw = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, -0.05), (200.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb", close=False)
    pts, _ = sample_lwpolyline_bulge_safe(tiny_cw)
    assert max(abs(y) for _, y in pts) < 10.0

    b90 = math.tan(math.pi / 8.0)
    concave_plate = msp.add_lwpolyline(
        [(50.0, 0.0, 0.0, 0.0, b90), (0.0, 50.0, 0.0, 0.0, 0.0), (0.0, 200.0, 0.0, 0.0, 0.0),
         (200.0, 200.0, 0.0, 0.0, 0.0), (200.0, 0.0, 0.0, 0.0, 0.0)],
        format="xyseb", close=True,
    )
    res_concave = verify_concave_notches(concave_plate, target_radii=(50.0,))
    assert res_concave["all_concave"] is True
    assert res_concave["concave_count"] == 1

    convex_plate = msp.add_lwpolyline(
        [(50.0, 0.0, 0.0, 0.0, -b90), (0.0, 50.0, 0.0, 0.0, 0.0), (0.0, 200.0, 0.0, 0.0, 0.0),
         (200.0, 200.0, 0.0, 0.0, 0.0), (200.0, 0.0, 0.0, 0.0, 0.0)],
        format="xyseb", close=True,
    )
    res_convex = verify_concave_notches(convex_plate, target_radii=(50.0,))
    assert res_convex["all_concave"] is False
    assert res_convex["convex_count"] == 1


def test_fault_open_fabrication_contour_fails_g06(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 100.0)], close=False, dxfattribs={"layer": "SUON", "color": 4})
    dxf_path = tmp_path / "open_suon.dxf"
    doc.saveas(dxf_path)

    rep = run_universal_cad_gates(dxf_path=dxf_path, profile="GENERIC_MARINE_2D")
    g06 = rep["gates"]["G06_STRUCTURAL_CONTOUR_INTEGRITY"]
    assert g06["status"] == "FAIL"
    assert g06["open_fabrication_contour_count"] == 1


def test_fault_duplicate_part_code_and_color_mismatch_fail_mhh_g07(tmp_path: Path) -> None:
    dxf_path, src_map_path, _ = _write_clean_fixture(tmp_path)
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    p2 = msp.add_lwpolyline(
        [(600.0, 0.0), (900.0, 0.0), (900.0, 300.0), (600.0, 300.0)],
        close=True, dxfattribs={"layer": "SUON", "color": 2},
    )
    doc.saveas(dxf_path)

    data = json.loads(src_map_path.read_text(encoding="utf-8"))
    data["suon_parts"].append({
        "handle": p2.dxf.handle,
        "panel": "Z1_S56",
        "part_code": "56DN-1",
        "layer": "SUON",
        "thickness_tag": "s8",
        "authority_status": "PASS_WITH_SCOPE",
    })
    src_map_path.write_text(json.dumps(data), encoding="utf-8")

    rep = run_universal_cad_gates(dxf_path=dxf_path, source_map_path=src_map_path, profile="MHH26_189_ENGINEER_STYLE")
    g07 = rep["gates"]["G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC"]
    assert g07["status"] == "FAIL"
    assert "56DN-1" in g07["zone1_duplicate_part_codes"]
    assert g07["fabrication_color_thickness_mismatches"] == 1


def test_fault_provisional_on_suon_and_dishonest_complete_claim_fail_g08_g09(tmp_path: Path) -> None:
    dxf_path, src_map_path, _ = _write_clean_fixture(tmp_path)
    data = json.loads(src_map_path.read_text(encoding="utf-8"))
    data["suon_parts"][0]["authority_status"] = "REVIEW_ONLY_TEMP_DEC05"
    src_map_path.write_text(json.dumps(data), encoding="utf-8")

    audit_bad = tmp_path / "audit_gap.json"
    audit_bad.write_text(
        json.dumps({
            "source_status": "MISSING_IN_SOURCE",
            "status": "PASS",
            "missing_inputs": ["engine-bed web height h"],
            "nesting_and_cnc_release": "BLOCKED_NOT_ADMITTED",
        }),
        encoding="utf-8",
    )

    rep_complete = run_universal_cad_gates(
        dxf_path=dxf_path,
        source_map_path=src_map_path,
        audit_json_paths=[audit_bad],
        profile="MHH26_189_ENGINEER_STYLE",
        claimed_status="COMPLETE",
    )
    assert rep_complete["gates"]["G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY"]["status"] == "FAIL"
    assert len(rep_complete["gates"]["G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY"]["provisional_items_on_fabrication_layers"]) == 1
    assert len(rep_complete["gates"]["G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY"]["dishonest_audit_claims"]) == 1
    assert rep_complete["gates"]["G09_CLAIM_LEVEL_MATRIX"]["status"] == "FAIL"
    assert rep_complete["gates"]["G09_CLAIM_LEVEL_MATRIX"]["max_permitted_presentation_status"] == "PARTIAL"


def test_report_embeds_sha256_and_detects_stale_primary_dwg_split_brain(tmp_path: Path) -> None:
    dxf_path, src_map, audit_clean = _write_clean_fixture(tmp_path)
    primary_dwg = tmp_path / "ship_review.dwg"
    active_dwg = tmp_path / "ship_review_R2.dwg"
    primary_dwg.write_bytes(b"STALE_OLDER_BUILD")
    active_dwg.write_bytes(b"LATEST_R2_BUILD")

    rep = run_universal_cad_gates(
        dxf_path=dxf_path,
        dwg_path=active_dwg,
        source_map_path=src_map,
        audit_json_paths=[audit_clean],
        profile="MHH26_189_ENGINEER_STYLE",
        claimed_status="PARTIAL",
        skip_autocad=True,
    )
    assert rep["dxf_sha256"] and len(rep["dxf_sha256"]) == 64
    assert rep["dwg_sha256"] and len(rep["dwg_sha256"]) == 64
    warn = rep["gates"]["G09_CLAIM_LEVEL_MATRIX"]["stale_primary_dwg_warning"]
    assert warn is not None
    assert warn["primary_dwg"].endswith("ship_review.dwg")
    assert warn["primary_sha256"] != warn["active_sha256"]


def test_generic_profile_allows_open_structural_and_reference_but_fails_open_fabrication(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    doc.layers.add("01_HULL_MOULDED_LINES", color=1)
    doc.layers.add("REF_ENG_GEOM", color=8)
    doc.layers.add("06_ACTUAL_MATERIAL_EDGE", color=4)
    msp.add_lwpolyline([(0.0, 0.0), (200.0, 50.0), (400.0, 120.0)], close=False, dxfattribs={"layer": "01_HULL_MOULDED_LINES"})
    msp.add_lwpolyline([(0.0, 0.0), (0.0, 500.0)], close=False, dxfattribs={"layer": "REF_ENG_GEOM"})
    msp.add_lwpolyline([(10.0, 10.0), (90.0, 10.0), (90.0, 90.0), (10.0, 90.0)], close=True, dxfattribs={"layer": "06_ACTUAL_MATERIAL_EDGE"})
    dxf_ok = tmp_path / "generic_open_structural.dxf"
    doc.saveas(dxf_ok)

    rep_ok = run_universal_cad_gates(dxf_path=dxf_ok, profile="GENERIC_MARINE_2D", claimed_status="COMPLETE")
    g06 = rep_ok["gates"]["G06_STRUCTURAL_CONTOUR_INTEGRITY"]
    assert g06["status"] == "PASS"
    assert g06["lwpolyline_role_counts"]["OPEN_STRUCTURAL_PROFILE"] == 1
    assert g06["lwpolyline_role_counts"]["REFERENCE_GRAPHIC"] == 1
    assert g06["lwpolyline_role_counts"]["CLOSED_FABRICATION_CONTOUR"] == 1

    msp.add_lwpolyline([(0.0, 0.0), (50.0, 0.0), (50.0, 50.0)], close=False, dxfattribs={"layer": "06_ACTUAL_MATERIAL_EDGE"})
    dxf_bad = tmp_path / "generic_open_fab.dxf"
    doc.saveas(dxf_bad)
    rep_bad = run_universal_cad_gates(dxf_path=dxf_bad, profile="GENERIC_MARINE_2D")
    assert rep_bad["gates"]["G06_STRUCTURAL_CONTOUR_INTEGRITY"]["status"] == "FAIL"
    assert rep_bad["gates"]["G06_STRUCTURAL_CONTOUR_INTEGRITY"]["open_fabrication_contour_count"] == 1


def test_g03_allows_documented_profile_overrides_but_blocks_unjustified_and_hidden_mismatch(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    d_doc = msp.add_linear_dim(
        base=(500.0, 400.0), p1=(0.0, 0.0), p2=(500.0, 0.0),
        dimstyle="1-50", text="%%c<>", override={"dimtxt": 2.0, "dimclrd": 3},
        dxfattribs={"layer": "Dim", "color": 256},
    )
    d_doc.render()
    dxf_ok = tmp_path / "doc_override.dxf"
    doc.saveas(dxf_ok)

    rep_ok = run_universal_cad_gates(dxf_path=dxf_ok, profile="GENERIC_MARINE_2D")
    g03_ok = rep_ok["gates"]["G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES"]
    assert g03_ok["status"] == "PASS"
    assert g03_ok["dxf_dim_audit"]["documented_text_overrides"] == 1
    assert g03_ok["dxf_dim_audit"]["documented_dstyle_dims"] == 1

    # Inject forbidden dimlfac=100 DSTYLE (144) and mismatched literal "999" text
    d_bad = msp.add_linear_dim(
        base=(500.0, 700.0), p1=(0.0, 0.0), p2=(500.0, 0.0),
        dimstyle="1-50", text="999", override={"dimlfac": 100.0},
        dxfattribs={"layer": "Dim", "color": 256},
    )
    d_bad.render()
    dxf_bad = tmp_path / "bad_override.dxf"
    doc.saveas(dxf_bad)

    rep_bad = run_universal_cad_gates(dxf_path=dxf_bad, profile="GENERIC_MARINE_2D")
    g03_bad = rep_bad["gates"]["G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES"]
    assert g03_bad["status"] == "FAIL"
    assert g03_bad["dxf_dim_audit"]["override_hiding_mismatch"] == 1
    assert g03_bad["dxf_dim_audit"]["unjustified_dstyle_dims"] == 1


def test_g07_fingerprint_first_identity_passes_without_dwg_handle(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    doc.layers.add("06_ACTUAL_MATERIAL_EDGE", color=4)
    p = msp.add_lwpolyline([(0.0, 0.0), (400.0, 0.0), (400.0, 200.0), (0.0, 200.0)], close=True, dxfattribs={"layer": "06_ACTUAL_MATERIAL_EDGE"})
    dxf_path = tmp_path / "fp_test.dxf"
    doc.saveas(dxf_path)

    src_map = tmp_path / "fp_map.json"
    src_map.write_text(json.dumps({
        "suon_parts": [{
            "handle": p.dxf.handle,
            "geometry_fingerprint": compute_geometry_fingerprint(p),
            "part_code": "P-200",
            "layer": "06_ACTUAL_MATERIAL_EDGE",
        }]
    }), encoding="utf-8")

    rep = run_universal_cad_gates(dxf_path=dxf_path, source_map_path=src_map, profile="GENERIC_MARINE_2D")
    g07 = rep["gates"]["G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC"]
    assert g07["status"] == "PASS"
    assert g07["identity_mode"] == "FINGERPRINT_FIRST"
    assert g07["fingerprint_verified_count"] == 1
    assert g07["fingerprint_mismatch_count"] == 0


def test_source_immutability_checks_unchanged_and_tampered_manifest(tmp_path: Path) -> None:
    dxf_path, _, _ = _write_clean_fixture(tmp_path)
    src_file = tmp_path / "immutable_src.dxf"
    src_file.write_text("0\nSECTION\n2\nEOF\n", encoding="utf-8")
    real_sha = sha256_file(src_file)

    rep_ok = run_universal_cad_gates(
        dxf_path=dxf_path,
        profile="GENERIC_MARINE_2D",
        source_files=[src_file],
        source_manifest={str(src_file): real_sha},
    )
    assert rep_ok["source_immutability"]["status"] == "PASS"
    assert rep_ok["source_immutability"]["files"][0]["unchanged"] is True
    assert rep_ok["source_immutability"]["files"][0]["manifest_match"] is True

    rep_bad = run_universal_cad_gates(
        dxf_path=dxf_path,
        profile="GENERIC_MARINE_2D",
        source_files=[src_file],
        source_manifest={str(src_file): "0" * 64},
    )
    assert rep_bad["source_immutability"]["status"] == "FAIL"
    assert rep_bad["overall_pass"] is False


def test_not_run_state_never_counted_as_pass_and_g08_allows_quarantined_witness(tmp_path: Path) -> None:
    dxf_path, _, _ = _write_clean_fixture(tmp_path)
    src_map = tmp_path / "witness_map.json"
    src_map.write_text(json.dumps({
        "suon_parts": [{
            "handle": json.loads((tmp_path / "source_map.json").read_text(encoding="utf-8"))["suon_parts"][0]["handle"],
            "part_code": "M03-WITNESS",
            "layer": "REVIEW_WITNESS",
            "source_status": "SOURCE_GAP",
            "confidence": "UNVERIFIED",
        }]
    }), encoding="utf-8")

    rep = run_universal_cad_gates(
        dxf_path=dxf_path,
        source_map_path=src_map,
        profile="GENERIC_MARINE_2D",
        skip_autocad=True,
        claimed_status="PARTIAL",
    )
    assert rep["overall_pass"] is True
    assert rep["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"
    assert "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE" in rep["status_buckets"]["not_run_gates"]
    assert "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE" not in rep["status_buckets"]["verified_pass_gates"]
    assert rep["gates"]["G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY"]["status"] == "PASS"
    assert len(rep["gates"]["G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY"]["quarantined_witness_items"]) == 1
    assert rep["status_buckets"]["quarantined_open_gap_count"] >= 1


def test_fault_detached_unrendered_dim_fails_g03(tmp_path: Path) -> None:
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    # Add linear dimension without .render() so geometry block stays missing/detached
    msp.add_linear_dim(
        base=(500.0, 400.0),
        p1=(0.0, 0.0),
        p2=(1000.0, 0.0),
        angle=0.0,
        dimstyle="1-50",
        text="<>",
        dxfattribs={"layer": "Dim", "color": 256},
    )
    dxf_path = tmp_path / "detached_dim.dxf"
    doc.saveas(dxf_path)

    rep = run_universal_cad_gates(dxf_path=dxf_path, profile="MHH26_189_ENGINEER_STYLE")
    assert rep["overall_pass"] is False
    g03 = rep["gates"]["G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES"]
    assert g03["status"] == "FAIL"
    assert g03["dxf_dim_audit"]["missing_block"] == 1

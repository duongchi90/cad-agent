"""Unit & negative oracle tests for Gate 0A (intake) & Gate 0B (design inventory coverage)."""
from __future__ import annotations

import json
from pathlib import Path

from dxf_builder_lib.marine.cad_production_gates import create_clean_cad_doc
from dxf_builder_lib.marine.design_inventory import (
    check_design_inventory_coverage,
    run_intake_manifest,
    scan_design_inventory,
)


def _write_synthetic_design_dxf(path: Path) -> None:
    doc = create_clean_cad_doc(layers=[("FR_0", 1, "CONTINUOUS"), ("FR_1", 1, "CONTINUOUS"), ("DOTHI", 8, "CONTINUOUS")])
    msp = doc.modelspace()
    for st in (0, 1):
        pts = [(100.0 * i, 100.0 * i if i >= 5 else 0.0) for i in range(9)]
        msp.add_lwpolyline(pts, close=False, dxfattribs={"layer": f"FR_{st}"})
    for txt in (
        "cd0 offset 0",
        "cd1 offset 775",
        "cd5.5 offset 4050",
        "sm0.5-825",
        "sm1-1250",
        "sm4.5-4500",
    ):
        msp.add_text(txt, dxfattribs={"layer": "DOTHI", "height": 50.0, "insert": (0.0, 0.0)})
    doc.saveas(path)


def test_intake_manifest_captures_hashes_and_flags_missing(tmp_path: Path) -> None:
    src = tmp_path / "design.dxf"
    _write_synthetic_design_dxf(src)

    g00a_ok = run_intake_manifest("TEST_VESSEL", [src], tmp_path / "out_ok", run_id="RUN_01")
    assert g00a_ok["status"] == "PASS"
    assert (tmp_path / "out_ok" / "INTAKE_MANIFEST.json").exists()
    assert (tmp_path / "out_ok" / "SOURCE_HASH_MANIFEST.json").exists()
    assert (tmp_path / "out_ok" / "INTAKE_REPORT.md").exists()
    shm = json.loads((tmp_path / "out_ok" / "SOURCE_HASH_MANIFEST.json").read_text(encoding="utf-8"))
    assert shm["files"][0]["protection_status"] == "BASELINE_HASH_CAPTURED_UNVERIFIED"
    assert shm["files"][0]["immutability_verified"] is False

    g00a_bad = run_intake_manifest("TEST_VESSEL", [tmp_path / "missing.dxf"], tmp_path / "out_bad", run_id="RUN_02")
    assert g00a_bad["status"] == "FAIL"
    assert len(g00a_bad["missing_files"]) == 1


def test_design_inventory_blocks_omitted_sm05_and_sm45_then_passes_when_mapped(tmp_path: Path) -> None:
    src = tmp_path / "design_sm.dxf"
    _write_synthetic_design_dxf(src)

    inv = scan_design_inventory(
        source_dxf_path=src,
        fr_layer_prefix="FR_",
        text_scan_layers=("DOTHI",),
        y_bounds=(-600.0, 6500.0),
        min_fr_pts=8,
        out_path=tmp_path / "DESIGN_INVENTORY.json",
        run_id="RUN_03",
    )
    assert inv["stations"] == [0, 1]
    assert {g["code"] for g in inv["longitudinal_girders"]} == {"CD0", "CD1", "CD5.5"}
    assert {s["code"] for s in inv["side_stringers"]} == {"SM0.5", "SM1", "SM4.5"}

    # Negative oracle: spec omits SM0.5, SM4.5, and datum CD5.5 -> MUST FAIL G00B!
    incomplete_spec = {
        "fullship_config": {
            "longitudinal_girders": [{"code": "CD0"}, {"code": "CD1"}],
            "side_stringers": [{"code": "SM1"}],
        }
    }
    cov_bad = check_design_inventory_coverage(inv, incomplete_spec, out_path=tmp_path / "COV_BAD.json", run_id="RUN_03")
    assert cov_bad["status"] == "FAIL"
    missing_codes = {m["code"] for m in cov_bad["PRESENT_IN_DESIGN_MISSING_FROM_SPEC"]}
    assert missing_codes == {"CD5.5", "SM0.5", "SM4.5"}

    # Complete spec maps all girders, datum members, and stringers with exact numeric values -> PASS!
    complete_spec = {
        "fullship_config": {
            "longitudinal_girders": [{"code": "CD0", "x_mm": 0.0}, {"code": "CD1", "x_mm": 775.0}],
            "datum_longitudinal_members": [{"code": "CD5.5", "x_mm": 4050.0}],
            "side_stringers": [
                {"code": "SM0.5", "z_mm": 825.0},
                {"code": "SM1", "z_mm": 1250.0},
                {"code": "SM4.5", "z_mm": 4500.0},
            ],
        }
    }
    cov_ok = check_design_inventory_coverage(inv, complete_spec, out_path=tmp_path / "COV_OK.json", run_id="RUN_03")
    assert cov_ok["status"] == "PASS"
    assert cov_ok["PRESENT_IN_DESIGN_MISSING_FROM_SPEC"] == []
    assert cov_ok["VALUE_MISMATCHES"] == []
    assert json.loads((tmp_path / "COV_OK.json").read_text(encoding="utf-8"))["run_id"] == "RUN_03"


def test_g00b_rejects_value_mismatch_phantom_member_phantom_witness_and_missing_bulkhead(tmp_path: Path) -> None:
    doc = create_clean_cad_doc(layers=[("FR_0", 1, "CONTINUOUS"), ("FR_1", 1, "CONTINUOUS"), ("DOTHI", 8, "CONTINUOUS"), ("PDF_WIT", 30, "CONTINUOUS")])
    msp = doc.modelspace()
    for st in (0, 1):
        pts = [(100.0 * i, 100.0 * i if i >= 5 else 0.0) for i in range(9)]
        msp.add_lwpolyline(pts, close=False, dxfattribs={"layer": f"FR_{st}"})
    for txt in ("cd0 offset 0", "cd1 offset 775", "sm1-1250", "vach suon 1"):
        msp.add_text(txt, dxfattribs={"layer": "DOTHI", "height": 50.0, "insert": (0.0, 0.0)})
    msp.add_lwpolyline([(0.0, 0.0), (100.0, 0.0)], close=False, dxfattribs={"layer": "PDF_WIT"})
    src = tmp_path / "inv_bh.dxf"
    doc.saveas(src)

    inv = scan_design_inventory(
        source_dxf_path=src,
        fr_layer_prefix="FR_",
        text_scan_layers=("DOTHI",),
        witness_layer_names=("PDF_WIT",),
        y_bounds=(-600.0, 6500.0),
        min_fr_pts=8,
        run_id="RUN_NEG",
    )
    assert [b["station"] for b in inv["bulkheads"]] == [1]

    # Case 1: CD1=800 in spec vs CD1=775 in source -> VALUE_MISMATCHES FAIL!
    bad_val_spec = {
        "fullship_config": {
            "longitudinal_girders": [{"code": "CD0", "x_mm": 0.0}, {"code": "CD1", "x_mm": 800.0}],
            "side_stringers": [{"code": "SM1", "z_mm": 1250.0}],
            "bulkheads": [{"code": "BH_FR001", "station_index": 1}],
            "source_witness_layers": ["PDF_WIT"],
        }
    }
    r1 = check_design_inventory_coverage(inv, bad_val_spec, run_id="RUN_NEG")
    assert r1["status"] == "FAIL"
    assert r1["VALUE_MISMATCHES"][0]["code"] == "CD1"

    # Case 2: Phantom CD2 & phantom witness layer & unmapped bulkhead -> TWO-WAY FAIL!
    phantom_spec = {
        "fullship_config": {
            "longitudinal_girders": [
                {"code": "CD0", "x_mm": 0.0},
                {"code": "CD1", "x_mm": 775.0},
                {"code": "CD2", "x_mm": 1550.0},
            ],
            "side_stringers": [{"code": "SM1", "z_mm": 1250.0}],
            "bulkheads": [{"code": "BH_FR000", "station_index": 0}],
            "required_bulkhead_stations": [1, 99],
            "source_witness_layers": ["PDF_WIT", "PHANTOM_WITNESS_LAYER"],
        }
    }
    r2 = check_design_inventory_coverage(inv, phantom_spec, run_id="RUN_NEG")
    assert r2["status"] == "FAIL"
    assert "CD2" in r2["PRESENT_IN_SPEC_NOT_FOUND_IN_DESIGN"]
    assert "WITNESS_LAYER:PHANTOM_WITNESS_LAYER" in r2["PRESENT_IN_SPEC_NOT_FOUND_IN_DESIGN"]
    assert any(m["station"] == 99 for m in r2["MISSING_REQUIRED_STATIONS"])

    # Clean match passes
    clean_spec = {
        "fullship_config": {
            "longitudinal_girders": [{"code": "CD0", "x_mm": 0.0}, {"code": "CD1", "x_mm": 775.0}],
            "side_stringers": [{"code": "SM1", "z_mm": 1250.0}],
            "bulkheads": [{"code": "BH_FR001", "station_index": 1}],
            "required_bulkhead_stations": [1],
            "source_witness_layers": ["PDF_WIT"],
        }
    }
    r3 = check_design_inventory_coverage(inv, clean_spec, run_id="RUN_NEG")
    assert r3["status"] == "PASS"


def test_sec_p1_2_and_sec_p1_3_intake_alias_duplicates_and_forbidden_layers(tmp_path: Path) -> None:
    import ezdxf
    import pytest
    from dxf_builder_lib.marine.design_inventory import run_intake_manifest, scan_design_inventory

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    aliased_src = out_dir / "source_inside_out.dxf"
    aliased_src.write_bytes(b"SRC")
    with pytest.raises(ValueError, match="SOURCE_PATH_ALIAS_FORBIDDEN"):
        run_intake_manifest("V1", [aliased_src], out_dir=out_dir, run_id="R1")

    sub1 = tmp_path / "s1"
    sub2 = tmp_path / "s2"
    sub1.mkdir()
    sub2.mkdir()
    f1 = sub1 / "dup.dxf"
    f2 = sub2 / "dup.dxf"
    f1.write_bytes(b"ONE")
    f2.write_bytes(b"TWO")
    intake = run_intake_manifest("V1", [f1, f2], out_dir=tmp_path / "out2", run_id="R2")
    assert intake["status"] == "FAIL"
    assert "dup.dxf" in intake["duplicate_source_names"]
    assert str(f1.resolve()) in intake["source_hashes_by_path"]
    assert str(f2.resolve()) in intake["source_hashes_by_path"]

    doc = ezdxf.new("AC1021")
    with pytest.raises(ValueError, match="BLIND_ANSWER_LAYER_POLICY_VIOLATION"):
        scan_design_inventory(doc=doc, text_scan_layers=("0",), forbidden_layers=("0", "ANH TRUNG"))
    with pytest.raises(ValueError, match="BLIND_ANSWER_LAYER_POLICY_VIOLATION"):
        scan_design_inventory(doc=doc, text_scan_layers=("DOTHI",), witness_layer_names=("ANH TRUNG",), forbidden_layers=("0", "ANH TRUNG"))

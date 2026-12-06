"""End-to-end tests for S0-S6 run_vessel_pipeline CLI & G00A-G15 closed loop."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import ezdxf
import pytest

from dxf_builder_lib.marine import run_vessel_pipeline as rvp
from dxf_builder_lib.marine.cad_production_gates import sha256_file
from dxf_builder_lib.marine.run_vessel_pipeline import _dxfout_immutable_checked, main as runner_main, render_fullship_zoom_pngs
from dxf_builder_lib.marine.vessel_spec import load_and_validate_vessel_spec
from .test_fullship_builder import _make_v2_spec_and_loft


def test_run_vessel_pipeline_cli_e2e_passes_g00a_to_g15_and_blocks_omitted_member(tmp_path: Path) -> None:
    spec, loft = _make_v2_spec_and_loft()
    src_doc = ezdxf.new("AC1021")
    msp = src_doc.modelspace()
    src_doc.layers.add("DOTHI", color=8)
    cl_x = 150000.0
    spec["fullship_config"]["cl_x"] = cl_x
    spec["fullship_config"]["x_window"] = [142000.0, 158000.0]
    spec["fullship_config"]["pilot_stations"] = [0, 4, 7, 11]
    spec["fullship_config"]["pilot_stations"] = [0, 4, 7, 11]
    spec["fullship_config"]["zoom_views"] = [
        {"name": "3A_STERN_FR0_14.png", "title": "3A STERN", "stations": [0, 1, 2]},
        {"name": "3A_ENGINE_FR15_27.png", "title": "3A ER", "stations": [3, 4, 5]},
        {"name": "3A_CARGO_FR80.png", "title": "3A CARGO", "stations": [6, 7, 8]},
        {"name": "3A_BOW_FR145_157.png", "title": "3A BOW", "stations": [9, 10, 11]},
    ]
    spec["fullship_config"]["gate_thresholds"] = {
        "min_closed_contours": 30,
        "min_group_counts": {"3A_FRAMES": 20, "3B_LONGITUDINAL": 5, "3C_BULKHEADS": 2},
        "min_total_dims": 12,
        "min_dims_per_zone": {"3A_FRAMES": 4, "3B_LONGITUDINAL": 4, "3C_BULKHEADS": 2},
    }
    for st_idx, sec in loft.sections.items():
        pts = [(cl_x + x, y) for x, y in sec.pts]
        msp.add_lwpolyline(pts, close=False, dxfattribs={"layer": f"FR_{st_idx}"})
    for txt in ("cd0 offset 0", "cd1 offset 775", "cd2 offset 1550", "sm1-1250", "sm2-2100"):
        msp.add_text(txt, dxfattribs={"layer": "DOTHI", "height": 50.0, "insert": (cl_x, 0.0)})

    src_dxf = tmp_path / "synthetic_source.dxf"
    src_doc.saveas(src_dxf)
    sha_before = sha256_file(src_dxf)

    spec_path = tmp_path / "SPEC_V2.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    out_dir = tmp_path / "pipeline_out"

    rc = runner_main([
        "--spec", str(spec_path),
        "--source-dxf", str(src_dxf),
        "--out-dir", str(out_dir),
        "--run-id", "TEST_RUN_E2E",
        "--skip-autocad",
        "--run-post-lock-reveal",
        "--negative-oracle-dxf", str(src_dxf),
    ])
    assert rc == 0
    assert sha256_file(src_dxf) == sha_before

    unified = json.loads((out_dir / "G01_G15_UNIFIED_GATES_REPORT.json").read_text(encoding="utf-8"))
    assert unified["overall_pass"] is False
    assert unified["offline_executed_pass"] is True
    assert unified["run_id"] == "TEST_RUN_E2E"
    assert unified["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"
    assert "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE" in unified["status_buckets"]["not_run_gates"]
    assert len(unified["gates"]) == 17
    g15_rep = unified["gates"]["G15_ARTIFACT_SET_COHERENCE"]
    assert g15_rep["coherence_verdict"] == "COHERENT"
    assert "FULLSHIP_VS_ENGINEER_DELTA" in g15_rep["checked_artifacts"]
    assert "NEGATIVE_ORACLE_CHECK" in g15_rep["checked_artifacts"]
    assert g15_rep["checked_nested_files_count"] >= 10
    assert (out_dir / "pilot_stage" / "PILOT_STAGE_REPORT.json").exists()
    assert (out_dir / "DESIGN_INVENTORY.json").exists()
    assert (out_dir / "SPEC_COVERAGE_REPORT.json").exists()
    assert (out_dir / "FULLSHIP_BLIND_HASH_LOCK.json").exists()
    assert (out_dir / "FULLSHIP_VS_ENGINEER_DELTA.md").exists()
    pngs = list((out_dir / "zoom_pngs").glob("*.png"))
    assert len(pngs) == 8
    for p in pngs:
        assert p.stat().st_size > 4_000

    # Inject an extra SM4.5 datum into source DXF not declared in spec -> G00B must halt immediately!
    msp.add_text("sm4.5-4500", dxfattribs={"layer": "DOTHI", "height": 50.0, "insert": (cl_x, 0.0)})
    src_omitted = tmp_path / "src_with_omitted_sm45.dxf"
    src_doc.saveas(src_omitted)
    with pytest.raises(RuntimeError, match="G00B DESIGN_INVENTORY_COVERAGE failed"):
        runner_main([
            "--spec", str(spec_path),
            "--source-dxf", str(src_omitted),
            "--out-dir", str(tmp_path / "fail_out"),
            "--skip-autocad",
        ])

    # Path aliasing guard: out_dir containing immutable source_dxf MUST fail before any write!
    with pytest.raises(ValueError, match="SOURCE_PATH_ALIAS_FORBIDDEN"):
        runner_main([
            "--spec", str(spec_path),
            "--source-dxf", str(src_dxf),
            "--out-dir", str(src_dxf.parent),
            "--skip-autocad",
        ])

    # SEC-07: lockfile cleaned after normal run and blocks concurrent/overlapping run on same out_dir
    assert not (out_dir / ".pipeline_run.lock").exists()
    (out_dir / ".pipeline_run.lock").write_text('{"run_id": "OTHER"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="PIPELINE_OUTPUT_DIR_LOCKED"):
        runner_main([
            "--spec", str(spec_path),
            "--source-dxf", str(src_dxf),
            "--out-dir", str(out_dir),
            "--skip-autocad",
        ])


def test_sec01_sec02_sec05_int04_spec_and_zoom_confinement(tmp_path: Path) -> None:
    spec, _ = _make_v2_spec_and_loft()
    assert load_and_validate_vessel_spec(spec)["vessel_id"] == spec["vessel_id"]

    # SEC-01: Zoom path traversal rejected in both spec validator and PNG renderer
    bad_zoom = json.loads(json.dumps(spec))
    bad_zoom["fullship_config"]["zoom_views"] = [{"name": "../escape.png", "title": "BAD", "stations": [0]}]
    with pytest.raises(ValueError, match="UNSAFE_ZOOM_VIEW_NAME"):
        load_and_validate_vessel_spec(bad_zoom)

    dummy_dxf = tmp_path / "dummy.dxf"
    ezdxf.new("AC1021").saveas(dummy_dxf)
    with pytest.raises(ValueError, match="UNSAFE_ZOOM_VIEW_NAME"):
        render_fullship_zoom_pngs(
            dummy_dxf,
            {"3A_FRAMES": [0.0, 0.0, 100.0, 100.0]},
            tmp_path / "zooms",
            views=[{"name": "sub/escape.png", "title": "BAD", "bbox": [0.0, 0.0, 100.0, 100.0]}],
            run_id="R1",
        )

    # SEC-02: Forbidden governance escalation rejected
    bad_gov = json.loads(json.dumps(spec))
    bad_gov["governance"]["MARINE"] = "ADMITTED"
    with pytest.raises(ValueError, match="GOVERNANCE_POLICY_VIOLATION"):
        load_and_validate_vessel_spec(bad_gov)

    # SEC-05: Profile path traversal rejected
    bad_prof = json.loads(json.dumps(spec))
    bad_prof["presentation_profile"]["profile_id"] = "../evil_profile"
    with pytest.raises(ValueError, match="UNTRUSTED_PROFILE_PATH_FORBIDDEN"):
        load_and_validate_vessel_spec(bad_prof)

    # INT-04: Runtime v2 schema enforces regime required keys & bounds
    bad_v2 = json.loads(json.dumps(spec))
    del bad_v2["fullship_config"]["regimes"][0]["deck_plate_thk_mm"]
    with pytest.raises(ValueError, match="missing required keys"):
        load_and_validate_vessel_spec(bad_v2)

    bad_lbl = json.loads(json.dumps(spec))
    bad_lbl["fullship_config"]["part_labeling"] = {"shared_dn_label": ""}
    with pytest.raises(ValueError, match="shared_dn_label"):
        load_and_validate_vessel_spec(bad_lbl)

    bad_clr = json.loads(json.dumps(spec))
    bad_clr["fullship_config"]["part_labeling"] = {"edge_clearance_mm": -1.0}
    with pytest.raises(ValueError, match="edge_clearance_mm"):
        load_and_validate_vessel_spec(bad_clr)

    # Render rotated & centered TEXT cleanly in zoom PNGs
    rot_dxf = tmp_path / "rot_text.dxf"
    rdoc = ezdxf.new("AC1021")
    rmsp = rdoc.modelspace()
    rmsp.add_lwpolyline([(100.0, 100.0), (280.0, 100.0), (280.0, 1200.0), (100.0, 1200.0)], close=True)
    rmsp.add_text("58SN", dxfattribs={"height": 75.0, "rotation": 90.0, "halign": 1, "valign": 2, "insert": (190.0, 650.0), "align_point": (190.0, 650.0)})
    rdoc.saveas(rot_dxf)
    z_out = render_fullship_zoom_pngs(
        rot_dxf,
        {"3A_FRAMES": [0.0, 0.0, 400.0, 1300.0]},
        tmp_path / "rot_zooms",
        views=[{"name": "rot_test.png", "title": "ROT TEST", "bbox": [0.0, 0.0, 400.0, 1300.0]}],
        run_id="R_ROT",
    )
    assert z_out["paths"][0].exists() and z_out["paths"][0].stat().st_size > 2000


def test_sec06_dxfout_immutable_checked_fails_closed_on_nonzero_rc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dwg = tmp_path / "cand.dwg"
    dwg.write_bytes(b"AC1032")
    out_dxf = tmp_path / "out.dxf"
    fake_accore = tmp_path / "accoreconsole.exe"
    fake_accore.write_bytes(b"MZ")

    def _fake_fail(accore_exe, source_dwg, disposable_dwg, script_path, script_lines, output_dxf, ac_bin, ac_env):
        output_dxf.write_bytes(b"PARTIAL")
        receipt = {
            "primary_dwg_sha256_before": "a" * 64,
            "primary_dwg_sha256_after": "a" * 64,
            "input_sha256": "a" * 64,
            "input_sha256_after": "a" * 64,
            "read_only_mask_used": False,
            "input_immutable": True,
            "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED",
            "output_sha256": "b" * 64,
            "exit_code": 1,
        }
        return subprocess.CompletedProcess(args=["accore"], returncode=1, stdout="", stderr="err"), receipt, "err"

    monkeypatch.setattr(rvp, "_run_accore_immutable_dwg", _fake_fail)
    with pytest.raises(RuntimeError, match="handle sync failed"):
        _dxfout_immutable_checked(dwg, out_dxf, accore_exe=fake_accore, scratch_dir=tmp_path / "scratch")


def test_sec_p1_7_overlapping_parent_child_locks_and_int_p1_schema_honest_level_a(tmp_path: Path) -> None:
    from dxf_builder_lib.marine.vessel_spec import validate_gate_receipt_schema

    parent_dir = tmp_path / "parent_out"
    child_dir = parent_dir / "child_out"
    parent_dir.mkdir(parents=True, exist_ok=True)
    child_dir.mkdir(parents=True, exist_ok=True)

    # Parent lock blocks child run; child lock blocks parent run
    with rvp._acquire_output_dir_lock(parent_dir, "R_PARENT"):
        with pytest.raises(RuntimeError, match="PIPELINE_OUTPUT_DIR_LOCKED"):
            with rvp._acquire_output_dir_lock(child_dir, "R_CHILD"):
                pass

    with rvp._acquire_output_dir_lock(child_dir, "R_CHILD"):
        with pytest.raises(RuntimeError, match="PIPELINE_OUTPUT_DIR_LOCKED"):
            with rvp._acquire_output_dir_lock(parent_dir, "R_PARENT"):
                pass

    # INT-P1-1: gate_receipts_v3 root oneOf composition rejects empty/garbage objects
    for bad_payload in ({}, {"garbage": 1}):
        with pytest.raises(ValueError, match="GATE_RECEIPT_SCHEMA_VIOLATION"):
            validate_gate_receipt_schema(bad_payload, def_name=None)

    # INT-P1-1 & INT-P1-3 on real pipeline run with --skip-autocad
    spec, loft = _make_v2_spec_and_loft()
    src_doc = ezdxf.new("AC1021")
    src_doc.layers.add("DOTHI", color=8)
    cl_x = 150000.0
    spec["fullship_config"]["cl_x"] = cl_x
    spec["fullship_config"]["x_window"] = [142000.0, 158000.0]
    spec["fullship_config"]["pilot_stations"] = [0, 4, 7, 11]
    for st_idx, sec in loft.sections.items():
        src_doc.modelspace().add_lwpolyline([(cl_x + x, y) for x, y in sec.pts], close=False, dxfattribs={"layer": f"FR_{st_idx}"})
    for txt in ("cd0 offset 0", "cd1 offset 775", "cd2 offset 1550", "sm1-1250", "sm2-2100"):
        src_doc.modelspace().add_text(txt, dxfattribs={"layer": "DOTHI", "height": 50.0, "insert": (cl_x, 0.0)})
    src_dxf = tmp_path / "src.dxf"
    src_doc.saveas(src_dxf)
    spec_path = tmp_path / "SPEC.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    out_dir = tmp_path / "pipe_int"

    rc = runner_main([
        "--spec", str(spec_path),
        "--source-dxf", str(src_dxf),
        "--out-dir", str(out_dir),
        "--run-id", "TEST_INT_P1",
        "--skip-autocad",
        "--run-post-lock-reveal",
    ])
    assert rc == 0

    schema_rec = json.loads((out_dir / "SCHEMA_VALIDATION_RECEIPT.json").read_text(encoding="utf-8"))
    assert schema_rec["all_valid"] is True
    assert schema_rec["root_oneof_enforced"] is True
    assert {c["schema_def"] for c in schema_rec["receipt_checks"] if c["valid"]} == {
        "G00A_INTAKE_AND_SOURCE_HASH",
        "G00B_DESIGN_INVENTORY_COVERAGE",
        "G14_CROSS_ZONE_3D_CONSISTENCY",
        "G15_ARTIFACT_SET_COHERENCE",
    }

    hs = json.loads((out_dir / "HANDOFF_SUMMARY.json").read_text(encoding="utf-8"))
    assert hs["release_levels"]["LEVEL_A_REVIEW_CANDIDATE"] == "OFFLINE_PARTIAL_NATIVE_NOT_RUN"
    assert "ENGINEERING_GATES_PRE_NATIVE" in hs["artifact_sha256_map"]
    assert "PILOT_STAGE_REPORT" in hs["artifact_sha256_map"]
    unified = json.loads((out_dir / "G01_G15_UNIFIED_GATES_REPORT.json").read_text(encoding="utf-8"))
    assert unified["gates"]["G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE"]["status"] == "NOT RUN"
    g15_checked = set(unified["gates"]["G15_ARTIFACT_SET_COHERENCE"]["checked_artifacts"])
    assert {"ENGINEERING_GATES_PRE_NATIVE", "PILOT_STAGE_REPORT"} <= g15_checked

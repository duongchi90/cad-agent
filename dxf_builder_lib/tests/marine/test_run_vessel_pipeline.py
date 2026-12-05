"""End-to-end tests for S0-S6 run_vessel_pipeline CLI & G00A-G15 closed loop."""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
import pytest

from dxf_builder_lib.marine.cad_production_gates import sha256_file
from dxf_builder_lib.marine.run_vessel_pipeline import main as runner_main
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
    assert unified["overall_pass"] is True
    assert unified["run_id"] == "TEST_RUN_E2E"
    assert unified["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"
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

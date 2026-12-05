"""End-to-end tests for VESSEL_SPEC v1, Gate 0 preflight, Pilot harness, auto-handoff, lock refusal, and zoom PNGs."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from dxf_builder_lib.marine import (
    PreflightRecord,
    build_technical_pilot,
    check_dwg_lock_or_fail,
    load_and_validate_vessel_spec,
    run_preflight_audit,
)
from dxf_builder_lib.marine.cad_production_gates import sha256_file
from dxf_builder_lib.marine.pilot_harness import PilotBuildModel, PilotPartRecord


def _make_sample_spec(profile_id: str = "MHH26_189_ENGINEER_STYLE") -> dict:
    return {
        "schema_version": "1.0.0",
        "vessel_id": f"PILOT_{profile_id}",
        "spec_version": "0.1.0",
        "handover_status": "PARTIAL",
        "governance": {
            "MARINE": "NOT_ADMITTED",
            "CNC": "HOLD",
            "HOLDOUT": "SEALED",
            "OUTPUT": "REVIEW_ONLY",
        },
        "station_regimes": [
            {"regime_id": "CARGO_HOLD", "floor_type": "OPEN_OR_DB"},
            {"regime_id": "ENGINE_ROOM", "floor_type": "CURVED_600"},
            {"regime_id": "BOW_CONTINUOUS", "floor_type": "CONTINUOUS_CL"},
        ],
        "material_face_rules": {
            "deck_plate_thickness_dir": "UPWARD_FROM_THEORETICAL",
            "deck_plate_thickness_mm": 14.0,
            "dim_on_actual_geometry": True,
        },
        "thickness_and_profiles": {
            "thk_colors": {"s6": 3, "s8": 4, "s10": 2, "s14": 1},
            "t_profiles": [{"id": "T120x12/580x10", "flange_w": 120, "flange_t": 12, "web_h": 580, "web_t": 10}],
        },
        "cutouts_and_strips": {
            "notch_radii_mm": [8.0, 30.0, 50.0],
            "shared_station_axis": True,
        },
        "plate_extraction": {"arrow_outside_contour": True},
        "presentation_profile": {"profile_id": profile_id},
        "source_binding": [
            {
                "SOURCE": "ENGINEER_DRAWING",
                "CONFIDENCE": "VERIFIED",
                "source_file": "source_fixture.dxf",
                "source_handle": "1A2B",
                "geometry_fingerprint": "abcd1234abcd1234",
                "material_face": "AFT_FACE_DATUM",
                "datum_role": "TRANSVERSE_FRAME",
                "qcvn_clause": "2A-2.4.3",
                "review_status": "VERIFIED_FROM_SOURCE",
                "open_gap_id": None,
            },
            {
                "SOURCE": "WORK_DOC",
                "CONFIDENCE": "UNVERIFIED",
                "source_file": "missing_seachest_doc",
                "source_handle": "NONE",
                "geometry_fingerprint": "WITNESS_ONLY",
                "material_face": "UNVERIFIED",
                "datum_role": "SEACHEST_BOX",
                "qcvn_clause": "2A-2.3.5",
                "review_status": "MISSING_SOURCE",
                "open_gap_id": "GAP_M03_MISSING_SOURCE",
            },
        ],
        "qcvn_matrix": [
            {"clause": "2A-2.4.8-5", "status": "UNVERIFIED", "open_gap_id": "GAP_M04_H_MISSING"}
        ],
        "provenance_policy": {"require_source_confidence_tags": True},
        "open_gap_policy": {
            "forbid_zero_qty_masking_on_fabrication": True,
            "block_complete_when_open_gaps_gt_zero": True,
        },
        "station_edge_cases": [
            {"station": "S102", "status": "CONFLICT", "open_gap_id": "GAP_S102_25_VS_26"}
        ],
    }


def test_vessel_spec_validation_rules() -> None:
    spec = _make_sample_spec()
    validated = load_and_validate_vessel_spec(spec)
    assert len(validated["_meta"]["spec_sha256"]) == 64
    assert validated["_meta"]["open_gap_count"] == 3

    # Reject claiming VERIFIED_COMPLETE while open_gap_ids are present
    bad_complete = copy.deepcopy(spec)
    bad_complete["handover_status"] = "VERIFIED_COMPLETE"
    with pytest.raises(ValueError, match="forbidden when open_gap_id"):
        load_and_validate_vessel_spec(bad_complete)

    # Reject disabling zero-qty fabrication masking prohibition
    bad_zero_mask = copy.deepcopy(spec)
    bad_zero_mask["open_gap_policy"]["forbid_zero_qty_masking_on_fabrication"] = False
    with pytest.raises(ValueError, match="forbid_zero_qty_masking_on_fabrication"):
        load_and_validate_vessel_spec(bad_zero_mask)

    # Reject invalid SOURCE enum
    bad_src = copy.deepcopy(spec)
    bad_src["source_binding"][0]["SOURCE"] = "GUESSED"
    with pytest.raises(ValueError, match="invalid SOURCE"):
        load_and_validate_vessel_spec(bad_src)


def test_gate0_preflight_audit_outputs_manifest_and_3col_md(tmp_path: Path) -> None:
    src = tmp_path / "immutable_design.dxf"
    src.write_text("0\nSECTION\n2\nEOF\n", encoding="utf-8")
    sha_before = sha256_file(src)

    recs = [
        PreflightRecord(
            item_id="S56-FRAME",
            description="Khung suon khoang hang S56",
            SOURCE="ENGINEER_DRAWING",
            CONFIDENCE="VERIFIED",
            source_file=src.name,
            source_handle="10A",
            geometry_fingerprint="1111222233334444",
            material_face="AFT_FACE",
            datum_role="FRAME_OUTER",
            qcvn_clause="2A-2.4.3",
            review_status="VERIFIED_FROM_SOURCE",
            open_gap_id=None,
        ),
        PreflightRecord(
            item_id="S102-BEAM",
            description="Phan loai xa S102 (25 vs 26)",
            SOURCE="ENGINEER_DRAWING",
            CONFIDENCE="UNVERIFIED",
            source_file=src.name,
            source_handle="F20F9/F20FA",
            geometry_fingerprint="5555666677778888",
            material_face="UPPER_FACE",
            datum_role="STRONG_BEAM",
            qcvn_clause="2A-2.4.5",
            review_status="CONFLICT_NEED_DECISION",
            open_gap_id="GAP_B4_S102",
        ),
        PreflightRecord(
            item_id="M03-SEACHEST",
            description="Hop thong song M-03",
            SOURCE="WORK_DOC",
            CONFIDENCE="UNVERIFIED",
            source_file="NONE",
            source_handle="NONE",
            geometry_fingerprint="NONE",
            material_face="UNKNOWN",
            datum_role="SEACHEST",
            qcvn_clause="2A-2.3.5",
            review_status="MISSING_SOURCE",
            open_gap_id="GAP_B14_M03",
        ),
    ]
    out_json = tmp_path / "preflight.json"
    out_md = tmp_path / "preflight.md"
    rep = run_preflight_audit("DH2604_PILOT", recs, [src], out_json, out_md)

    assert sha256_file(src) == sha_before
    assert rep["counts"] == {
        "total": 3,
        "verified_from_source": 1,
        "conflict_need_decision": 1,
        "missing_source": 1,
        "open_gap_count": 2,
    }
    md_text = out_md.read_text(encoding="utf-8")
    assert "| Đủ nguồn | Xung đột cần chốt | Thiếu nguồn |" in md_text
    assert "GAP_B4_S102" in md_text
    assert "GAP_B14_M03" in md_text


def test_forbid_zero_qty_on_fabrication_and_locked_dwg_refuses_r2(tmp_path: Path) -> None:
    model = PilotBuildModel(vessel_id="TEST", profile_id="GENERIC_MARINE_2D", spec_sha256="a" * 64)
    with pytest.raises(ValueError, match="Forbidden X1=X2=0 masking"):
        model.add_fabrication_part(
            PilotPartRecord(
                part_code="BAD-ZERO-PLATE",
                panel="Z4",
                layer="SUON",
                thickness_tag="s8",
                thickness_mm=8.0,
                x1_qty=0,
                x2_qty=0,
                handle="10",
                geometry_fingerprint="f" * 16,
                authority_status="PASS_WITH_SCOPE",
                role="PLATE",
            )
        )

    dwg = tmp_path / "locked_pilot.dwg"
    dwg.write_bytes(b"DUMMY_DWG")
    dwl = tmp_path / "locked_pilot.dwl"
    dwl.write_text("LOCKED_BY_ACAD", encoding="utf-8")
    with pytest.raises(PermissionError, match="AutoCAD lock file present"):
        check_dwg_lock_or_fail(dwg)
    assert not (tmp_path / "locked_pilot_R2.dwg").exists()


@pytest.mark.parametrize("profile_id", ["MHH26_189_ENGINEER_STYLE", "DH2607_05"])
def test_pilot_harness_e2e_cross_profile_single_source_and_zoom_pngs(tmp_path: Path, profile_id: str) -> None:
    src = tmp_path / "immutable_source.dxf"
    src.write_text("0\nSECTION\n2\nEOF\n", encoding="utf-8")
    sha_before = sha256_file(src)

    spec = _make_sample_spec(profile_id)
    out_dir = tmp_path / f"run_{profile_id}"
    res = build_technical_pilot(
        spec,
        out_dir=out_dir,
        source_files=[src],
        run_autocad=False,
        render_zooms=True,
    )

    assert sha256_file(src) == sha_before
    rep = res["gate_report"]
    assert rep["overall_pass"] is True
    assert rep["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"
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
    assert rep["gates"]["G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE"]["status"] == "NOT RUN"

    # Single-source synchronization check across SOURCE_MAP, PART_REGISTRY, BOM, HANDOFF
    src_map = json.loads(res["artifacts"]["source_map"].read_text(encoding="utf-8"))
    reg = json.loads(res["artifacts"]["part_registry"].read_text(encoding="utf-8"))
    bom = json.loads(res["artifacts"]["bom"].read_text(encoding="utf-8"))
    handoff = res["artifacts"]["handoff"].read_text(encoding="utf-8")

    assert bom["release_state"] == "REVIEW_ONLY_PARTIAL_REVIEW_WITH_GAPS"
    assert bom["cnc_state"] == "HOLD"
    assert len(src_map["suon_parts"]) == reg["fabrication_part_count"] + reg["witness_item_count"]
    assert len(bom["rows"]) == len(src_map["suon_parts"])
    assert reg["presentation_checks"]["z4_outer_arrow_hits"] == 0
    assert reg["presentation_checks"]["t_profile_separate_dims"] == 4
    assert f"Fabrication Parts Emitted: `{reg['fabrication_part_count']}`" in handoff
    assert f"Isolated Witness Items (`X1=X2=0`): `{reg['witness_item_count']}`" in handoff

    # All 5 zoom PNGs rendered & non-empty
    zooms = res["zoom_pngs"]
    assert len(zooms) == 5
    for zp in zooms:
        assert zp.exists() and zp.stat().st_size > 4_000

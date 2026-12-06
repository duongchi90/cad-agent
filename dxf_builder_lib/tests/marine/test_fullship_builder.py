"""Integration tests for VESSEL_SPEC v2, SheetZonePacker, and 1:1 fullship_builder."""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf

from dxf_builder_lib.marine import (
    HullStationLoft,
    SheetZonePacker,
    build_fullship_1to1,
    classify_spec_gaps,
    load_and_validate_vessel_spec,
    merge_gate_reports,
    run_cross_zone_3d_consistency_gate,
    run_engineering_gates,
    run_universal_cad_gates,
)


def _make_v2_spec_and_loft() -> tuple[dict, HullStationLoft]:
    curves: dict[int, list[tuple[float, float]]] = {}
    for s in range(12):
        if s <= 2:
            hb = 4200.0 + s * 400.0
            ky = 800.0 - s * 250.0
            dy = 5200.0
        elif s <= 5:
            hb = 5500.0
            ky = 250.0
            dy = 5050.0
        elif s <= 8:
            hb = 6000.0
            ky = 0.0
            dy = 4860.0
        else:
            # Includes narrow bow end at s=11
            shrink = s - 8
            hb = 6000.0 - shrink * 1400.0  # 4600, 3200, 1800
            ky = 0.0 if shrink < 2 else (shrink - 1) * 1800.0
            dy = 4860.0 + shrink * 200.0
        curves[s] = [
            (0.0, ky),
            (0.75 * hb, ky),
            (0.95 * hb, ky + 600.0),
            (hb, ky + 1200.0),
            (hb, dy),
        ]

    spec = {
        "schema_version": "2.0.0",
        "vessel_id": "SYNTHETIC_FULLSHIP_V2",
        "spec_version": "2.0.0-test",
        "handover_status": "PARTIAL",
        "execution_mode_config": {
            "execution_mode": "BLIND_BENCHMARK",
            "style_reference_policy": "PRESENTATION_ONLY",
            "answer_layer_policy": "LOCKED_UNTIL_HASH",
            "cross_vessel_geometry_policy": "FORBIDDEN",
        },
        "gap_registry": [
            {
                "gap_id": "GAP_NOTCH_RADII_UNSPECIFIED",
                "gap_class": "QUARANTINABLE_GAP",
                "blocking_effect": "ISOLATED_ON_WITNESS",
                "affected_parts": ["CUTOUT_RADII"],
                "allowed_release_level": "LEVEL_B_REVIEW",
                "required_source": "WORKSHOP_SPEC",
                "resolution_owner": "NAVAL_ARCHITECT",
            }
        ],
        "governance": {
            "MARINE": "NOT_ADMITTED",
            "CNC": "HOLD",
            "HOLDOUT": "SEALED",
            "OUTPUT": "REVIEW_ONLY",
        },
        "station_regimes": [
            {"regime_id": "STERN", "floor_type": "RISING_500"},
            {"regime_id": "ENGINE_ROOM", "floor_type": "ER_RISING_500"},
            {"regime_id": "CARGO", "floor_type": "DB_500"},
            {"regime_id": "BOW", "floor_type": "CURVED_BOW_500"},
        ],
        "material_face_rules": {
            "deck_plate_thickness_dir": "UPWARD_FROM_THEORETICAL",
            "deck_plate_thickness_mm": 12.0,
            "dim_on_actual_geometry": True,
        },
        "thickness_and_profiles": {
            "thk_colors": {"s8": 4, "s10": 2, "s12": 6},
            "t_profiles": [{"id": "T125x8/500x8", "flange_w": 125, "flange_t": 8, "web_h": 492, "web_t": 8}],
        },
        "cutouts_and_strips": {"notch_radii_mm": [], "shared_station_axis": True},
        "plate_extraction": {"arrow_outside_contour": True},
        "presentation_profile": {"profile_id": "LS70_2615SD_ENGINEER"},
        "source_binding": [
            {
                "SOURCE": "ENGINEER_DRAWING",
                "CONFIDENCE": "VERIFIED",
                "source_file": "synthetic.dxf",
                "source_handle": "10",
                "geometry_fingerprint": "1111222233334444",
                "material_face": "MOULDED",
                "datum_role": "HULL_LINESPLAN",
                "qcvn_clause": "QCVN_72_2025_BGTVT",
                "review_status": "VERIFIED_FROM_SOURCE",
                "open_gap_id": None,
            },
            {
                "SOURCE": "WORK_DOC",
                "CONFIDENCE": "UNVERIFIED",
                "source_file": "NONE",
                "source_handle": "NONE",
                "geometry_fingerprint": "WITNESS_ONLY",
                "material_face": "UNKNOWN",
                "datum_role": "CUTOUT_RADII",
                "qcvn_clause": "NONE",
                "review_status": "MISSING_SOURCE",
                "open_gap_id": "GAP_NOTCH_RADII_UNSPECIFIED",
            },
        ],
        "qcvn_matrix": [],
        "provenance_policy": {"require_source_confidence_tags": True},
        "open_gap_policy": {
            "forbid_zero_qty_masking_on_fabrication": True,
            "block_complete_when_open_gaps_gt_zero": True,
        },
        "station_edge_cases": [],
        "fullship_config": {
            "pitch_mm": 500.0,
            "cl_x": 0.0,
            "regimes": [
                {
                    "regime_id": "STERN",
                    "station_start": 0,
                    "station_end": 2,
                    "floor_mode": "HULL_PLUS_H",
                    "floor_height_mm": 500.0,
                    "girder_x_mm": [0.0, 775.0, 1550.0, 2325.0],
                    "inner_wall_x_mm": 3200.0,
                    "deck_beam_depth_mm": 180.0,
                    "deck_plate_thk_mm": 8.0,
                    "side_depth_mm": 180.0,
                    "thk_tag": "s8",
                    "thk_mm": 8.0,
                },
                {
                    "regime_id": "ENGINE_ROOM",
                    "station_start": 3,
                    "station_end": 5,
                    "floor_mode": "HULL_PLUS_H",
                    "floor_height_mm": 500.0,
                    "girder_x_mm": [0.0, 775.0, 1550.0, 2325.0, 3100.0],
                    "inner_wall_x_mm": 4050.0,
                    "side_split_y_mm": 2276.0,
                    "deck_beam_depth_mm": 180.0,
                    "deck_plate_thk_mm": 8.0,
                    "side_depth_mm": 180.0,
                    "thk_tag": "s8",
                    "thk_mm": 8.0,
                },
                {
                    "regime_id": "CARGO",
                    "station_start": 6,
                    "station_end": 8,
                    "floor_mode": "FLAT",
                    "floor_height_mm": 500.0,
                    "girder_x_mm": [0.0, 775.0, 1550.0, 2325.0, 3100.0, 3875.0],
                    "inner_wall_x_mm": 4650.0,
                    "deck_beam_depth_mm": 180.0,
                    "deck_plate_thk_mm": 12.0,
                    "side_depth_mm": 180.0,
                    "thk_tag": "s8",
                    "thk_mm": 8.0,
                },
                {
                    "regime_id": "BOW",
                    "station_start": 9,
                    "station_end": 11,
                    "floor_mode": "FLAT",
                    "floor_height_mm": 500.0,
                    "girder_x_mm": [0.0, 775.0, 1550.0, 2325.0, 3100.0],
                    "inner_wall_x_mm": 4650.0,
                    "sn1_inner_x_mm": 3875.0,
                    "side_split_y_mm": 1250.0,
                    "deck_beam_depth_mm": 180.0,
                    "deck_plate_thk_mm": 8.0,
                    "side_depth_mm": 180.0,
                    "thk_tag": "s8",
                    "thk_mm": 8.0,
                },
            ],
            "longitudinal_girders": [
                {"code": "CD0", "x_mm": 0.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8", "thk_mm": 8.0},
                {"code": "CD1", "x_mm": 775.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8", "thk_mm": 8.0},
                {"code": "CD2", "x_mm": 1550.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8", "thk_mm": 8.0},
            ],
            "side_stringers": [
                {"code": "SM1", "z_mm": 1250.0, "web_width_mm": 180.0, "thk_tag": "s8", "thk_mm": 8.0},
                {"code": "SM2", "z_mm": 2100.0, "web_width_mm": 180.0, "thk_tag": "s8", "thk_mm": 8.0},
            ],
            "bulkheads": [
                {"code": "BH_S0", "station_index": 0, "deck_plate_offset_mm": 8.0, "mirror_full_breadth": True, "stiffener_x_positions": [775.0, 1550.0], "thk_tag": "s8"},
                {"code": "BH_S6", "station_index": 6, "deck_plate_offset_mm": 12.0, "mirror_full_breadth": True, "stiffener_x_positions": [775.0, 1550.0], "thk_tag": "s8"},
            ],
            "witness_items": [
                {"item_id": "WIT_R8_R30_R50", "open_gap_id": "GAP_NOTCH_RADII_UNSPECIFIED", "label": "NOTCH RADII QUARANTINED"}
            ],
            "layout": {"frame_cols": 4, "frame_cell_w": 9200.0, "frame_cell_h": 8600.0, "dim_stations": [0, 4, 7, 10]},
        },
    }
    return spec, HullStationLoft.from_station_curves(curves, pitch_mm=500.0)


def _make_source_dxf_from_loft(loft: HullStationLoft, path: Path) -> Path:
    doc = ezdxf.new("AC1021")
    msp = doc.modelspace()
    doc.layers.add("DOTHI", color=8)
    for st_idx, sec in loft.sections.items():
        msp.add_lwpolyline(list(sec.pts), close=False, dxfattribs={"layer": f"FR_{st_idx}"})
    for txt in ("cd0 offset 0", "cd1 offset 775", "cd2 offset 1550", "sm1-1250", "sm2-2100"):
        msp.add_text(txt, dxfattribs={"layer": "DOTHI", "height": 50.0, "insert": (0.0, 0.0)})
    doc.saveas(path)
    return path


def test_sheet_zone_packer_guarantees_disjoint_zones_in_positive_y() -> None:
    packer = SheetZonePacker(origin=(2000.0, 2000.0), padding_mm=5000.0)
    z1 = packer.place_zone("A", (0.0, 0.0, 10000.0, 4000.0), new_row=True)
    z2 = packer.place_zone("B", (0.0, 0.0, 8000.0, 6000.0), new_row=False)
    z3 = packer.place_zone("C", (-500.0, -500.0, 20000.0, 5000.0), new_row=True)
    assert z1.world_bbox[1] >= 2000.0
    assert z2.world_bbox[0] >= z1.world_bbox[2] + 5000.0 - 1e-6
    assert z3.world_bbox[1] >= max(z1.world_bbox[3], z2.world_bbox[3]) + 5000.0 - 1e-6


def test_fullship_builder_passes_g01_g14_without_autocad(tmp_path: Path) -> None:
    spec, loft = _make_v2_spec_and_loft()
    load_and_validate_vessel_spec(spec)
    assert len(classify_spec_gaps(spec)["QUARANTINABLE_GAP"]) == 1
    src_dxf = _make_source_dxf_from_loft(loft, tmp_path / "synthetic_src.dxf")
    src_doc = ezdxf.readfile(src_dxf)
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_RUN_1", source_doc=src_doc)

    g01_09 = run_universal_cad_gates(
        dxf_path=res["dxf_path"],
        source_map_path=res["source_map_path"],
        profile="LS70_2615SD_ENGINEER",
        claimed_status="PARTIAL",
        skip_autocad=True,
    )
    g10_13 = run_engineering_gates(
        dxf_path=res["dxf_path"],
        source_map_path=res["source_map_path"],
        part_registry_path=res["part_registry_path"],
        bom_path=res["bom_path"],
        profile="LS70_2615SD_ENGINEER",
        source_scale_check_dxf=src_dxf,
        source_doc=src_doc,
        spec=spec,
        min_closed_contours=30,
        min_group_counts={"3A_FRAMES": 20, "3B_LONGITUDINAL": 5, "3C_BULKHEADS": 2},
        min_total_dims=12,
        min_dims_per_zone={"3A_FRAMES": 4, "3B_LONGITUDINAL": 4, "3C_BULKHEADS": 2},
        require_native_dwg_handles=False,
    )
    g14 = run_cross_zone_3d_consistency_gate(res["dxf_path"], res["source_map_path"], spec, loft)
    assert g14["status"] == "PASS", g14
    merged = merge_gate_reports(g01_09, g10_13, extra_gates={"G14_CROSS_ZONE_3D_CONSISTENCY": g14}, run_id="TEST_RUN_1")
    assert merged["overall_pass"] is False, json.dumps(merged, indent=2)
    assert merged["offline_executed_pass"] is True
    assert merged["summary_verdict"] == "PARTIAL_WITH_OPEN_GAPS"
    assert g01_09["gates"]["G06_STRUCTURAL_CONTOUR_INTEGRITY"]["lwpolyline_role_counts"].get("UNCLASSIFIED", 0) == 0
    for gid in (
        "G10_TRUE_SCALE_AND_FABRICATION_COVERAGE",
        "G11_LAYOUT_AND_TEXT_COLLISION",
        "G12_STRUCTURAL_TOPOLOGY_AND_SEAM",
        "G13_DIM_COMPLETENESS_AND_SYNC",
        "G14_CROSS_ZONE_3D_CONSISTENCY",
    ):
        assert merged["gates"][gid]["status"] == "PASS", merged["gates"][gid]


def test_fullship_builder_propagates_gap_registry_to_affected_parts_and_bom(tmp_path: Path) -> None:
    spec, loft = _make_v2_spec_and_loft()
    spec["gap_registry"].append({
        "gap_id": "GAP_HOLD_BH_S6",
        "gap_class": "QUARANTINABLE_GAP",
        "blocking_effect": "HOLD_FABRICATION_RELEASE",
        "affected_parts": ["BH_S6"],
        "allowed_release_level": "LEVEL_B_REVIEW",
        "required_source": "NA_SIGN_OFF",
        "resolution_owner": "NAVAL_ARCHITECT",
    })
    load_and_validate_vessel_spec(spec)
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="RUN_GAP_PROP")

    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    reg = json.loads(res["part_registry_path"].read_text(encoding="utf-8"))
    bom = json.loads(res["bom_path"].read_text(encoding="utf-8"))

    bh_smap = next(r for r in smap["suon_parts"] if r["part_code"] == "BH_S6")
    bh_reg = next(r for r in reg["parts"] if r["part_code"] == "BH_S6")
    bh_bom = next(r for r in bom["rows"] if r["part_code"] == "BH_S6")
    for obj in (bh_smap, bh_reg, bh_bom):
        assert "GAP_HOLD_BH_S6" in obj["open_gaps"]
        assert obj["authority_status"] == "REVIEW_WITH_GAPS"
        assert obj["fabrication_hold"] is True
        assert obj["releasable_qty"] == 0
    assert bom["parts_on_hold_count"] >= 1

    g14_ok = run_cross_zone_3d_consistency_gate(res["dxf_path"], res["source_map_path"], spec, loft)
    assert g14_ok["status"] == "PASS"

    # Strip propagated gap from BH_S6 -> G14 MUST catch GAP_PROPAGATION_MISSING!
    bh_smap["open_gaps"] = []
    bad_smap = tmp_path / "stripped_smap.json"
    bad_smap.write_text(json.dumps(smap), encoding="utf-8")
    g14_bad = run_cross_zone_3d_consistency_gate(res["dxf_path"], bad_smap, spec, loft)
    assert g14_bad["status"] == "FAIL"
    assert any(m["check"] == "GAP_PROPAGATION_MISSING" and m["part_code"] == "BH_S6" for m in g14_bad["mismatches"])

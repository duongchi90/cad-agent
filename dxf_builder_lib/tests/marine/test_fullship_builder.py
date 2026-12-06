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
from dxf_builder_lib.marine.marine_primitives import interp_y_at_x, point_in_polygon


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


def test_fullship_builder_places_interior_labels_and_groups_identical_dn_parts(tmp_path: Path) -> None:
    spec, loft = _make_v2_spec_and_loft()
    src_dxf = _make_source_dxf_from_loft(loft, tmp_path / "lbl_src.dxf")
    src_doc = ezdxf.readfile(src_dxf)
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_LABELS", source_doc=src_doc)

    doc = ezdxf.readfile(res["dxf_path"])
    msp = doc.modelspace()
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    reg = json.loads(res["part_registry_path"].read_text(encoding="utf-8"))
    bom = json.loads(res["bom_path"].read_text(encoding="utf-8"))

    fab_recs = [r for r in smap["suon_parts"] if r["layer"] == "0"]
    assert len(fab_recs) > 20
    assert len(reg["parts"]) == len(smap["suon_parts"])

    shared_dn_recs = []
    unique_dn_recs = []
    for rec in fab_recs:
        lbl = rec.get("drawing_label", "")
        lh = rec.get("label_handle", "")
        assert lbl, f"Missing drawing_label on {rec['part_code']}"
        assert lh, f"Missing label_handle on {rec['part_code']}"
        tent = msp.entitydb.get(lh)
        assert tent is not None and tent.dxftype() == "TEXT"
        assert tent.dxf.layer == "chu"
        assert tent.dxf.text == lbl
        ha = int(tent.dxf.get("halign", 0) or 0)
        va = int(tent.dxf.get("valign", 0) or 0)
        ap = getattr(tent.dxf, "align_point", None)
        pt = (float(ap.x), float(ap.y)) if ((ha != 0 or va != 0) and ap is not None) else (float(tent.dxf.insert.x), float(tent.dxf.insert.y))

        pent = msp.entitydb.get(rec["handle"])
        pts = [(float(p[0]), float(p[1])) for p in pent.get_points("xy")]
        assert point_in_polygon(pt, pts), f"Label {lbl} ({pt}) outside contour {rec['part_code']}"

        if "-DN-" in rec["part_code"]:
            if int(rec.get("identical_group_count", 1)) >= 2:
                shared_dn_recs.append(rec)
                assert lbl == "DN"
                assert str(rec.get("shape_group_id", "")).startswith("DN_STD_")
            else:
                unique_dn_recs.append(rec)
                assert lbl != "DN" and "DN" in lbl

    # Flat cargo stations (s=6..8) produce shared 'DN' plates while rising/tapered bays remain unique
    assert len(shared_dn_recs) >= 6
    assert res["labeled_part_count"] == len(fab_recs)
    assert res["shared_dn_instance_count"] == len(shared_dn_recs)
    assert isinstance(bom.get("grouped_summary"), list) and len(bom["grouped_summary"]) >= 2
    dn_grp = next(g for g in bom["grouped_summary"] if g["drawing_label"] == "DN")
    assert dn_grp["instance_count"] >= 2
    assert dn_grp["total_qty"] == 2 * dn_grp["instance_count"]


def test_er_rising_floor_preserves_inner_wall_and_regime_aware_g14(tmp_path: Path) -> None:
    spec, _ = _make_v2_spec_and_loft()
    curves: dict[int, list[tuple[float, float]]] = {}
    for s in range(4):
        xs_half = [i * 4050.0 / 6.0 for i in range(7)]
        pts = [(x, 350.0 + 920.0 * (x / 4050.0) ** 2) for x in xs_half]
        pts.extend([(4580.0, 1770.0), (5200.0, 2600.0), (5690.0, 5140.0)])
        curves[s] = pts
    loft = HullStationLoft.from_station_curves(curves, pitch_mm=500.0)

    fcfg = spec["fullship_config"]
    fcfg["regimes"] = [
        {
            "regime_id": "ER",
            "station_start": 0,
            "station_end": 3,
            "floor_mode": "HULL_PLUS_H",
            "floor_height_mm": 500.0,
            "girder_x_mm": [0.0, 2325.0],
            "inner_wall_x_mm": 4050.0,
            "side_split_offset_above_floor_mm": 350.0,
            "deck_beam_depth_mm": 180.0,
            "deck_plate_thk_mm": 8.0,
            "side_depth_mm": 180.0,
            "thk_tag": "s8",
            "thk_mm": 8.0,
        }
    ]
    fcfg["longitudinal_girders"] = [
        {"code": "CD0", "x_mm": 0.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8", "thk_mm": 8.0},
        {"code": "CD1", "x_mm": 775.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8", "thk_mm": 8.0},
        {"code": "CD3", "x_mm": 2325.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8", "thk_mm": 8.0},
    ]
    fcfg["side_stringers"] = [{"code": "SM2", "z_mm": 2500.0, "web_width_mm": 180.0, "thk_tag": "s8", "thk_mm": 8.0}]
    fcfg["bulkheads"] = [{"code": "BH_S0", "station_index": 0, "deck_plate_offset_mm": 8.0, "mirror_full_breadth": True, "stiffener_x_positions": [2325.0], "thk_tag": "s8"}]
    fcfg["layout"] = {"frame_cols": 4, "frame_cell_w": 9200.0, "frame_cell_h": 8600.0, "dim_stations": [1]}

    src_dxf = _make_source_dxf_from_loft(loft, tmp_path / "er_src.dxf")
    src_doc = ezdxf.readfile(src_dxf)
    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_ER_WALL", source_doc=src_doc)
    doc = ezdxf.readfile(res["dxf_path"])
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    ox, oy = smap["station_origins"]["1"]
    by_code = {r["part_code"]: r for r in smap["suon_parts"]}

    dn1_pts = [(p[0] - ox, p[1] - oy) for p in doc.entitydb.get(by_code["FR_001-DN-1"]["handle"]).get_points("xy")]
    dn2_pts = [(p[0] - ox, p[1] - oy) for p in doc.entitydb.get(by_code["FR_001-DN-2"]["handle"]).get_points("xy")]
    sn1_pts = [(p[0] - ox, p[1] - oy) for p in doc.entitydb.get(by_code["FR_001-SN1"]["handle"]).get_points("xy")]
    bm_pts = [(p[0] - ox, p[1] - oy) for p in doc.entitydb.get(by_code["FR_001-BM"]["handle"]).get_points("xy")]

    assert abs(min(p[0] for p in dn1_pts) - (-2321.0)) <= 1.0
    assert abs(max(p[0] for p in dn1_pts) - 0.0) <= 1.0
    assert abs(max(p[0] for p in dn2_pts) - (-2329.0)) <= 1.0
    assert abs(min(p[0] for p in dn2_pts) - (-4050.0)) <= 1.0
    hull_port = [(-px, py) for px, py in loft.sections[1].pts]
    exp_top_4050 = interp_y_at_x(hull_port, -4050.0) + 500.0
    edge_4050_y = max(p[1] for p in dn2_pts if abs(p[0] - (-4050.0)) <= 1.0)
    assert abs(edge_4050_y - exp_top_4050) <= 1.0
    assert abs(max(p[0] for p in sn1_pts) - (-4050.0)) <= 1.0
    assert abs(max(p[0] for p in bm_pts) - (-4050.0)) <= 1.0

    eng = run_engineering_gates(
        dxf_path=res["dxf_path"],
        source_map_path=res["source_map_path"],
        part_registry_path=res["part_registry_path"],
        bom_path=res["bom_path"],
        profile="LS70_2615SD_ENGINEER",
        source_scale_check_dxf=src_dxf,
        source_doc=src_doc,
        spec=spec,
        min_closed_contours=10,
        min_group_counts={"3A_FRAMES": 10},
        min_total_dims=4,
        min_dims_per_zone={"3A_FRAMES": 2},
        require_native_dwg_handles=False,
    )
    assert eng["overall_pass"] is True, eng
    g14 = run_cross_zone_3d_consistency_gate(res["dxf_path"], res["source_map_path"], spec, loft)
    assert g14["status"] == "PASS", g14

    # Adding CD1 at x=775 into ER.girder_x_mm without resplitting DN must fail G14!
    spec_bad = json.loads(json.dumps(spec))
    spec_bad["fullship_config"]["regimes"][0]["girder_x_mm"] = [0.0, 775.0, 2325.0]
    g14_bad = run_cross_zone_3d_consistency_gate(res["dxf_path"], res["source_map_path"], spec_bad, loft)
    assert g14_bad["status"] == "FAIL"
    assert any(m["check"] == "3A_DN_CROSSES_3B_CD" and m["girder"] == "CD1" for m in g14_bad["mismatches"])


def test_max_flat_or_hull_plus_h_transitions_smoothly_from_rising_to_flat(tmp_path: Path) -> None:
    spec, _ = _make_v2_spec_and_loft()
    curves = {
        0: [(0.0, 20.0), (2325.0, 80.0), (3100.0, 155.0), (4650.0, 710.0), (5400.0, 1600.0), (5880.0, 5020.0)],
        1: [(0.0, 0.0), (4800.0, 0.0), (5700.0, 600.0), (6000.0, 1200.0), (6000.0, 4860.0)],
    }
    loft = HullStationLoft.from_station_curves(curves, pitch_mm=500.0)
    fcfg = spec["fullship_config"]
    fcfg["regimes"] = [
        {
            "regime_id": "CARGO",
            "station_start": 0,
            "station_end": 1,
            "floor_mode": "MAX_FLAT_OR_HULL_PLUS_H",
            "floor_height_mm": 500.0,
            "girder_x_mm": [0.0, 775.0, 1550.0, 2325.0, 3100.0, 3875.0],
            "inner_wall_x_mm": 4650.0,
            "deck_beam_depth_mm": 180.0,
            "deck_plate_thk_mm": 12.0,
            "side_depth_mm": 180.0,
            "thk_tag": "s8",
            "thk_mm": 8.0,
        }
    ]
    fcfg["longitudinal_girders"] = [{"code": "CD0", "x_mm": 0.0, "web_height_mm": 500.0, "flat_top_z": 500.0, "thk_tag": "s8"}]
    fcfg["side_stringers"] = [{"code": "SM1", "z_mm": 2000.0, "web_width_mm": 180.0, "thk_tag": "s8"}]
    fcfg["bulkheads"] = [{"code": "BH_S1", "station_index": 1, "deck_plate_offset_mm": 12.0, "mirror_full_breadth": True, "thk_tag": "s8"}]
    fcfg["layout"] = {"frame_cols": 2, "frame_cell_w": 9200.0, "frame_cell_h": 8600.0, "dim_stations": [0, 1]}

    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_MAX_FLAT")
    doc = ezdxf.readfile(res["dxf_path"])
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    by_code = {r["part_code"]: r for r in smap["suon_parts"]}

    ox0, oy0 = smap["station_origins"]["0"]
    dn0_out = [(p[0] - ox0, p[1] - oy0) for p in doc.entitydb.get(by_code["FR_000-DN-6"]["handle"]).get_points("xy")]
    assert abs(min(p[0] for p in dn0_out) - (-4650.0)) <= 1.0
    assert max(p[1] for p in dn0_out) > 1200.0

    ox1, oy1 = smap["station_origins"]["1"]
    dn1_out = [(p[0] - ox1, p[1] - oy1) for p in doc.entitydb.get(by_code["FR_001-DN-6"]["handle"]).get_points("xy")]
    assert abs(max(p[1] for p in dn1_out) - 500.0) <= 1.0


def test_v36_workdoc_naming_and_interior_l_arrows_on_chu(tmp_path: Path) -> None:
    import math
    from dxf_builder_lib.marine import run_universal_cad_gates

    def _point_in_poly(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
        x, y = pt
        inside = False
        n = len(poly)
        j = n - 1
        for i in range(n):
            xi, yi = poly[i]
            xj, yj = poly[j]
            if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) + 1e-18) + xi):
                inside = not inside
            j = i
        return inside

    def _sample_poly(ent) -> list[tuple[float, float]]:
        pts = list(ent.get_points("xyb"))
        out: list[tuple[float, float]] = []
        n = len(pts)
        for i in range(n):
            x0, y0, b = pts[i]
            x1, y1, _ = pts[(i + 1) % n]
            out.append((float(x0), float(y0)))
            if abs(float(b)) > 1e-6:
                chord = math.hypot(x1 - x0, y1 - y0)
                if chord > 1e-6:
                    ang = 4.0 * math.atan(float(b))
                    rad = abs(chord / (2.0 * math.sin(ang / 2.0)))
                    mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                    h = math.sqrt(max(0.0, rad * rad - (chord / 2.0) ** 2))
                    ux, uy = -(y1 - y0) / chord, (x1 - x0) / chord
                    sign = 1.0 if float(b) >= 0 else -1.0
                    cx = mx + sign * h * (1.0 if abs(ang) <= math.pi else -1.0) * ux
                    cy = my + sign * h * (1.0 if abs(ang) <= math.pi else -1.0) * uy
                    a0 = math.atan2(y0 - cy, x0 - cx)
                    for k in range(1, 8):
                        ak = a0 + ang * (k / 8.0)
                        out.append((cx + rad * math.cos(ak), cy + rad * math.sin(ak)))
        return out

    spec, loft = _make_v2_spec_and_loft()
    spec["plate_extraction"] = {"arrow_outside_contour": False}
    spec["fullship_config"]["part_labeling"] = {
        "enabled": True,
        "shared_dn_label": "DN",
        "dn_match_tol_mm": 0.5,
        "station_separator": ".",
        "single_sn_index_one": True,
        "single_dn_index_one": True,
        "girder_label_prefix": "SD ",
        "orientation_arrow": {"enabled": True, "arm_len_mm": 50.0, "min_arm_len_mm": 12.0, "gap_mm": 4.0, "color": 7},
    }

    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_V36_ARROW")
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    preg = json.loads(res["part_registry_path"].read_text(encoding="utf-8"))
    doc = ezdxf.readfile(res["dxf_path"])

    src_doc = ezdxf.new("AC1021")
    src_doc.layers.add("DOTHI", color=8)
    cl_x = spec["fullship_config"]["cl_x"]
    for st_idx, sec in loft.sections.items():
        src_doc.modelspace().add_lwpolyline([(cl_x + x, y) for x, y in sec.pts], close=False, dxfattribs={"layer": f"FR_{st_idx}"})
    src_dxf = tmp_path / "src_scale_ref.dxf"
    src_doc.saveas(src_dxf)

    assert preg["arrow_marked_part_count"] == preg["fabrication_part_count"]
    assert preg["labeled_part_count"] == preg["fabrication_part_count"]

    labels = {r["part_code"]: r.get("drawing_label") for r in smap["suon_parts"]}
    assert labels["CD0"] == "SD 0"
    assert labels["CD1"] == "SD 1"
    assert labels["SM1"] == "SM1"
    assert labels["FR_004-SN1"] == "4.SN1"
    assert labels["FR_004-SN2"] == "4.SN2"
    assert labels["FR_008-SN"] == "8.SN1"
    assert labels["FR_008-MH"] == "8.MH"
    assert labels["FR_011-DN-2"] == "11.DN2"
    assert any(v == "DN" for v in labels.values())

    arrow_parts = [r for r in smap["suon_parts"] if r.get("arrow_handle")]
    assert len(arrow_parts) == preg["fabrication_part_count"]
    for rec in arrow_parts:
        arrow_ent = doc.entitydb.get(rec["arrow_handle"])
        contour_ent = doc.entitydb.get(rec["handle"])
        assert arrow_ent is not None and contour_ent is not None
        assert arrow_ent.dxftype() == "LWPOLYLINE"
        assert arrow_ent.dxf.layer == "chu"
        assert int(arrow_ent.dxf.color) == 7
        assert not arrow_ent.closed
        apts = [(float(p[0]), float(p[1])) for p in arrow_ent.get_points("xy")]
        assert len(apts) == 9
        poly = _sample_poly(contour_ent)
        assert all(_point_in_poly(pt, poly) for pt in apts), f"arrow escaped contour for {rec['part_code']}"

    eng = run_engineering_gates(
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
    assert eng["overall_pass"] is True, eng
    univ = run_universal_cad_gates(
        profile="LS70_2615SD_ENGINEER",
        dxf_path=res["dxf_path"],
        source_map_path=res["source_map_path"],
        skip_autocad=True,
    )
    assert univ["gates"]["G06_STRUCTURAL_CONTOUR_INTEGRITY"]["open_fabrication_contour_count"] == 0


def test_sec_p1_1_and_sec_p1_3_safe_ids_and_blind_layer_lock(tmp_path: Path) -> None:
    import pytest
    from dxf_builder_lib.marine.vessel_spec import load_and_validate_vessel_spec

    spec, loft = _make_v2_spec_and_loft()
    for bad_vid in ("../escape", "sub/dir", "CON", "aux"):
        bad = json.loads(json.dumps(spec))
        bad["vessel_id"] = bad_vid
        with pytest.raises(ValueError):
            load_and_validate_vessel_spec(bad)

    for bad_fn in ("../evil.dxf", "dir\\evil.dxf", "NUL.dxf", "bad.txt"):
        with pytest.raises(ValueError, match="UNSAFE_DXF_FILENAME"):
            build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="BAD_FN", dxf_filename=bad_fn)

    for bad_layer in ("0", "ANH TRUNG"):
        bad_w = json.loads(json.dumps(spec))
        bad_w["fullship_config"]["source_witness_layers"] = [bad_layer]
        with pytest.raises(ValueError, match="BLIND_ANSWER_LAYER_POLICY_VIOLATION"):
            load_and_validate_vessel_spec(bad_w)
        bad_t = json.loads(json.dumps(spec))
        bad_t["fullship_config"]["inventory_text_layers"] = [bad_layer]
        with pytest.raises(ValueError, match="BLIND_ANSWER_LAYER_POLICY_VIOLATION"):
            load_and_validate_vessel_spec(bad_t)

    # Under BLIND_BENCHMARK + LOCKED_UNTIL_HASH, build_fullship_1to1 never emits raw source_doc witness geometry
    src_doc = ezdxf.new("AC1021")
    src_doc.layers.add("PDF_WIT")
    src_doc.modelspace().add_lwpolyline([(0.0, 0.0), (500.0, 0.0), (500.0, 200.0)], dxfattribs={"layer": "PDF_WIT"})
    spec_blind = json.loads(json.dumps(spec))
    spec_blind["fullship_config"]["source_witness_layers"] = ["PDF_WIT"]
    spec_blind["fullship_config"]["witness_items"] = [{"item_id": "WIT_1", "open_gap_id": "GAP_TEST", "label": "W1"}]
    res = build_fullship_1to1(spec_blind, loft, source_doc=src_doc, out_dir=tmp_path, run_id="TEST_BLIND")
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    assert smap["witness_layer_geometry_skipped_blind"] is True
    assert smap["answer_layers_opened"] is False


def test_v36_curve_slice_dn_clustering_and_outside_leader_sm_labels(tmp_path: Path) -> None:
    from dxf_builder_lib.marine.engineering_gates import audit_cnc_labels_and_arrows
    from dxf_builder_lib.marine.marine_primitives import point_in_polygon

    # 1) Create a 3-station hull where S0 has extra bottom vertices vs S1 (same Y(x) curve <=0.2mm), S2 differs by 40mm
    spec, _ = _make_v2_spec_and_loft()
    curves = {
        0: [(0.0, 20.0), (400.0, 20.0), (800.0, 20.0), (1550.0, 20.0), (2325.0, 20.0), (3200.0, 20.0), (4650.0, 20.0), (5400.0, 900.0), (5800.0, 4800.0)],
        1: [(0.0, 20.0), (1550.0, 20.1), (4650.0, 20.0), (5350.0, 900.0), (6050.0, 4800.0)],
        2: [(0.0, 80.0), (2325.0, 60.0), (4650.0, 20.0), (5250.0, 900.0), (5650.0, 4800.0)],
    }
    loft = HullStationLoft.from_station_curves(curves, pitch_mm=500.0)
    fcfg = spec["fullship_config"]
    fcfg["regimes"] = [
        {
            "regime_id": "CARGO",
            "station_start": 0,
            "station_end": 2,
            "floor_mode": "MAX_FLAT_OR_HULL_PLUS_H",
            "floor_height_mm": 500.0,
            "girder_x_mm": [0.0, 775.0, 1550.0, 2325.0, 3100.0, 3875.0],
            "inner_wall_x_mm": 4650.0,
            "deck_beam_depth_mm": 180.0,
            "deck_plate_thk_mm": 12.0,
            "side_depth_mm": 180.0,
            "thk_tag": "s8",
            "thk_mm": 8.0,
        }
    ]
    fcfg["bulkheads"] = [{"code": "BH_S1", "station_index": 1, "deck_plate_offset_mm": 12.0, "mirror_full_breadth": True, "thk_tag": "s8"}]
    fcfg["layout"] = {"frame_cols": 3, "frame_cell_w": 9200.0, "frame_cell_h": 8600.0, "dim_stations": [0, 1, 2]}
    spec["plate_extraction"] = {"arrow_outside_contour": False}
    fcfg["part_labeling"] = {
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

    res = build_fullship_1to1(spec, loft, out_dir=tmp_path, run_id="TEST_OUT_LDR")
    smap = json.loads(res["source_map_path"].read_text(encoding="utf-8"))
    doc = ezdxf.readfile(res["dxf_path"])

    by_code = {r["part_code"]: r for r in smap["suon_parts"]}
    # S0 bay 1 (extra vertices) and S1 bay 1 must cluster together as shared DN; S2 bay 1 (rising +60mm) stays unique
    assert by_code["FR_000-DN-1"]["drawing_label"] == "DN"
    assert by_code["FR_001-DN-1"]["drawing_label"] == "DN"
    assert by_code["FR_000-DN-1"]["shape_group_id"] == by_code["FR_001-DN-1"]["shape_group_id"]
    assert by_code["FR_002-DN-1"]["shape_group_id"] == "UNIQUE"
    assert by_code["FR_002-DN-1"]["drawing_label"] == "2.DN1"

    # OUTSIDE_WITH_LEADER puts SM1 text outside SM1 contour with leader LINE on chu, while L-arrow stays strictly inside
    sm1_rec = by_code["SM1"]
    assert sm1_rec["label_placement_mode"] == "OUTSIDE_WITH_LEADER"
    assert sm1_rec["leader_handle"]
    sm1_poly = [(float(p[0]), float(p[1])) for p in doc.entitydb.get(sm1_rec["handle"]).get_points("xy")]
    sm1_txt = doc.entitydb.get(sm1_rec["label_handle"])
    sm1_ap = sm1_txt.dxf.align_point
    assert not point_in_polygon((float(sm1_ap.x), float(sm1_ap.y)), sm1_poly)
    assert sm1_rec["marking_face"] == "TOP_FACE"
    assert sm1_rec["arrow_host_part"] == "SM1"
    sm1_arr = doc.entitydb.get(sm1_rec["arrow_handle"])
    assert all(point_in_polygon((float(p[0]), float(p[1])), sm1_poly) for p in sm1_arr.get_points("xy"))

    # Detached magenta title in right margin + independent audit pass
    magenta_titles = [e.dxf.text for e in doc.modelspace().query("TEXT") if int(e.dxf.get("color", 0)) == 6]
    assert "SM1-1250" in magenta_titles
    assert "SD 0 - 0" in magenta_titles
    audit = audit_cnc_labels_and_arrows(res["dxf_path"], res["source_map_path"], spec, run_id="TEST_OUT_LDR")
    assert audit["status"] == "PASS", audit

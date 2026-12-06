"""Additive security & immutability unit tests (SEC-NATIVE-EXIT & SEC-PATH-ALIAS)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from dxf_builder_lib.marine import cad_production_gates as cpg
from dxf_builder_lib.marine.cad_production_gates import (
    _receipt_input_immutable,
    _receipt_native_execution_ok,
    assert_no_source_path_alias,
    compute_geometry_fingerprint,
    create_clean_cad_doc,
    load_profile,
    reconcile_native_dxf_docs,
    run_universal_cad_gates,
)


def test_receipt_input_immutable_contract() -> None:
    ok = {
        "primary_dwg_sha256_before": "a" * 64,
        "primary_dwg_sha256_after": "a" * 64,
        "input_sha256": "a" * 64,
        "input_sha256_after": "a" * 64,
        "read_only_mask_used": False,
        "input_immutable": True,
        "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED",
        "exit_code": 0,
        "output_sha256": "d" * 64,
    }
    mutated_disp = {**ok, "input_sha256_after": "b" * 64, "input_immutable": False, "input_mutation_status": "INPUT_MUTATED"}
    mutated_prim = {**ok, "primary_dwg_sha256_after": "c" * 64}
    masked = {**ok, "read_only_mask_used": True}
    nonzero_rc = {**ok, "exit_code": 1}
    no_out = {**ok, "output_sha256": None}
    assert _receipt_input_immutable(ok) is True
    assert _receipt_native_execution_ok(ok) is True
    assert _receipt_input_immutable(mutated_disp) is False
    assert _receipt_input_immutable(mutated_prim) is False
    assert _receipt_input_immutable(masked) is False
    assert _receipt_native_execution_ok(nonzero_rc) is False
    assert _receipt_native_execution_ok(no_out) is False
    assert _receipt_input_immutable(None) is False


def test_sec_native_exit_blocks_nonzero_accore_returncode_on_g04_and_g05(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dxf_p = tmp_path / "clean.dxf"
    dwg_p = tmp_path / "clean.dwg"
    fake_accore = tmp_path / "accoreconsole.exe"
    fake_accore.write_bytes(b"MZ")
    doc = create_clean_cad_doc()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 100), (0, 100)], close=True, dxfattribs={"layer": "0", "color": 4})
    doc.saveas(dxf_p)
    dwg_p.write_bytes(b"AC1032_DUMMY_DWG")

    def _fake_runner(accore_exe, source_dwg, disposable_dwg, script_path, script_lines, output_dxf, ac_bin, ac_env):
        # Write valid-looking DXFs & log output, but simulate non-zero exit code!
        rt_doc = create_clean_cad_doc()
        rt_msp = rt_doc.modelspace()
        if "_.DIMLINEAR" in script_lines:
            d = rt_msp.add_linear_dim(base=(500.0, -44600.0), p1=(0.0, -45000.0), p2=(1000.0, -45000.0), dimstyle="1-50", dxfattribs={"layer": "Dim"})
            d.render()
        rt_doc.saveas(output_dxf)
        sha_in = cpg.sha256_file(source_dwg)
        receipt = {
            "accore_exe": str(accore_exe),
            "autocad_version": "AutoCAD 2027",
            "disposable_input_dwg": str(disposable_dwg),
            "primary_dwg_sha256_before": sha_in,
            "primary_dwg_sha256_after": sha_in,
            "input_sha256": sha_in,
            "input_sha256_after": sha_in,
            "read_only_mask_used": False,
            "input_immutable": True,
            "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED",
            "command_script": list(script_lines),
            "output_dxf": str(output_dxf),
            "output_sha256": cpg.sha256_file(output_dxf),
            "exit_code": 2,
        }
        proc = subprocess.CompletedProcess(args=["accoreconsole.exe"], returncode=2, stdout="", stderr="")
        return proc, receipt, "Total errors found 0 fixed 0"

    monkeypatch.setattr(cpg, "_run_accore_immutable_dwg", _fake_runner)
    rep = run_universal_cad_gates(
        dxf_path=dxf_p,
        dwg_path=dwg_p,
        profile="GENERIC_MARINE_2D",
        claimed_status="PARTIAL",
        skip_autocad=False,
        accore_exe=fake_accore,
        scratch_dir=tmp_path / "scratch",
    )
    assert rep["gates"]["G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE"]["status"] == "FAIL"
    assert rep["gates"]["G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8"]["status"] == "FAIL"
    assert rep["overall_pass"] is False


def test_sec_path_alias_rejects_alias_targets_and_overlapping_write_dirs(tmp_path: Path) -> None:
    src = tmp_path / "immutable_source.dxf"
    src.write_bytes(b"SRC")

    # Direct & relative (..) alias
    with pytest.raises(ValueError, match="SOURCE_PATH_ALIAS_FORBIDDEN"):
        assert_no_source_path_alias([src], write_targets=[tmp_path / "sub" / ".." / "immutable_source.dxf"])

    # Writable directory overlapping source parent
    with pytest.raises(ValueError, match="SOURCE_PATH_ALIAS_FORBIDDEN"):
        assert_no_source_path_alias([src], write_dirs=[tmp_path])

    # Clean separate output directory passes
    out_dir = tmp_path / "clean_out"
    assert_no_source_path_alias([src], write_targets=[out_dir / "candidate.dxf"], write_dirs=[out_dir])


def test_sec05_load_profile_rejects_external_and_traversal_paths(tmp_path: Path) -> None:
    evil = tmp_path / "evil_profile.json"
    evil.write_text('{"profile_id": "EVIL", "forbidden_dimstyle_prefixes": []}', encoding="utf-8")

    with pytest.raises(ValueError, match="UNTRUSTED_PROFILE_PATH_FORBIDDEN"):
        load_profile(evil)
    with pytest.raises(ValueError, match="UNTRUSTED_PROFILE_PATH_FORBIDDEN"):
        load_profile("../generic_marine_2d.json")
    assert load_profile("GENERIC_MARINE_2D")["profile_id"] == "GENERIC_MARINE_2D"


def test_sec08_assert_no_source_path_alias_blocks_higher_ancestor_write_dirs(tmp_path: Path) -> None:
    nested_dir = tmp_path / "level1" / "level2"
    nested_dir.mkdir(parents=True)
    src = nested_dir / "immutable_source.dxf"
    src.write_bytes(b"SRC")

    # Root ancestor tmp_path contains nested_dir/immutable_source.dxf -> must raise SOURCE_PATH_ALIAS_FORBIDDEN!
    with pytest.raises(ValueError, match="SOURCE_PATH_ALIAS_FORBIDDEN"):
        assert_no_source_path_alias([src], write_dirs=[tmp_path])

    sibling_out = tmp_path / "clean_sibling"
    assert_no_source_path_alias([src], write_dirs=[sibling_out])


def test_int03_reconcile_native_dxf_docs_and_receipt_enforcement() -> None:
    cand_doc = create_clean_cad_doc(layers=[("SUON", 7, "CONTINUOUS")])
    cand_doc.modelspace().add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0)], close=True, dxfattribs={"layer": "SUON"})
    rt_doc = create_clean_cad_doc(layers=[("SUON", 7, "CONTINUOUS")])
    rt_doc.modelspace().add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0)], close=True, dxfattribs={"layer": "SUON"})
    live_doc = create_clean_cad_doc(layers=[("SUON", 7, "CONTINUOUS"), ("Dim", 1, "CONTINUOUS")])
    live_doc.modelspace().add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0)], close=True, dxfattribs={"layer": "SUON"})
    live_doc.modelspace().add_linear_dim(base=(50.0, -20.0), p1=(0.0, 0.0), p2=(100.0, 0.0), dimstyle="1-50", dxfattribs={"layer": "Dim"}).render()

    rec_g05 = reconcile_native_dxf_docs(
        cand_doc, rt_doc, fab_layers={"SUON"}, expected_dim_delta=0,
        source_dxf_sha256="s" * 64, dwg_input_sha256="a" * 64, output_dxf_sha256="b" * 64,
    )
    assert rec_g05["status"] == "VERIFIED"
    rec_g04 = reconcile_native_dxf_docs(
        rt_doc, live_doc, fab_layers={"SUON"}, expected_dim_delta=1,
        source_dxf_sha256="s" * 64, dwg_input_sha256="a" * 64, output_dxf_sha256="c" * 64,
        peer_audit_output_sha256="b" * 64, require_distinct_from_audit=True,
    )
    assert rec_g04["status"] == "VERIFIED"

    # Mutated contour fails reconciliation and _receipt_native_execution_ok(require_reconciliation=True)
    bad_doc = create_clean_cad_doc(layers=[("SUON", 7, "CONTINUOUS")])
    rec_bad = reconcile_native_dxf_docs(
        cand_doc, bad_doc, fab_layers={"SUON"}, expected_dim_delta=0,
        source_dxf_sha256="s" * 64, dwg_input_sha256="a" * 64, output_dxf_sha256="b" * 64,
    )
    assert rec_bad["status"] == "FAILED"
    base_receipt = {
        "primary_dwg_sha256_before": "a" * 64,
        "primary_dwg_sha256_after": "a" * 64,
        "input_sha256": "a" * 64,
        "input_sha256_after": "a" * 64,
        "read_only_mask_used": False,
        "input_immutable": True,
        "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED",
        "exit_code": 0,
        "output_sha256": "b" * 64,
    }
    assert _receipt_native_execution_ok(base_receipt, require_reconciliation=True) is False
    assert _receipt_native_execution_ok({**base_receipt, "reconciliation": rec_bad}, require_reconciliation=True) is False
    assert _receipt_native_execution_ok({**base_receipt, "reconciliation": rec_g05}, require_reconciliation=True, expect_live_dim_delta=0) is True


def test_sec_p1_4_fingerprint_and_reconciliation_reject_flipped_bulge_or_reordered_vertices() -> None:
    def _doc_with_pts(pts):
        d = create_clean_cad_doc(layers=[("SUON", 7, "CONTINUOUS")])
        e = d.modelspace().add_lwpolyline(pts, close=True, dxfattribs={"layer": "SUON"})
        return d, e

    d_ref, e_ref = _doc_with_pts([(0.0, 0.0, 0.0, 0.0, 0.25), (100.0, 0.0, 0.0, 0.0, 0.0), (100.0, 80.0, 0.0, 0.0, 0.0), (0.0, 80.0, 0.0, 0.0, 0.0)])
    d_cyc, e_cyc = _doc_with_pts([(100.0, 0.0, 0.0, 0.0, 0.0), (100.0, 80.0, 0.0, 0.0, 0.0), (0.0, 80.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0, 0.25)])
    d_flip, e_flip = _doc_with_pts([(0.0, 0.0, 0.0, 0.0, -0.25), (100.0, 0.0, 0.0, 0.0, 0.0), (100.0, 80.0, 0.0, 0.0, 0.0), (0.0, 80.0, 0.0, 0.0, 0.0)])
    d_rev, e_rev = _doc_with_pts([(0.0, 0.0, 0.0, 0.0, 0.25), (0.0, 80.0, 0.0, 0.0, 0.0), (100.0, 80.0, 0.0, 0.0, 0.0), (100.0, 0.0, 0.0, 0.0, 0.0)])

    assert compute_geometry_fingerprint(e_ref) == compute_geometry_fingerprint(e_cyc)
    assert compute_geometry_fingerprint(e_ref) != compute_geometry_fingerprint(e_flip)
    assert compute_geometry_fingerprint(e_ref) != compute_geometry_fingerprint(e_rev)

    rec_flip = reconcile_native_dxf_docs(
        d_ref, d_flip, fab_layers={"SUON"}, expected_dim_delta=0,
        source_dxf_sha256="s" * 64, dwg_input_sha256="a" * 64, output_dxf_sha256="b" * 64,
    )
    assert rec_flip["status"] == "FAILED"
    assert rec_flip["ordered_signed_bulge_verified"] is False

    rec_rev = reconcile_native_dxf_docs(
        d_ref, d_rev, fab_layers={"SUON"}, expected_dim_delta=0,
        source_dxf_sha256="s" * 64, dwg_input_sha256="a" * 64, output_dxf_sha256="b" * 64,
    )
    assert rec_rev["status"] == "FAILED"
    assert rec_rev["ordered_signed_bulge_verified"] is False

    bad_rec = {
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
            "ordered_signed_bulge_verified": False,
            "dwg_input_sha256": "a" * 64,
            "output_dxf_sha256": "b" * 64,
            "source_dxf_sha256": "s" * 64,
            "dim_delta": 0,
            "distinct_from_audit_dxf": True,
        },
    }
    assert _receipt_native_execution_ok(bad_rec, require_reconciliation=True) is False

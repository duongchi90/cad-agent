"""DXF Builder & 3-Tier Zero-Defect CAD Verification exports (lazy CLI-safe)."""
from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "DEFAULT_DIMSTYLE_150_ATTRS",
    "DEFAULT_LAYER_SPECS",
    "DEFAULT_THK_COLORS",
    "FORBIDDEN_DSTYLE_GCODES",
    "HullStationLoft",
    "PreflightRecord",
    "SheetZonePacker",
    "add_uniform_linear_dim",
    "assert_no_source_path_alias",
    "build_bilge_bracket_contour",
    "build_fullship_1to1",
    "build_technical_pilot",
    "carve_concave_arc_notches",
    "check_design_inventory_coverage",
    "check_dwg_lock_or_fail",
    "classify_spec_gaps",
    "compute_geometry_fingerprint",
    "concave_arc_bulge",
    "create_clean_cad_doc",
    "extract_dstyle_overrides",
    "interp_x_at_y",
    "interp_y_at_x",
    "load_and_validate_vessel_spec",
    "load_profile",
    "merge_gate_reports",
    "offset_polyline_inward",
    "place_outer_margin_anchor",
    "point_in_polygon",
    "render_pilot_zoom_pngs",
    "run_artifact_coherence_gate",
    "run_cross_zone_3d_consistency_gate",
    "run_engineering_gates",
    "run_intake_manifest",
    "run_preflight_audit",
    "run_universal_cad_gates",
    "run_vessel_pipeline",
    "sample_entity_chain_2d",
    "sample_lwpolyline_bulge_safe",
    "save_and_audit_dwg_autocad",
    "scan_design_inventory",
    "segment_hits_polygon",
    "split_polyline_at_elevations",
    "split_span_excluding_intervals",
    "verify_concave_notches",
]

_MARINE_PRIMITIVE_EXPORTS = {
    "build_bilge_bracket_contour",
    "carve_concave_arc_notches",
    "concave_arc_bulge",
    "interp_x_at_y",
    "interp_y_at_x",
    "offset_polyline_inward",
    "place_outer_margin_anchor",
    "point_in_polygon",
    "sample_entity_chain_2d",
    "segment_hits_polygon",
    "split_polyline_at_elevations",
    "split_span_excluding_intervals",
}
_VESSEL_SPEC_EXPORTS = {"classify_spec_gaps", "load_and_validate_vessel_spec"}
_PREFLIGHT_EXPORTS = {"PreflightRecord", "run_preflight_audit"}
_DESIGN_INVENTORY_EXPORTS = {
    "check_design_inventory_coverage",
    "run_intake_manifest",
    "scan_design_inventory",
}
_PILOT_EXPORTS = {"build_technical_pilot", "check_dwg_lock_or_fail", "render_pilot_zoom_pngs"}
_ENGINEERING_GATE_EXPORTS = {
    "merge_gate_reports",
    "run_artifact_coherence_gate",
    "run_cross_zone_3d_consistency_gate",
    "run_engineering_gates",
}
_HULL_LOFT_EXPORTS = {"HullStationLoft"}
_FULLSHIP_EXPORTS = {"SheetZonePacker", "build_fullship_1to1"}
_RUNNER_EXPORTS = {"run_vessel_pipeline"}


def __getattr__(name: str) -> Any:
    if name in _RUNNER_EXPORTS:
        mod = import_module(".run_vessel_pipeline", __name__)
        return getattr(mod, name)
    if name in _ENGINEERING_GATE_EXPORTS:
        mod = import_module(".engineering_gates", __name__)
        return getattr(mod, name)
    if name in _HULL_LOFT_EXPORTS:
        mod = import_module(".hull_loft", __name__)
        return getattr(mod, name)
    if name in _FULLSHIP_EXPORTS:
        mod = import_module(".fullship_builder", __name__)
        return getattr(mod, name)
    if name in _MARINE_PRIMITIVE_EXPORTS:
        mod = import_module(".marine_primitives", __name__)
        return getattr(mod, name)
    if name in _DESIGN_INVENTORY_EXPORTS:
        mod = import_module(".design_inventory", __name__)
        return getattr(mod, name)
    if name in _VESSEL_SPEC_EXPORTS:
        mod = import_module(".vessel_spec", __name__)
        return getattr(mod, name)
    if name in _PREFLIGHT_EXPORTS:
        mod = import_module(".preflight_audit", __name__)
        return getattr(mod, name)
    if name in _PILOT_EXPORTS:
        mod = import_module(".pilot_harness", __name__)
        return getattr(mod, name)
    if name in __all__:
        mod = import_module(".cad_production_gates", __name__)
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

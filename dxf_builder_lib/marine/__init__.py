"""DXF Builder & 3-Tier Zero-Defect CAD Verification exports (lazy CLI-safe)."""
from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "DEFAULT_DIMSTYLE_150_ATTRS",
    "DEFAULT_LAYER_SPECS",
    "DEFAULT_THK_COLORS",
    "FORBIDDEN_DSTYLE_GCODES",
    "PreflightRecord",
    "add_uniform_linear_dim",
    "build_bilge_bracket_contour",
    "build_technical_pilot",
    "carve_concave_arc_notches",
    "check_dwg_lock_or_fail",
    "compute_geometry_fingerprint",
    "concave_arc_bulge",
    "create_clean_cad_doc",
    "extract_dstyle_overrides",
    "interp_x_at_y",
    "interp_y_at_x",
    "load_and_validate_vessel_spec",
    "load_profile",
    "offset_polyline_inward",
    "place_outer_margin_anchor",
    "point_in_polygon",
    "render_pilot_zoom_pngs",
    "run_preflight_audit",
    "run_universal_cad_gates",
    "sample_entity_chain_2d",
    "sample_lwpolyline_bulge_safe",
    "save_and_audit_dwg_autocad",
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
_VESSEL_SPEC_EXPORTS = {"load_and_validate_vessel_spec"}
_PREFLIGHT_EXPORTS = {"PreflightRecord", "run_preflight_audit"}
_PILOT_EXPORTS = {"build_technical_pilot", "check_dwg_lock_or_fail", "render_pilot_zoom_pngs"}


def __getattr__(name: str) -> Any:
    if name in _MARINE_PRIMITIVE_EXPORTS:
        mod = import_module(".marine_primitives", __name__)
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

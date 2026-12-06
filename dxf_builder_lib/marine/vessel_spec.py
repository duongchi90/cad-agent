"""Versioned VESSEL_SPEC v1 loader and validator.

Provides a single deterministic vessel configuration contract consumed by Gate 0
preflight, technical pilot harness, full-ship expansion, and verification gates.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

from .cad_production_gates import load_profile

SCHEMA_VERSION_V1 = "1.0.0"
SCHEMA_VERSION_V2 = "2.0.0"
SUPPORTED_SCHEMA_VERSIONS = (SCHEMA_VERSION_V1, SCHEMA_VERSION_V2)
SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "vessel_spec.v1.schema.json"
SCHEMA_PATH_V2 = Path(__file__).resolve().parent / "schemas" / "vessel_spec.v2.schema.json"

VALID_SOURCES = (
    "ENGINEER_DRAWING",
    "WORK_DOC",
    "HUMAN_TAUGHT",
    "REFERENCE_BOOK",
    "AI_INFERRED",
)
VALID_CONFIDENCES = ("VERIFIED", "ANSWER_GUIDED", "UNVERIFIED")
VALID_EXECUTION_MODES = ("BLIND_BENCHMARK", "PRODUCTION_WITH_REF")
VALID_GAP_CLASSES = ("BLOCKING_GAP", "QUARANTINABLE_GAP", "DOCUMENTATION_GAP")
REQUIRED_REVIEW_GOVERNANCE = {
    "MARINE": "NOT_ADMITTED",
    "CNC": "HOLD",
    "HOLDOUT": "SEALED",
    "OUTPUT": "REVIEW_ONLY",
}
SAFE_ZOOM_VIEW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.png$")
SAFE_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_WIN_RESERVED_STEMS = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
V2_REGIME_REQUIRED_KEYS = (
    "regime_id",
    "station_start",
    "station_end",
    "floor_mode",
    "floor_height_mm",
    "girder_x_mm",
    "inner_wall_x_mm",
    "deck_beam_depth_mm",
    "deck_plate_thk_mm",
    "thk_tag",
)
GAP_REGISTRY_REQUIRED_FIELDS = (
    "gap_id",
    "gap_class",
    "blocking_effect",
    "affected_parts",
    "allowed_release_level",
    "required_source",
    "resolution_owner",
)
PROVENANCE_FIELDS = (
    "SOURCE",
    "CONFIDENCE",
    "source_file",
    "source_handle",
    "geometry_fingerprint",
    "material_face",
    "datum_role",
    "qcvn_clause",
    "review_status",
    "open_gap_id",
)

REQUIRED_TOP_KEYS = (
    "schema_version",
    "vessel_id",
    "spec_version",
    "handover_status",
    "governance",
    "station_regimes",
    "material_face_rules",
    "thickness_and_profiles",
    "cutouts_and_strips",
    "plate_extraction",
    "presentation_profile",
    "source_binding",
    "qcvn_matrix",
    "provenance_policy",
    "open_gap_policy",
    "station_edge_cases",
)


def compute_spec_sha256(spec: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hash of a VESSEL_SPEC excluding `_meta`."""
    clean = {k: v for k, v in spec.items() if k != "_meta"}
    payload = json.dumps(clean, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def collect_spec_open_gaps(spec: dict[str, Any]) -> list[str]:
    """Return sorted unique non-empty `open_gap_id` strings across spec sections."""
    gaps: set[str] = set()
    for section in ("source_binding", "qcvn_matrix", "station_edge_cases"):
        entries = spec.get(section) or []
        if not isinstance(entries, list):
            continue
        for item in entries:
            if isinstance(item, dict):
                gid = str(item.get("open_gap_id") or "").strip()
                if gid:
                    gaps.add(gid)
    return sorted(gaps)


def classify_spec_gaps(spec: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Group declared gaps into BLOCKING_GAP, QUARANTINABLE_GAP, and DOCUMENTATION_GAP."""
    buckets: dict[str, list[dict[str, Any]]] = {cls: [] for cls in VALID_GAP_CLASSES}
    reg_by_id: dict[str, dict[str, Any]] = {}
    for g in spec.get("gap_registry") or []:
        if isinstance(g, dict) and g.get("gap_id"):
            gclass = str(g.get("gap_class", "QUARANTINABLE_GAP")).strip().upper()
            if gclass not in VALID_GAP_CLASSES:
                raise ValueError(f"Invalid gap_class {gclass!r} for gap_id={g.get('gap_id')!r}")
            entry = dict(g)
            entry["gap_class"] = gclass
            reg_by_id[str(g["gap_id"]).strip()] = entry
            buckets[gclass].append(entry)

    for section in ("source_binding", "qcvn_matrix", "station_edge_cases"):
        entries = spec.get(section) or []
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("open_gap_id") or "").strip()
            if not gid or gid in reg_by_id:
                continue
            gclass = str(item.get("gap_class") or "QUARANTINABLE_GAP").strip().upper()
            if gclass not in VALID_GAP_CLASSES:
                raise ValueError(f"Invalid gap_class {gclass!r} on {section} item gap_id={gid!r}")
            entry = {
                "gap_id": gid,
                "gap_class": gclass,
                "blocking_effect": "BLOCKS_COMPLETE" if gclass == "BLOCKING_GAP" else "ISOLATED_ON_WITNESS",
                "affected_parts": [str(item.get("datum_role") or item.get("clause") or section)],
                "allowed_release_level": "NONE" if gclass == "BLOCKING_GAP" else "LEVEL_B_REVIEW",
                "required_source": str(item.get("source_file") or "ENGINEER_APPROVAL"),
                "resolution_owner": "NAVAL_ARCHITECT",
            }
            reg_by_id[gid] = entry
            buckets[gclass].append(entry)
    return buckets


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def validate_safe_zoom_view_name(raw_name: Any) -> str:
    """Validate that a zoom view PNG filename is single-segment and cannot escape out_dir."""
    if not isinstance(raw_name, str):
        raise ValueError(f"UNSAFE_ZOOM_VIEW_NAME: {raw_name!r}")
    name = raw_name.strip()
    if (
        not name
        or name != raw_name
        or ".." in name
        or any(sep in name for sep in ("/", "\\", ":"))
        or any(ord(ch) < 32 for ch in name)
        or not SAFE_ZOOM_VIEW_NAME_RE.fullmatch(name)
    ):
        raise ValueError(f"UNSAFE_ZOOM_VIEW_NAME: {raw_name!r}")
    stem = name.rsplit(".", 1)[0].split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_STEMS:
        raise ValueError(f"UNSAFE_ZOOM_VIEW_NAME: {raw_name!r}")
    return name


def load_and_validate_vessel_spec(path_or_dict: Path | str | dict[str, Any]) -> dict[str, Any]:
    """Load and strictly validate a VESSEL_SPEC v1 payload, returning a normalized copy with `_meta.spec_sha256`."""
    if isinstance(path_or_dict, (str, Path)):
        raw_text = Path(path_or_dict).read_text(encoding="utf-8")
        data = json.loads(raw_text)
    elif isinstance(path_or_dict, dict):
        data = copy.deepcopy(path_or_dict)
    else:
        raise TypeError(f"Expected Path, str, or dict for VESSEL_SPEC, got {type(path_or_dict).__name__}")

    if not isinstance(data, dict):
        raise ValueError("VESSEL_SPEC root must be a JSON object")

    missing_keys = [k for k in REQUIRED_TOP_KEYS if k not in data]
    if missing_keys:
        raise ValueError(f"VESSEL_SPEC missing required keys: {missing_keys}")

    if data.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(
            f"Unsupported VESSEL_SPEC schema_version {data.get('schema_version')!r}; expected one of {SUPPORTED_SCHEMA_VERSIONS!r}"
        )

    if data.get("schema_version") == SCHEMA_VERSION_V2:
        fcfg = data.get("fullship_config")
        if not isinstance(fcfg, dict):
            raise ValueError("VESSEL_SPEC v2 requires fullship_config object")
        req_fcfg = ("pitch_mm", "cl_x", "regimes", "longitudinal_girders", "side_stringers", "bulkheads")
        miss_fcfg = [k for k in req_fcfg if k not in fcfg]
        if miss_fcfg:
            raise ValueError(f"VESSEL_SPEC v2 fullship_config missing required keys: {miss_fcfg}")
        if not _is_num(fcfg["pitch_mm"]) or float(fcfg["pitch_mm"]) <= 0.0:
            raise ValueError("VESSEL_SPEC v2 fullship_config.pitch_mm must be finite > 0")
        if not _is_num(fcfg["cl_x"]):
            raise ValueError("VESSEL_SPEC v2 fullship_config.cl_x must be finite numeric")
        if not isinstance(fcfg["regimes"], list) or len(fcfg["regimes"]) == 0:
            raise ValueError("VESSEL_SPEC v2 fullship_config.regimes must be a non-empty list")
        for r_idx, reg in enumerate(fcfg["regimes"]):
            if not isinstance(reg, dict):
                raise ValueError(f"VESSEL_SPEC v2 fullship_config.regimes[{r_idx}] must be an object")
            miss_r = [rk for rk in V2_REGIME_REQUIRED_KEYS if rk not in reg]
            if miss_r:
                raise ValueError(f"VESSEL_SPEC v2 regimes[{r_idx}] missing required keys: {miss_r}")
            for str_k in ("regime_id", "floor_mode", "thk_tag"):
                if not isinstance(reg[str_k], str) or not reg[str_k].strip():
                    raise ValueError(f"VESSEL_SPEC v2 regimes[{r_idx}].{str_k} must be non-empty string")
            if not _is_int(reg["station_start"]) or not _is_int(reg["station_end"]) or reg["station_start"] > reg["station_end"]:
                raise ValueError(f"VESSEL_SPEC v2 regimes[{r_idx}] invalid station_start/station_end")
            for num_k in ("floor_height_mm", "inner_wall_x_mm", "deck_beam_depth_mm", "deck_plate_thk_mm"):
                if not _is_num(reg[num_k]):
                    raise ValueError(f"VESSEL_SPEC v2 regimes[{r_idx}].{num_k} must be numeric")
            if not isinstance(reg["girder_x_mm"], list) or not all(_is_num(gx) for gx in reg["girder_x_mm"]):
                raise ValueError(f"VESSEL_SPEC v2 regimes[{r_idx}].girder_x_mm must be numeric list")
            if "side_split_offset_above_floor_mm" in reg and reg["side_split_offset_above_floor_mm"] is not None:
                sv = reg["side_split_offset_above_floor_mm"]
                if not _is_num(sv) or float(sv) <= 0.0:
                    raise ValueError(
                        f"VESSEL_SPEC v2 regimes[{r_idx}].side_split_offset_above_floor_mm must be finite > 0"
                    )
        for obj_list_k in ("longitudinal_girders", "side_stringers", "bulkheads"):
            if not isinstance(fcfg[obj_list_k], list) or not all(isinstance(it, dict) for it in fcfg[obj_list_k]):
                raise ValueError(f"VESSEL_SPEC v2 fullship_config.{obj_list_k} must be a list of objects")
        for opt_obj_list_k in ("datum_longitudinal_members", "witness_items"):
            if opt_obj_list_k in fcfg and (not isinstance(fcfg[opt_obj_list_k], list) or not all(isinstance(it, dict) for it in fcfg[opt_obj_list_k])):
                raise ValueError(f"VESSEL_SPEC v2 fullship_config.{opt_obj_list_k} must be a list of objects")
        if "part_labeling" in fcfg:
            pl_cfg = fcfg["part_labeling"]
            if not isinstance(pl_cfg, dict):
                raise ValueError("VESSEL_SPEC v2 fullship_config.part_labeling must be an object")
            if "enabled" in pl_cfg and not isinstance(pl_cfg["enabled"], bool):
                raise ValueError("VESSEL_SPEC v2 fullship_config.part_labeling.enabled must be bool")
            if "shared_dn_label" in pl_cfg:
                sdl = pl_cfg["shared_dn_label"]
                if not isinstance(sdl, str) or not sdl.strip() or len(sdl.strip()) > 24:
                    raise ValueError("VESSEL_SPEC v2 fullship_config.part_labeling.shared_dn_label must be non-empty string (<=24 chars)")
            for pl_nk in (
                "dn_match_tol_mm",
                "preferred_height_mm",
                "min_height_mm",
                "bulkhead_height_mm",
                "strip_cd_height_mm",
                "strip_sm_height_mm",
                "edge_clearance_mm",
            ):
                if pl_nk in pl_cfg and (not _is_num(pl_cfg[pl_nk]) or float(pl_cfg[pl_nk]) <= 0.0):
                    raise ValueError(f"VESSEL_SPEC v2 fullship_config.part_labeling.{pl_nk} must be finite > 0")
        if "pilot_stations" in fcfg and (not isinstance(fcfg["pilot_stations"], list) or not all(_is_int(s) for s in fcfg["pilot_stations"])):
            raise ValueError("VESSEL_SPEC v2 fullship_config.pilot_stations must be an integer list")
        if "source_witness_layers" in fcfg and (not isinstance(fcfg["source_witness_layers"], list) or not all(isinstance(s, str) and s.strip() for s in fcfg["source_witness_layers"])):
            raise ValueError("VESSEL_SPEC v2 fullship_config.source_witness_layers must be a list of non-empty strings")
        if "layout" in fcfg and not isinstance(fcfg["layout"], dict):
            raise ValueError("VESSEL_SPEC v2 fullship_config.layout must be an object")
        if "zoom_views" in fcfg:
            zvs = fcfg["zoom_views"]
            if not isinstance(zvs, list):
                raise ValueError("VESSEL_SPEC v2 fullship_config.zoom_views must be a list")
            for z_idx, zv in enumerate(zvs):
                if not isinstance(zv, dict):
                    raise ValueError(f"VESSEL_SPEC v2 zoom_views[{z_idx}] must be an object")
                validate_safe_zoom_view_name(zv.get("name"))
                if not isinstance(zv.get("title"), str) or not zv["title"].strip():
                    raise ValueError(f"VESSEL_SPEC v2 zoom_views[{z_idx}].title must be non-empty string")
                if not isinstance(zv.get("stations"), list) or not zv["stations"] or not all(_is_int(s) for s in zv["stations"]):
                    raise ValueError(f"VESSEL_SPEC v2 zoom_views[{z_idx}].stations must be a non-empty integer list")

    if not str(data.get("vessel_id", "")).strip():
        raise ValueError("VESSEL_SPEC vessel_id must be non-empty")
    if not str(data.get("spec_version", "")).strip():
        raise ValueError("VESSEL_SPEC spec_version must be non-empty")

    gov = data["governance"]
    if not isinstance(gov, dict):
        raise ValueError("GOVERNANCE_POLICY_VIOLATION: governance must be an object")
    for gk, req_val in REQUIRED_REVIEW_GOVERNANCE.items():
        actual_val = str(gov.get(gk, "")).strip().upper()
        if actual_val != req_val:
            raise ValueError(f"GOVERNANCE_POLICY_VIOLATION: governance.{gk} must be {req_val!r}, got {gov.get(gk)!r}")
    if "NO_AUTO_MERGE" in gov and gov["NO_AUTO_MERGE"] not in (True, "YES", "yes", "true", "TRUE"):
        raise ValueError(f"GOVERNANCE_POLICY_VIOLATION: governance.NO_AUTO_MERGE cannot be {gov['NO_AUTO_MERGE']!r}")

    if not isinstance(data["station_regimes"], list) or len(data["station_regimes"]) == 0:
        raise ValueError("VESSEL_SPEC station_regimes must be a non-empty list")

    mf = data["material_face_rules"]
    if not isinstance(mf, dict) or "deck_plate_thickness_dir" not in mf or "dim_on_actual_geometry" not in mf:
        raise ValueError("VESSEL_SPEC material_face_rules missing required fields")

    tp = data["thickness_and_profiles"]
    if not isinstance(tp, dict) or "thk_colors" not in tp or "t_profiles" not in tp:
        raise ValueError("VESSEL_SPEC thickness_and_profiles missing thk_colors/t_profiles")

    cs = data["cutouts_and_strips"]
    if not isinstance(cs, dict) or "notch_radii_mm" not in cs or "shared_station_axis" not in cs:
        raise ValueError("VESSEL_SPEC cutouts_and_strips missing notch_radii_mm/shared_station_axis")

    pe = data["plate_extraction"]
    if not isinstance(pe, dict) or not isinstance(pe.get("arrow_outside_contour"), bool):
        raise ValueError("VESSEL_SPEC plate_extraction.arrow_outside_contour must be bool")

    pp = data["presentation_profile"]
    if not isinstance(pp, dict) or not isinstance(pp.get("profile_id"), str) or not pp["profile_id"].strip():
        raise ValueError("VESSEL_SPEC presentation_profile.profile_id is required")
    pid_norm = pp["profile_id"].strip()
    if not SAFE_PROFILE_ID_RE.fullmatch(pid_norm):
        raise ValueError(f"UNTRUSTED_PROFILE_PATH_FORBIDDEN: invalid profile_id {pp['profile_id']!r}")
    # Verify referenced bundled profile JSON exists (no arbitrary path traversal)
    load_profile(pid_norm, allow_external_profile_path=False)

    bindings = data["source_binding"]
    if not isinstance(bindings, list) or len(bindings) == 0:
        raise ValueError("VESSEL_SPEC source_binding must be a non-empty list")
    for idx, rec in enumerate(bindings):
        if not isinstance(rec, dict):
            raise ValueError(f"source_binding[{idx}] must be an object")
        miss_f = [f for f in PROVENANCE_FIELDS if f not in rec]
        if miss_f:
            raise ValueError(f"source_binding[{idx}] missing provenance fields: {miss_f}")
        if rec["SOURCE"] not in VALID_SOURCES:
            raise ValueError(f"source_binding[{idx}] invalid SOURCE={rec['SOURCE']!r}")
        if rec["CONFIDENCE"] not in VALID_CONFIDENCES:
            raise ValueError(f"source_binding[{idx}] invalid CONFIDENCE={rec['CONFIDENCE']!r}")

    prov_pol = data["provenance_policy"]
    if not isinstance(prov_pol, dict) or prov_pol.get("require_source_confidence_tags") is not True:
        raise ValueError("VESSEL_SPEC provenance_policy.require_source_confidence_tags must be True")

    gap_pol = data["open_gap_policy"]
    if not isinstance(gap_pol, dict) or gap_pol.get("forbid_zero_qty_masking_on_fabrication") is not True:
        raise ValueError("VESSEL_SPEC open_gap_policy.forbid_zero_qty_masking_on_fabrication must be True")
    if gap_pol.get("block_complete_when_open_gaps_gt_zero") is not True:
        raise ValueError("VESSEL_SPEC open_gap_policy.block_complete_when_open_gaps_gt_zero must be True")

    handover = str(data.get("handover_status", "")).strip().upper()
    if handover not in ("PARTIAL", "VERIFIED_COMPLETE"):
        raise ValueError(f"VESSEL_SPEC handover_status must be PARTIAL or VERIFIED_COMPLETE, got {handover!r}")

    open_gaps = collect_spec_open_gaps(data)
    if open_gaps and handover in ("COMPLETE", "VERIFIED_COMPLETE"):
        raise ValueError(
            f"VESSEL_SPEC handover_status={handover!r} is forbidden when open_gap_id entries exist: {open_gaps}"
        )

    exec_cfg = data.get("execution_mode_config")
    exec_mode = "BLIND_BENCHMARK"
    if exec_cfg is not None:
        if not isinstance(exec_cfg, dict):
            raise ValueError("VESSEL_SPEC execution_mode_config must be an object")
        exec_mode = str(exec_cfg.get("execution_mode", "")).strip().upper()
        if exec_mode not in VALID_EXECUTION_MODES:
            raise ValueError(f"Invalid execution_mode {exec_mode!r}; expected one of {VALID_EXECUTION_MODES!r}")
        if exec_mode == "BLIND_BENCHMARK":
            if exec_cfg.get("style_reference_policy") != "PRESENTATION_ONLY":
                raise ValueError("BLIND_BENCHMARK requires style_reference_policy == 'PRESENTATION_ONLY'")
            if exec_cfg.get("answer_layer_policy") != "LOCKED_UNTIL_HASH":
                raise ValueError("BLIND_BENCHMARK requires answer_layer_policy == 'LOCKED_UNTIL_HASH'")
            if exec_cfg.get("cross_vessel_geometry_policy") != "FORBIDDEN":
                raise ValueError("BLIND_BENCHMARK requires cross_vessel_geometry_policy == 'FORBIDDEN'")

    gap_reg = data.get("gap_registry")
    if gap_reg is not None:
        if not isinstance(gap_reg, list):
            raise ValueError("VESSEL_SPEC gap_registry must be a list")
        for idx, gr in enumerate(gap_reg):
            if not isinstance(gr, dict):
                raise ValueError(f"gap_registry[{idx}] must be an object")
            miss_g = [k for k in GAP_REGISTRY_REQUIRED_FIELDS if k not in gr]
            if miss_g:
                raise ValueError(f"gap_registry[{idx}] missing required fields: {miss_g}")
            gcls = str(gr["gap_class"]).strip().upper()
            if gcls not in VALID_GAP_CLASSES:
                raise ValueError(f"gap_registry[{idx}] invalid gap_class={gcls!r}")

    gap_buckets = classify_spec_gaps(data)
    spec_sha = compute_spec_sha256(data)
    out = copy.deepcopy(data)
    out["_meta"] = {
        "schema_version": str(data.get("schema_version")),
        "spec_sha256": spec_sha,
        "execution_mode": exec_mode,
        "open_gap_ids": open_gaps,
        "open_gap_count": len(open_gaps),
        "gap_counts_by_class": {k: len(v) for k, v in gap_buckets.items()},
    }
    return out

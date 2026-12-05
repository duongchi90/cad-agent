"""Versioned VESSEL_SPEC v1 loader and validator.

Provides a single deterministic vessel configuration contract consumed by Gate 0
preflight, technical pilot harness, full-ship expansion, and verification gates.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from .cad_production_gates import load_profile

SCHEMA_VERSION_V1 = "1.0.0"
SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "vessel_spec.v1.schema.json"

VALID_SOURCES = (
    "ENGINEER_DRAWING",
    "WORK_DOC",
    "HUMAN_TAUGHT",
    "REFERENCE_BOOK",
    "AI_INFERRED",
)
VALID_CONFIDENCES = ("VERIFIED", "ANSWER_GUIDED", "UNVERIFIED")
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

    if data.get("schema_version") != SCHEMA_VERSION_V1:
        raise ValueError(f"Unsupported VESSEL_SPEC schema_version {data.get('schema_version')!r}; expected {SCHEMA_VERSION_V1!r}")

    if not str(data.get("vessel_id", "")).strip():
        raise ValueError("VESSEL_SPEC vessel_id must be non-empty")
    if not str(data.get("spec_version", "")).strip():
        raise ValueError("VESSEL_SPEC spec_version must be non-empty")

    gov = data["governance"]
    for gk in ("MARINE", "CNC", "HOLDOUT", "OUTPUT"):
        if not isinstance(gov, dict) or not str(gov.get(gk, "")).strip():
            raise ValueError(f"VESSEL_SPEC governance.{gk} is required")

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
    if not isinstance(pp, dict) or not str(pp.get("profile_id", "")).strip():
        raise ValueError("VESSEL_SPEC presentation_profile.profile_id is required")
    # Verify referenced profile JSON exists
    load_profile(str(pp["profile_id"]))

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

    spec_sha = compute_spec_sha256(data)
    out = copy.deepcopy(data)
    out["_meta"] = {
        "schema_version": SCHEMA_VERSION_V1,
        "spec_sha256": spec_sha,
        "open_gap_ids": open_gaps,
        "open_gap_count": len(open_gaps),
    }
    return out

"""Gate 0A/0B — Source Intake Lock & Independent Design Inventory Coverage.

Eliminates omitted-member blind spots before Pilot/Full-Ship expansion:
- `run_intake_manifest`: records source hashes, protection state, and run_id.
- `scan_design_inventory`: scans ONLY design layers (never sealed answer layers)
  to catalog stations, WL/BU datums, CD girders, SM stringers, and witness layers.
- `check_design_inventory_coverage`: diffs scanned design inventory 1-to-1 against
  `VESSEL_SPEC` and blocks if any real design member is omitted from spec.

Contains zero vessel-specific constants or host paths.
"""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any, Sequence

import ezdxf

from .cad_production_gates import assert_no_source_path_alias, sample_lwpolyline_bulge_safe, sha256_file

_CD_PAT = re.compile(r"\bCD\s*(\d+(?:\.\d+)?)\b(.*)$", re.IGNORECASE)
_SM_PAT = re.compile(r"\bSM\s*(\d+(?:\.\d+)?)\b(.*)$", re.IGNORECASE)
_BH_PAT = re.compile(r"\b(?:vach|vách|bulkhead)\b(.*)$", re.IGNORECASE)
_BH_PARTIAL_PAT = re.compile(r"\b(?:lung|lửng|partial|swash)\b", re.IGNORECASE)
_NUM_PAT = re.compile(r"(\d+(?:\.\d+)?)")


def _canon_member(prefix: str, num_str: str) -> str:
    if "." in num_str:
        val = float(num_str)
        if abs(val - round(val)) < 1e-6:
            return f"{prefix}{int(round(val))}"
        return f"{prefix}{num_str}"
    return f"{prefix}{int(num_str)}"


def _extract_tail_value(tail: str) -> float | None:
    nums = _NUM_PAT.findall(tail)
    if not nums:
        return None
    # Pick the last positive numeric value (handles "cd1 ... 775" and "sm0.5-825")
    try:
        return float(nums[-1])
    except ValueError:
        return None


def _atomic_write_text_no_symlink(path: Path, text: str) -> None:
    """Atomically write UTF-8 text rejecting symlink targets or escaping resolved paths."""
    if path.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_TARGET_FORBIDDEN: {path}")
    parent = path.parent
    if parent.exists() and parent.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_DIR_FORBIDDEN: {parent}")
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def run_intake_manifest(
    vessel_id: str,
    source_files: Sequence[Path | str],
    out_dir: Path,
    run_id: str,
    execution_mode: str = "BLIND_BENCHMARK",
    role_assignments: dict[str, str] | None = None,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """Create INTAKE_MANIFEST.json, SOURCE_HASH_MANIFEST.json, and INTAKE_REPORT.md safely."""
    out_path = Path(out_dir)
    if out_path.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_DIR_FORBIDDEN: {out_path}")
    src_paths = [Path(sf) for sf in source_files]
    sidecar_targets = [
        out_path / "SOURCE_HASH_MANIFEST.json",
        out_path / "INTAKE_MANIFEST.json",
        out_path / "INTAKE_REPORT.md",
    ]
    assert_no_source_path_alias(src_paths, write_targets=sidecar_targets, write_dirs=[out_path])
    out_path.mkdir(parents=True, exist_ok=True)

    hashed_files: list[dict[str, Any]] = []
    missing_files: list[str] = []
    duplicate_source_names: list[str] = []
    seen_canon_paths: set[str] = set()
    seen_names: dict[str, str] = {}
    for p in src_paths:
        if p.is_symlink():
            missing_files.append(str(p))
            continue
        if not p.exists() or not p.is_file():
            missing_files.append(str(p))
            continue
        canon_p = os.path.normcase(str(p.resolve()))
        if canon_p in seen_canon_paths:
            continue
        seen_canon_paths.add(canon_p)
        if p.name.lower() in seen_names and p.name not in duplicate_source_names:
            duplicate_source_names.append(p.name)
        seen_names[p.name.lower()] = str(p.resolve())
        st = p.stat()
        os_ro = not bool(st.st_mode & stat.S_IWRITE)
        hashed_files.append({
            "name": p.name,
            "path": str(p),
            "canonical_path": str(p.resolve()),
            "bytes": st.st_size,
            "sha256": sha256_file(p),
            "protection_status": "BASELINE_HASH_CAPTURED_UNVERIFIED",
            "os_read_only_flag": os_ro,
            "immutability_verified": False,
        })

    hash_manifest = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "execution_mode": execution_mode,
        "files": hashed_files,
        "missing_files": missing_files,
        "duplicate_source_names": duplicate_source_names,
    }
    intake_manifest = {
        "run_id": run_id,
        "vessel_id": vessel_id,
        "execution_mode": execution_mode,
        "roles": dict(role_assignments or {
            "BUILDER": "fullship_builder",
            "INDEPENDENT_REVIEWER": "independent_reviewer",
            "NATIVE_CAD_VERIFIER": "accoreconsole",
            "HANDOFF_OWNER": "run_vessel_pipeline",
        }),
        "source_file_count": len(hashed_files),
        "missing_source_count": len(missing_files),
        "duplicate_source_names": duplicate_source_names,
        "sources": hashed_files,
        "notes": list(notes),
    }

    _atomic_write_text_no_symlink(
        out_path / "SOURCE_HASH_MANIFEST.json",
        json.dumps(hash_manifest, indent=2, ensure_ascii=False),
    )
    _atomic_write_text_no_symlink(
        out_path / "INTAKE_MANIFEST.json",
        json.dumps(intake_manifest, indent=2, ensure_ascii=False),
    )

    lines = [
        f"# Source Intake Report — {vessel_id} (`run_id={run_id}`)",
        "",
        f"- Execution Mode: `{execution_mode}`",
        f"- Baseline Source Hashes Captured (immutability verified post-run only): `{len(hashed_files)}` | Missing: `{len(missing_files)}` | Duplicate Basenames: `{len(duplicate_source_names)}`",
        "",
        "| Source File | Bytes | Protection | SHA-256 |",
        "|---|---:|---|---|",
    ]
    for hf in hashed_files:
        lines.append(f"| `{hf['name']}` | {hf['bytes']} | `{hf['protection_status']}` | `{hf['sha256']}` |")
    lines.append("")
    _atomic_write_text_no_symlink(out_path / "INTAKE_REPORT.md", "\n".join(lines))

    ok = len(hashed_files) > 0 and len(missing_files) == 0 and len(duplicate_source_names) == 0
    return {
        "status": "PASS" if ok else "FAIL",
        "run_id": run_id,
        "hashed_source_count": len(hashed_files),
        "missing_files": missing_files,
        "duplicate_source_names": duplicate_source_names,
        "source_hashes": {hf["name"]: hf["sha256"] for hf in hashed_files},
        "source_hashes_by_path": {hf["canonical_path"]: hf["sha256"] for hf in hashed_files},
    }


def scan_design_inventory(
    source_dxf_path: Path | None = None,
    fr_layer_prefix: str = "FR_",
    text_scan_layers: Sequence[str] = ("DOTHI",),
    witness_layer_names: Sequence[str] = (),
    x_window: tuple[float, float] | None = None,
    y_bounds: tuple[float, float] = (-600.0, 6500.0),
    min_fr_pts: int = 8,
    doc: Any | None = None,
    out_path: Path | None = None,
    run_id: str = "",
    forbidden_layers: Sequence[str] = (),
) -> dict[str, Any]:
    """Scan ONLY non-answer design layers to build DESIGN_INVENTORY.json."""
    forb_u = {str(x).strip().upper() for x in forbidden_layers if str(x).strip()}
    for tl in text_scan_layers:
        if str(tl).strip().upper() in forb_u:
            raise ValueError(f"BLIND_ANSWER_LAYER_POLICY_VIOLATION: text_scan_layers includes forbidden layer {tl!r}")
    for wl in witness_layer_names:
        if str(wl).strip().upper() in forb_u:
            raise ValueError(f"BLIND_ANSWER_LAYER_POLICY_VIOLATION: witness_layer_names includes forbidden layer {wl!r}")

    if doc is None:
        if source_dxf_path is None:
            raise ValueError("scan_design_inventory requires doc or source_dxf_path")
        doc = ezdxf.readfile(source_dxf_path)

    msp = doc.modelspace()
    scan_layers_set = set(text_scan_layers)
    witness_set = set(witness_layer_names)

    stations_set: set[int] = set()
    wl_layers: set[str] = set()
    bu_layers: set[str] = set()
    cd_found: dict[str, dict[str, Any]] = {}
    sm_found: dict[str, dict[str, Any]] = {}
    bh_raw_hits: list[tuple[str, str, str, str]] = []
    witness_counts: dict[str, dict[str, int]] = {}
    pref_len = len(fr_layer_prefix)

    for layer in doc.layers:
        ln = str(layer.dxf.name)
        if ln.startswith("WL_"):
            wl_layers.add(ln)
        elif ln.startswith("BU_"):
            bu_layers.add(ln)

    for ent in msp:
        lay = str(ent.dxf.get("layer", ""))
        dt = ent.dxftype()

        if lay.upper() in forb_u:
            continue
        if lay.startswith(fr_layer_prefix) and dt == "LWPOLYLINE":
            suffix = lay[pref_len:]
            if suffix.isdigit():
                pts, _ = sample_lwpolyline_bulge_safe(ent)
                if len(pts) >= min_fr_pts:
                    xs = [float(p[0]) for p in pts]
                    ys = [float(p[1]) for p in pts]
                    in_y = not (max(ys) < y_bounds[0] or min(ys) > y_bounds[1])
                    in_x = True if x_window is None else (min(xs) >= x_window[0] and max(xs) <= x_window[1])
                    if in_x and in_y:
                        stations_set.add(int(suffix))

        if lay in scan_layers_set and dt in ("TEXT", "MTEXT"):
            raw = (ent.dxf.text if dt == "TEXT" else ent.plain_text()).strip()
            if not raw:
                continue
            for m in _CD_PAT.finditer(raw):
                code = _canon_member("CD", m.group(1))
                val = _extract_tail_value(m.group(2))
                rec = cd_found.setdefault(code, {
                    "code": code,
                    "layer": lay,
                    "handles": [],
                    "values_mm": [],
                    "raw_texts": [],
                })
                rec["handles"].append(str(ent.dxf.handle))
                if val is not None and val not in rec["values_mm"]:
                    rec["values_mm"].append(val)
                if raw[:60] not in rec["raw_texts"]:
                    rec["raw_texts"].append(raw[:60])

            for m in _SM_PAT.finditer(raw):
                code = _canon_member("SM", m.group(1))
                val = _extract_tail_value(m.group(2))
                rec = sm_found.setdefault(code, {
                    "code": code,
                    "layer": lay,
                    "handles": [],
                    "values_mm": [],
                    "raw_texts": [],
                })
                rec["handles"].append(str(ent.dxf.handle))
                if val is not None and val not in rec["values_mm"]:
                    rec["values_mm"].append(val)
                if raw[:60] not in rec["raw_texts"]:
                    rec["raw_texts"].append(raw[:60])

            bm = _BH_PAT.search(raw)
            if bm:
                bh_raw_hits.append((lay, str(ent.dxf.handle), bm.group(1), raw[:80]))

        if lay in witness_set:
            wc = witness_counts.setdefault(lay, {"lwpolyline": 0, "line": 0, "text": 0, "other": 0})
            if dt == "LWPOLYLINE":
                wc["lwpolyline"] += 1
            elif dt == "LINE":
                wc["line"] += 1
            elif dt in ("TEXT", "MTEXT"):
                wc["text"] += 1
            else:
                wc["other"] += 1

    bh_found: dict[int, dict[str, Any]] = {}
    for lay, handle, tail, raw_txt in bh_raw_hits:
        kind = "PARTIAL" if _BH_PARTIAL_PAT.search(tail) else "TRANSVERSE"
        for tok in re.findall(r"\d+", tail):
            st_num = int(tok)
            if stations_set and st_num not in stations_set:
                continue
            rec = bh_found.setdefault(st_num, {
                "station": st_num,
                "kind": kind,
                "layer": lay,
                "handles": [],
                "raw_texts": [],
            })
            if kind == "PARTIAL":
                rec["kind"] = "PARTIAL"
            if handle not in rec["handles"]:
                rec["handles"].append(handle)
            if raw_txt not in rec["raw_texts"]:
                rec["raw_texts"].append(raw_txt)

    inventory = {
        "run_id": run_id,
        "source_dxf_name": source_dxf_path.name if source_dxf_path else "",
        "answer_layers_scanned": False,
        "forbidden_layers_enforced": sorted(forb_u),
        "scanned_text_layers": sorted(scan_layers_set),
        "stations": sorted(stations_set),
        "station_count": len(stations_set),
        "wl_layers": sorted(wl_layers),
        "bu_layers": sorted(bu_layers),
        "longitudinal_girders": [cd_found[k] for k in sorted(cd_found.keys())],
        "side_stringers": [sm_found[k] for k in sorted(sm_found.keys())],
        "bulkheads": [bh_found[k] for k in sorted(bh_found.keys())],
        "witness_layers": witness_counts,
    }
    if out_path is not None:
        _atomic_write_text_no_symlink(
            Path(out_path),
            json.dumps(inventory, indent=2, ensure_ascii=False),
        )
    return inventory


def check_design_inventory_coverage(
    inventory: dict[str, Any],
    spec: dict[str, Any],
    out_path: Path | None = None,
    run_id: str = "",
    value_tol_mm: float = 1.0,
) -> dict[str, Any]:
    """Compare discovered DESIGN_INVENTORY against VESSEL_SPEC 1-to-1 with numeric & two-way checks (Gate G00B)."""
    fcfg = spec.get("fullship_config") or {}
    spec_cd = {str(g["code"]).strip().upper(): g for g in (fcfg.get("longitudinal_girders") or []) if g.get("code")}
    spec_datum_cd = {str(g["code"]).strip().upper(): g for g in (fcfg.get("datum_longitudinal_members") or []) if g.get("code")}
    spec_sm = {str(s["code"]).strip().upper(): s for s in (fcfg.get("side_stringers") or []) if s.get("code")}
    all_spec_cd = set(spec_cd.keys()) | set(spec_datum_cd.keys())
    all_spec_sm = set(spec_sm.keys())
    all_spec_members = all_spec_cd | all_spec_sm

    inv_cd = {str(item["code"]).strip().upper(): item for item in (inventory.get("longitudinal_girders") or [])}
    inv_sm = {str(item["code"]).strip().upper(): item for item in (inventory.get("side_stringers") or [])}
    all_inv_members = {**inv_cd, **inv_sm}

    present_and_in_spec: list[str] = []
    present_missing_from_spec: list[dict[str, Any]] = []
    ambiguous_source: list[dict[str, Any]] = []
    spec_not_in_design: list[str] = []
    value_mismatches: list[dict[str, Any]] = []
    missing_required_stations: list[dict[str, Any]] = []

    spec_all = {**spec_cd, **spec_datum_cd, **spec_sm}

    for code in sorted(all_inv_members.keys()):
        item = all_inv_members[code]
        vals = list(item.get("values_mm") or [])
        dim_vals = [float(v) for v in vals if float(v) == 0.0 or float(v) >= 200.0]
        spec_entry = spec_all.get(code)
        spec_val = None
        if spec_entry is not None:
            spec_val = spec_entry.get("x_mm", spec_entry.get("z_mm"))
        if len(dim_vals) > 1 or (len(vals) > 1 and (spec_val is None or all(abs(float(spec_val) - float(v)) > float(value_tol_mm) for v in vals))):
            ambiguous_source.append({"code": code, "values_mm": vals, "raw_texts": item.get("raw_texts", [])})
        if code in all_spec_members:
            present_and_in_spec.append(code)
            if dim_vals:
                if spec_val is None:
                    value_mismatches.append({
                        "code": code,
                        "reason": "MISSING_SPEC_VALUE",
                        "design_values_mm": dim_vals,
                        "spec_value_mm": None,
                    })
                else:
                    min_delta = min(abs(float(spec_val) - dv) for dv in dim_vals)
                    if min_delta > float(value_tol_mm):
                        value_mismatches.append({
                            "code": code,
                            "reason": "VALUE_OUT_OF_TOLERANCE",
                            "design_values_mm": dim_vals,
                            "spec_value_mm": float(spec_val),
                            "delta_mm": round(min_delta, 3),
                            "tol_mm": float(value_tol_mm),
                        })
        else:
            present_missing_from_spec.append({
                "code": code,
                "layer": item.get("layer"),
                "values_mm": vals,
                "handles": item.get("handles", [])[:5],
            })

    for code in sorted(all_spec_members):
        if code not in all_inv_members:
            spec_not_in_design.append(code)

    # Strict two-way check on declared source_witness_layers
    spec_witness_layers = [str(w) for w in (fcfg.get("source_witness_layers") or [])]
    inv_witness = inventory.get("witness_layers") or {}
    for wl in spec_witness_layers:
        if wl in inv_witness and sum(inv_witness[wl].values()) > 0:
            present_and_in_spec.append(f"WITNESS_LAYER:{wl}")
        else:
            spec_not_in_design.append(f"WITNESS_LAYER:{wl}")

    # Station existence & bulkhead coverage checks
    inv_stations = {int(s) for s in (inventory.get("stations") or [])}
    spec_bh_stations = {
        int(b["station_index"])
        for b in (fcfg.get("bulkheads") or [])
        if isinstance(b, dict) and b.get("station_index") is not None
    }
    req_bh_stations = {int(s) for s in (fcfg.get("required_bulkhead_stations") or [])}
    for st in sorted(spec_bh_stations | req_bh_stations):
        if inv_stations and st not in inv_stations:
            missing_required_stations.append({"station": st, "reason": "STATION_NOT_IN_DESIGN_LOFT"})
    for st in sorted(req_bh_stations):
        if st not in spec_bh_stations:
            present_missing_from_spec.append({
                "code": f"BH_ST{st}",
                "layer": "REQUIRED_BULKHEAD",
                "values_mm": [float(st)],
                "handles": [],
            })

    inv_bhs = inventory.get("bulkheads") or []
    if inv_bhs:
        inv_bh_map = {int(b["station"]): b for b in inv_bhs if b.get("station") is not None}
        for st in sorted(inv_bh_map.keys()):
            if st in spec_bh_stations:
                present_and_in_spec.append(f"BH_ST{st}")
            else:
                item = inv_bh_map[st]
                present_missing_from_spec.append({
                    "code": f"BH_ST{st}",
                    "kind": item.get("kind"),
                    "layer": item.get("layer"),
                    "values_mm": [float(st)],
                    "handles": item.get("handles", [])[:5],
                })
        for st in sorted(spec_bh_stations):
            if st not in inv_bh_map:
                spec_not_in_design.append(f"BH_ST{st}")

    station_count = int(inventory.get("station_count", 0))
    ok = (
        station_count > 0
        and len(present_missing_from_spec) == 0
        and len(spec_not_in_design) == 0
        and len(ambiguous_source) == 0
        and len(value_mismatches) == 0
        and len(missing_required_stations) == 0
    )
    report = {
        "gate": "G00B_DESIGN_INVENTORY_COVERAGE",
        "run_id": run_id or str(inventory.get("run_id", "")),
        "status": "PASS" if ok else "FAIL",
        "station_count": station_count,
        "PRESENT_IN_DESIGN_AND_IN_SPEC": present_and_in_spec,
        "PRESENT_IN_DESIGN_MISSING_FROM_SPEC": present_missing_from_spec,
        "PRESENT_IN_SPEC_NOT_FOUND_IN_DESIGN": spec_not_in_design,
        "AMBIGUOUS_SOURCE": ambiguous_source,
        "VALUE_MISMATCHES": value_mismatches,
        "MISSING_REQUIRED_STATIONS": missing_required_stations,
    }
    if out_path is not None:
        _atomic_write_text_no_symlink(
            Path(out_path),
            json.dumps(report, indent=2, ensure_ascii=False),
        )
    return report

"""Gate 0 — Source Preflight & Provenance Triage (0% drawing mutation).

Produces:
- Machine-readable JSON containing immutable source SHA-256 manifest, counts,
  and all 10 Luna provenance fields per item (`SOURCE`, `CONFIDENCE`,
  `source_file`, `source_handle`, `geometry_fingerprint`, `material_face`,
  `datum_role`, `qcvn_clause`, `review_status`, `open_gap_id`).
- Human-readable 3-column Markdown matrix (`Đủ nguồn` / `Xung đột cần chốt` / `Thiếu nguồn`).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from .cad_production_gates import sha256_file
from .vessel_spec import VALID_CONFIDENCES, VALID_SOURCES

VALID_REVIEW_STATUSES = (
    "VERIFIED_FROM_SOURCE",
    "CONFLICT_NEED_DECISION",
    "MISSING_SOURCE",
)


@dataclass
class PreflightRecord:
    item_id: str
    description: str
    SOURCE: str
    CONFIDENCE: str
    source_file: str
    source_handle: str
    geometry_fingerprint: str
    material_face: str
    datum_role: str
    qcvn_clause: str
    review_status: str
    open_gap_id: str | None = None
    note: str = ""

    def validate(self) -> None:
        if not self.item_id.strip():
            raise ValueError("PreflightRecord.item_id must be non-empty")
        if self.SOURCE not in VALID_SOURCES:
            raise ValueError(f"{self.item_id}: invalid SOURCE={self.SOURCE!r}")
        if self.CONFIDENCE not in VALID_CONFIDENCES:
            raise ValueError(f"{self.item_id}: invalid CONFIDENCE={self.CONFIDENCE!r}")
        if self.review_status not in VALID_REVIEW_STATUSES:
            raise ValueError(
                f"{self.item_id}: invalid review_status={self.review_status!r}; "
                f"expected one of {VALID_REVIEW_STATUSES}"
            )
        if self.review_status != "VERIFIED_FROM_SOURCE" and not (self.open_gap_id or "").strip():
            raise ValueError(
                f"{self.item_id}: open_gap_id is required when review_status={self.review_status!r}"
            )


def _normalize_record(rec: PreflightRecord | dict[str, Any]) -> PreflightRecord:
    if isinstance(rec, PreflightRecord):
        obj = rec
    elif isinstance(rec, dict):
        obj = PreflightRecord(
            item_id=str(rec["item_id"]),
            description=str(rec.get("description", "")),
            SOURCE=str(rec["SOURCE"]),
            CONFIDENCE=str(rec["CONFIDENCE"]),
            source_file=str(rec["source_file"]),
            source_handle=str(rec["source_handle"]),
            geometry_fingerprint=str(rec["geometry_fingerprint"]),
            material_face=str(rec["material_face"]),
            datum_role=str(rec["datum_role"]),
            qcvn_clause=str(rec["qcvn_clause"]),
            review_status=str(rec["review_status"]),
            open_gap_id=rec.get("open_gap_id"),
            note=str(rec.get("note", "")),
        )
    else:
        raise TypeError(f"Expected PreflightRecord or dict, got {type(rec).__name__}")
    obj.validate()
    return obj


def run_preflight_audit(
    vessel_id: str,
    records: Sequence[PreflightRecord | dict[str, Any]],
    source_files: Sequence[Path | str],
    out_json: Path,
    out_md: Path,
) -> dict[str, Any]:
    """Execute Gate 0 source immutability hashing + 10-field provenance triage."""
    if not str(vessel_id).strip():
        raise ValueError("vessel_id must be non-empty")

    manifest: list[dict[str, Any]] = []
    for sf in source_files:
        p = Path(sf)
        if not p.exists():
            raise FileNotFoundError(f"Immutable source file not found: {p}")
        manifest.append({
            "path": str(p),
            "bytes": p.stat().st_size,
            "sha256": sha256_file(p),
        })

    norm_records = [_normalize_record(r) for r in records]
    verified = [r for r in norm_records if r.review_status == "VERIFIED_FROM_SOURCE"]
    conflicts = [r for r in norm_records if r.review_status == "CONFLICT_NEED_DECISION"]
    missing = [r for r in norm_records if r.review_status == "MISSING_SOURCE"]
    open_gap_ids = sorted({
        str(r.open_gap_id).strip()
        for r in norm_records
        if r.open_gap_id is not None and str(r.open_gap_id).strip()
    })

    payload = {
        "gate": "GATE_0_PREFLIGHT",
        "vessel_id": vessel_id,
        "source_manifest": manifest,
        "counts": {
            "total": len(norm_records),
            "verified_from_source": len(verified),
            "conflict_need_decision": len(conflicts),
            "missing_source": len(missing),
            "open_gap_count": len(open_gap_ids),
        },
        "open_gap_ids": open_gap_ids,
        "records": [asdict(r) for r in norm_records],
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # Build 3-column Markdown summary + full provenance table
    max_rows = max(len(verified), len(conflicts), len(missing), 1)
    def _cell(items: list[PreflightRecord], idx: int) -> str:
        if idx >= len(items):
            return ""
        it = items[idx]
        gap = f" (`{it.open_gap_id}`)" if it.open_gap_id else ""
        return f"`{it.item_id}`: {it.description}{gap}"

    lines = [
        f"# Gate 0 Preflight Triage — {vessel_id}",
        "",
        f"- Immutable sources hashed: `{len(manifest)}`",
        f"- Counts: Đủ nguồn=`{len(verified)}` | Xung đột cần chốt=`{len(conflicts)}` | Thiếu nguồn=`{len(missing)}` | Open gaps=`{len(open_gap_ids)}`",
        "",
        "## Bảng phân loại 3 cột",
        "",
        "| Đủ nguồn | Xung đột cần chốt | Thiếu nguồn |",
        "|---|---|---|",
    ]
    for i in range(max_rows):
        lines.append(f"| {_cell(verified, i)} | {_cell(conflicts, i)} | {_cell(missing, i)} |")

    lines.extend([
        "",
        "## Bảng truy nguyên 10 trường",
        "",
        "| item_id | SOURCE | CONFIDENCE | source_file | source_handle | geometry_fingerprint | material_face | datum_role | qcvn_clause | review_status | open_gap_id |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ])
    for r in norm_records:
        lines.append(
            f"| `{r.item_id}` | `{r.SOURCE}` | `{r.CONFIDENCE}` | `{r.source_file}` | "
            f"`{r.source_handle}` | `{r.geometry_fingerprint}` | `{r.material_face}` | "
            f"`{r.datum_role}` | `{r.qcvn_clause}` | `{r.review_status}` | `{r.open_gap_id or ''}` |"
        )
    lines.append("")

    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return payload

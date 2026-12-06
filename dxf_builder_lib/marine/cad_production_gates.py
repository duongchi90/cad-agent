#!/usr/bin/env python3
"""Universal 3-Tier CAD Gate & Clean DXF Factory (Review-Only Candidate).

Architecture:
  - Tier 1 (Core C01-C10): source immutability, provenance/fingerprint binding,
    status truthfulness (PASS/FAIL/SKIP/NOT RUN), open-gap blocking, geometry
    role classification, native readback receipts.
  - Tier 2 (Drawing Profile P_*): JSON-driven layer roles, DIM style/header/
    override policy, font/handle rules loaded via `load_profile(...)`.
  - Tier 3 (Vessel Rules): domain & audit JSON payloads with explicit
    SOURCE/CONFIDENCE disposition (`SOURCE_GAP`, `REVIEW_WITNESS`, `UNVERIFIED`).
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Sequence

import ezdxf
from ezdxf.math import bulge_to_arc

ACCORE_DEFAULT = Path(r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe")
PROFILES_DIR = Path(__file__).resolve().parent / "profiles"

DEFAULT_LAYER_SPECS: list[tuple[str, int, str]] = [
    ("CHUAN", 8, "DASHED2"),
    ("Dim", 8, "CONTINUOUS"),
    ("CURVES", 1, "CONTINUOUS"),
    ("SUON", 2, "CONTINUOUS"),
    ("DOTHI", 4, "CONTINUOUS"),
    ("CHU", 7, "CONTINUOUS"),
    ("REVIEW_WITNESS", 3, "CONTINUOUS"),
]

DEFAULT_THK_COLORS: dict[str, int] = {
    "s6": 3,
    "s8": 4,
    "s10": 2,
    "s12": 6,
    "s14": 1,
    "CONFLICT": 30,
}

DEFAULT_DIMSTYLE_150_ATTRS: dict[str, Any] = {
    "dimscale": 50.0,
    "dimlfac": 1.0,
    "dimtxt": 1.8,
    "dimasz": 1.8,
    "dimexo": 0.0,
    "dimexe": 1.0,
    "dimgap": 0.4,
    "dimcen": 0.0,
    "dimtad": 1,
    "dimtih": 0,
    "dimtoh": 0,
    "dimtofl": 1,
    "dimclrd": 8,
    "dimclre": 8,
    "dimclrt": 2,
    "dimdec": 0,
    "dimadec": 0,
    "dimzin": 8,
    "dimazin": 3,
    "dimtxsty": "MHH_REVIEW",
    "dimblk": "",
    "dimblk1": "",
    "dimblk2": "",
    "dimldrblk": "",
    "dimsah": 0,
    "dimatfit": 3,
    "dimtmove": 0,
    "dimlunit": 2,
    "dimdsep": 46,
    "dimlwd": -2,
    "dimlwe": -2,
    "dimfxl": 1.0,
    "dimfxlon": 0,
    "dimupt": 0,
}

FORBIDDEN_DSTYLE_GCODES: dict[int, str] = {
    40: "dimscale",
    41: "dimasz",
    42: "dimexo",
    44: "dimexe",
    140: "dimtxt",
    144: "dimlfac",
    147: "dimgap",
    176: "dimclrd",
    177: "dimclre",
    178: "dimclrt",
    271: "dimdec",
    340: "dimtxsty",
    342: "dimblk",
    343: "dimblk1",
    344: "dimblk2",
}

_QUARANTINE_TOKENS = (
    "MISSING",
    "UNVERIFIED",
    "TEMP_DEC",
    "PROVISIONAL",
    "BLOCKED",
    "SOURCE_GAP",
    "REVIEW_WITNESS",
    "ANSWER_GUIDED",
)


_SAFE_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}(?:\.json)?$")


def sha256_file(path: Path) -> str:
    """Return SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_profile(
    profile: str | Path | dict[str, Any] | None = None,
    *,
    allow_external_profile_path: bool = False,
) -> dict[str, Any]:
    """Load and normalize a Tier-2 Drawing Profile JSON merged with GENERIC_MARINE_2D defaults."""
    profiles_root = PROFILES_DIR.resolve()
    base_path = PROFILES_DIR / "generic_marine_2d.json"
    base_data: dict[str, Any] = json.loads(base_path.read_text(encoding="utf-8")) if base_path.exists() else {}
    if profile is None:
        return base_data
    if isinstance(profile, dict):
        merged = dict(base_data)
        merged.update(profile)
        return merged

    raw_str = str(profile).strip()
    is_path_like = isinstance(profile, Path) or any(ch in raw_str for ch in ("/", "\\", ":")) or ".." in raw_str
    if allow_external_profile_path and is_path_like:
        p_cand = Path(profile)
        if p_cand.is_file():
            loaded = json.loads(p_cand.read_text(encoding="utf-8"))
            merged = dict(base_data)
            merged.update(loaded)
            return merged
        raise FileNotFoundError(f"Profile path not found: {profile!r}")

    if is_path_like:
        p_cand = Path(profile)
        try:
            p_resolved = p_cand.resolve()
        except OSError as exc:
            raise ValueError(f"UNTRUSTED_PROFILE_PATH_FORBIDDEN: {profile!r}") from exc
        if (
            p_cand.is_symlink()
            or p_resolved.parent != profiles_root
            or p_resolved.suffix.lower() != ".json"
            or not p_resolved.is_file()
        ):
            raise ValueError(
                f"UNTRUSTED_PROFILE_PATH_FORBIDDEN: {profile!r} (must be a bundled profile id under {PROFILES_DIR})"
            )
        loaded = json.loads(p_resolved.read_text(encoding="utf-8"))
        merged = dict(base_data)
        merged.update(loaded)
        return merged

    if not _SAFE_PROFILE_ID_RE.fullmatch(raw_str):
        raise ValueError(f"UNTRUSTED_PROFILE_PATH_FORBIDDEN: invalid profile id {profile!r}")
    norm = raw_str.lower()
    norm_name = norm if norm.endswith(".json") else f"{norm}.json"
    cand_in_dir = PROFILES_DIR / norm_name
    norm_json = cand_in_dir.resolve()
    if norm_json.parent != profiles_root or cand_in_dir.is_symlink():
        raise ValueError(f"UNTRUSTED_PROFILE_PATH_FORBIDDEN: {profile!r}")
    if norm_json.is_file():
        loaded = json.loads(norm_json.read_text(encoding="utf-8"))
        merged = dict(base_data)
        merged.update(loaded)
        return merged
    raise FileNotFoundError(f"Unknown drawing profile {profile!r} (looked under {PROFILES_DIR})")


def create_clean_cad_doc(
    dxf_version: str = "AC1021",
    dimstyle_name: str = "1-50",
    dim_attrs: dict[str, Any] | None = None,
    text_style: str = "MHH_REVIEW",
    font_file: str = "arial.ttf",
    font_family: str = "Arial",
    layers: list[tuple[str, int, str]] | None = None,
    active_layer: str = "Dim",
    ltscale: float = 900.0,
) -> ezdxf.document.Drawing:
    """Create a clean CAD document (setup=('linetypes',)) with synchronized DIMSTYLE & $DIM* header."""
    doc = ezdxf.new(dxf_version, setup=("linetypes",))
    doc.header["$INSUNITS"] = 0
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LTSCALE"] = float(ltscale)

    linetypes = {
        "CENTER": ([2.0, 1.25, -0.25, 0.25, -0.25], "Center ____ _ ____ _"),
        "CENTER2": ([1.0, 0.625, -0.125, 0.125, -0.125], "Center2 ____ _ ____ _"),
        "DASHED2": ([0.5, 0.35, -0.15], "Dashed2 _ _ _ _"),
        "DASHED": ([0.75, 0.5, -0.25], "Dashed __ __ __"),
        "HIDDEN": ([0.375, 0.25, -0.125], "Hidden __ __ __"),
        "BORDER2": ([1.25, 0.75, -0.125, 0.25, -0.125], "Border2"),
    }
    for lt_name, (pat, desc) in linetypes.items():
        if lt_name not in doc.linetypes:
            doc.linetypes.add(lt_name, pattern=pat, description=desc)

    if "0" in doc.layers:
        doc.layers.get("0").dxf.color = 7
    for lname, lcolor, ltype in (layers if layers is not None else DEFAULT_LAYER_SPECS):
        use_lt = ltype if ltype in doc.linetypes else "CONTINUOUS"
        if lname in doc.layers:
            ly = doc.layers.get(lname)
            ly.dxf.color = lcolor
            ly.dxf.linetype = use_lt
        else:
            doc.layers.add(lname, color=lcolor, linetype=use_lt)
    if active_layer not in doc.layers:
        doc.layers.add(active_layer, color=8, linetype="CONTINUOUS")

    if "ACAD" not in doc.appids:
        doc.appids.add("ACAD")
    for sname in ("Standard", text_style):
        st = doc.styles.get(sname) if sname in doc.styles else doc.styles.add(sname, font=font_file)
        st.dxf.font = font_file
        st.dxf.bigfont = ""
        st.set_xdata("ACAD", [(1000, font_family), (1071, 34)])

    merged_dim = dict(DEFAULT_DIMSTYLE_150_ATTRS)
    merged_dim["dimtxsty"] = text_style
    if dim_attrs:
        merged_dim.update(dim_attrs)

    for ds_name in [d.dxf.name for d in list(doc.dimstyles) if d.dxf.name not in ("Standard", dimstyle_name)]:
        doc.dimstyles.discard(ds_name)
    for ds_name in ("Standard", dimstyle_name):
        if ds_name in doc.dimstyles:
            ds = doc.dimstyles.get(ds_name)
            for k, v in merged_dim.items():
                setattr(ds.dxf, k, v)
        else:
            doc.dimstyles.add(ds_name, dxfattribs=merged_dim)

    doc.header["$CLAYER"] = active_layer
    doc.header["$CECOLOR"] = 256
    doc.header["$TEXTSTYLE"] = text_style
    doc.header["$DIMSTYLE"] = dimstyle_name
    for k, v in merged_dim.items():
        hk = "$" + k.upper()
        if hk in doc.header:
            doc.header[hk] = v
    for blk_hdr in ("$DIMBLK", "$DIMBLK1", "$DIMBLK2", "$DIMLDRBLK"):
        doc.header[blk_hdr] = ""
    return doc


def add_uniform_linear_dim(
    msp: Any,
    p1: tuple[float, float],
    p2: tuple[float, float],
    base: tuple[float, float],
    angle: float = 0.0,
    dimstyle: str = "1-50",
    layer: str = "Dim",
) -> Any:
    """Create a uniform associative linear DIMENSION with zero DSTYLE overrides (ByLayer 256)."""
    dim = msp.add_linear_dim(
        base=base,
        p1=p1,
        p2=p2,
        angle=angle,
        dimstyle=dimstyle,
        text="<>",
        dxfattribs={"layer": layer, "color": 256},
    )
    dim.render()
    return dim.dimension


def sample_lwpolyline_bulge_safe(
    entity: Any,
) -> tuple[list[tuple[float, float]], list[tuple[tuple[float, float], float, float, float]]]:
    """Flatten LWPOLYLINE honoring DXF bulge sign (b > 0 CCW, b < 0 CW) to prevent 359-deg wraps."""
    raw = list(entity.get_points("xyb"))
    if len(raw) < 2:
        return [(float(p[0]), float(p[1])) for p in raw], []
    dense: list[tuple[float, float]] = []
    arcs: list[tuple[tuple[float, float], float, float, float]] = []
    n = len(raw)
    seg_count = n if entity.closed else n - 1
    for i in range(seg_count):
        p0 = raw[i]
        p1 = raw[(i + 1) % n]
        b = float(p0[2])
        if abs(b) < 1e-6:
            dense.append((float(p0[0]), float(p0[1])))
        else:
            c, sa, ea, rad = bulge_to_arc(
                (float(p0[0]), float(p0[1])), (float(p1[0]), float(p1[1])), b
            )
            sa_deg, ea_deg = math.degrees(sa), math.degrees(ea)
            arcs.append(((float(c[0]), float(c[1])), float(rad), sa_deg, ea_deg))
            while ea_deg < sa_deg:
                ea_deg += 360.0
            sw = ea_deg - sa_deg
            steps = max(4, min(32, int(sw / 5.0) + 1))
            forward = b > 0.0
            for k in range(steps):
                frac = k / steps if forward else (steps - k) / steps
                ang = math.radians(sa_deg + sw * frac)
                dense.append((float(c[0] + rad * math.cos(ang)), float(c[1] + rad * math.sin(ang))))
    if not entity.closed:
        dense.append((float(raw[-1][0]), float(raw[-1][1])))
    elif dense:
        dense.append(dense[0])
    return dense, arcs


def _point_in_poly(pt: tuple[float, float], poly_pts: list[tuple[float, float]]) -> bool:
    x, y = pt
    inside = False
    n = len(poly_pts)
    for i in range(n):
        x1, y1 = poly_pts[i]
        x2, y2 = poly_pts[(i + 1) % n]
        if ((y1 > y) != (y2 > y)) and (x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1):
            inside = not inside
    return inside


def verify_concave_notches(
    entity: Any,
    target_radii: tuple[float, ...] = (30.0, 50.0),
    tol_mm: float = 0.5,
) -> dict[str, Any]:
    """Prove via bulge_to_arc that target corner-notch arcs curve INWARD (center outside plate)."""
    raw = list(entity.get_points("xyb"))
    dense, _ = sample_lwpolyline_bulge_safe(entity)
    dense_ring = dense[:-1] if (len(dense) > 1 and dense[0] == dense[-1]) else dense
    concave_count = 0
    convex_count = 0
    details: list[dict[str, Any]] = []
    n = len(raw)
    seg_count = n if entity.closed else max(0, n - 1)
    for i in range(seg_count):
        b = float(raw[i][2])
        if abs(b) < 1e-6:
            continue
        p0 = (float(raw[i][0]), float(raw[i][1]))
        p1 = (float(raw[(i + 1) % n][0]), float(raw[(i + 1) % n][1]))
        c, sa, ea, rad = bulge_to_arc(p0, p1, b)
        if not any(abs(rad - tr) <= tol_mm for tr in target_radii):
            continue
        sa_deg, ea_deg = math.degrees(sa), math.degrees(ea)
        while ea_deg < sa_deg:
            ea_deg += 360.0
        ang_mid = math.radians(sa_deg + 0.5 * (ea_deg - sa_deg))
        mx = float(c[0] + rad * math.cos(ang_mid))
        my = float(c[1] + rad * math.sin(ang_mid))
        ux, uy = math.cos(ang_mid), math.sin(ang_mid)
        eps = max(0.5, min(2.0, rad * 0.05))
        in_toward = _point_in_poly((mx - eps * ux, my - eps * uy), dense_ring)
        in_away = _point_in_poly((mx + eps * ux, my + eps * uy), dense_ring)
        is_concave = (not in_toward) and in_away
        if is_concave:
            concave_count += 1
        else:
            convex_count += 1
        details.append({"radius": round(rad, 3), "bulge": round(b, 5), "concave": is_concave})
    return {
        "concave_count": concave_count,
        "convex_count": convex_count,
        "details": details,
        "all_concave": concave_count > 0 and convex_count == 0,
    }


def _canonical_lwpolyline_xyb(
    entity: Any,
    *,
    coord_ndigits: int = 2,
    bulge_ndigits: int = 5,
) -> tuple[tuple[float, float, float], ...]:
    """Return cyclic-canonical (x, y, bulge) tuple preserving vertex order and signed bulges."""
    raw = [(float(x), float(y), float(b)) for x, y, b in entity.get_points("xyb")]
    closed = bool(entity.closed)
    if closed and len(raw) >= 2 and math.hypot(raw[-1][0] - raw[0][0], raw[-1][1] - raw[0][1]) <= 1e-6:
        raw.pop()
    q = [
        (
            round(px, coord_ndigits) + 0.0,
            round(py, coord_ndigits) + 0.0,
            round(pb, bulge_ndigits) + 0.0,
        )
        for px, py, pb in raw
    ]
    if closed and len(q) > 1:
        min_idx = min(range(len(q)), key=lambda i: q[i:] + q[:i])
        q = q[min_idx:] + q[:min_idx]
    return tuple(q)


def compute_geometry_fingerprint(entity: Any) -> str:
    """Return deterministic 16-hex SHA-256 fingerprint preserving vertex order & signed bulges."""
    dt = entity.dxftype()
    layer = str(entity.dxf.get("layer", ""))
    payload: list[Any] = [dt, layer]
    if dt == "LWPOLYLINE":
        q_xyb = _canonical_lwpolyline_xyb(entity, coord_ndigits=1, bulge_ndigits=4)
        payload.extend([
            bool(entity.closed),
            len(q_xyb),
            [list(t) for t in q_xyb],
        ])
    elif dt == "LINE":
        p0 = (round(float(entity.dxf.start.x), 1), round(float(entity.dxf.start.y), 1))
        p1 = (round(float(entity.dxf.end.x), 1), round(float(entity.dxf.end.y), 1))
        payload.extend(sorted((p0, p1)))
    elif dt == "CIRCLE":
        payload.extend([round(float(entity.dxf.center.x), 1), round(float(entity.dxf.center.y), 1), round(float(entity.dxf.radius), 2)])
    elif dt == "ARC":
        payload.extend([
            round(float(entity.dxf.center.x), 1),
            round(float(entity.dxf.center.y), 1),
            round(float(entity.dxf.radius), 2),
            round(float(entity.dxf.start_angle), 1),
            round(float(entity.dxf.end_angle), 1),
        ])
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def extract_dstyle_overrides(dim_ent: Any) -> dict[int, Any]:
    """Return DXF group-code -> value overrides stored in ACAD DSTYLE XDATA."""
    out: dict[int, Any] = {}
    if not dim_ent.has_xdata("ACAD"):
        return out
    xd = dim_ent.get_xdata("ACAD")
    in_ds = False
    it = iter(xd)
    for tag in it:
        if tag.code == 1000 and tag.value == "DSTYLE":
            in_ds = True
            continue
        if in_ds:
            if tag.code == 1002 and tag.value == "}":
                break
            if tag.code == 1070:
                vt = next(it, None)
                out[int(tag.value)] = vt.value if vt is not None else None
    return out


def assert_no_source_path_alias(
    source_files: Sequence[Path],
    write_targets: Sequence[Path | None] = (),
    write_dirs: Sequence[Path | None] = (),
) -> None:
    """Reject resolved/samefile aliasing between immutable sources and writable outputs/scratch dirs."""
    src_resolved: list[tuple[Path, str, Path]] = []
    for sf in source_files:
        p = Path(sf)
        rp = p.resolve()
        src_resolved.append((p, os.path.normcase(str(rp)), rp))
    if not src_resolved:
        return

    for wt in write_targets:
        if wt is None:
            continue
        wp = Path(wt)
        wrp = wp.resolve()
        w_norm = os.path.normcase(str(wrp))
        for orig_s, s_norm, _ in src_resolved:
            if w_norm == s_norm:
                raise ValueError(f"SOURCE_PATH_ALIAS_FORBIDDEN: write target {wp} aliases immutable source {orig_s}")
            if wp.exists() and orig_s.exists():
                try:
                    if os.path.samefile(wp, orig_s):
                        raise ValueError(f"SOURCE_PATH_ALIAS_FORBIDDEN: samefile alias {wp} == {orig_s}")
                except OSError:
                    pass

    for wd in write_dirs:
        if wd is None:
            continue
        wdr = Path(wd).resolve()
        wd_norm = os.path.normcase(str(wdr))
        for orig_s, s_norm, s_rp in src_resolved:
            if wd_norm == s_norm or any(wd_norm == os.path.normcase(str(anc)) for anc in s_rp.parents):
                raise ValueError(
                    f"SOURCE_PATH_ALIAS_FORBIDDEN: writable directory {wd} overlaps immutable source {orig_s}"
                )


def _extract_fab_contour_items(
    doc: ezdxf.document.Drawing,
    fab_layers: set[str],
) -> list[tuple[str, str, bool, list[tuple[float, float, float]]]]:
    items: list[tuple[str, str, bool, list[tuple[float, float, float]]]] = []
    for ent in doc.modelspace().query("LWPOLYLINE"):
        layer = str(ent.dxf.get("layer", ""))
        if fab_layers and layer not in fab_layers:
            continue
        closed = bool(ent.closed)
        raw_xyb = [(float(x), float(y), float(b)) for x, y, b in ent.get_points("xyb")]
        if closed and len(raw_xyb) >= 2 and math.hypot(raw_xyb[-1][0] - raw_xyb[0][0], raw_xyb[-1][1] - raw_xyb[0][1]) <= 1e-6:
            raw_xyb.pop()
        canon_xyb = _canonical_lwpolyline_xyb(ent, coord_ndigits=2, bulge_ndigits=5)
        digest = hashlib.sha256(
            json.dumps([layer, closed, [list(t) for t in canon_xyb]], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        items.append((digest, layer, closed, raw_xyb))
    return items


def reconcile_native_dxf_docs(
    candidate_doc: ezdxf.document.Drawing,
    target_doc: ezdxf.document.Drawing,
    *,
    fab_layers: Sequence[str] | set[str] = (),
    expected_dim_delta: int = 0,
    source_dxf_sha256: str = "",
    dwg_input_sha256: str = "",
    output_dxf_sha256: str = "",
    peer_audit_output_sha256: str | None = None,
    require_distinct_from_audit: bool = False,
    coord_tol_mm: float = 0.02,
    bulge_tol: float = 1e-4,
) -> dict[str, Any]:
    """Independently reconcile candidate DXF ordered signed-bulge contours & DIMENSION delta against native DXFOUT."""
    fab_set = set(fab_layers)
    cand_items = _extract_fab_contour_items(candidate_doc, fab_set)
    tgt_items = _extract_fab_contour_items(target_doc, fab_set)

    cand_fp_digest = hashlib.sha256(
        "\n".join(sorted(it[0] for it in cand_items)).encode("utf-8")
    ).hexdigest()
    tgt_fp_digest = hashlib.sha256(
        "\n".join(sorted(it[0] for it in tgt_items)).encode("utf-8")
    ).hexdigest()

    tgt_by_digest: dict[str, list[int]] = collections.defaultdict(list)
    for ti, item in enumerate(tgt_items):
        tgt_by_digest[item[0]].append(ti)

    used_tgt: set[int] = set()
    unmatched_cand: list[tuple[str, str, bool, list[tuple[float, float, float]]]] = []
    for item in cand_items:
        bucket = tgt_by_digest.get(item[0])
        if bucket:
            used_tgt.add(bucket.pop())
        else:
            unmatched_cand.append(item)

    def _ordered_xyb_match(
        c_xyb: list[tuple[float, float, float]],
        t_xyb: list[tuple[float, float, float]],
        closed: bool,
    ) -> bool:
        n = len(c_xyb)
        if n != len(t_xyb):
            return False
        if n == 0:
            return True
        shifts = range(n) if closed else (0,)
        for sh in shifts:
            ok_shift = True
            for k in range(n):
                ca = c_xyb[k]
                tb = t_xyb[(k + sh) % n]
                if abs(ca[0] - tb[0]) + abs(ca[1] - tb[1]) > coord_tol_mm or abs(ca[2] - tb[2]) > bulge_tol:
                    ok_shift = False
                    break
            if ok_shift:
                return True
        return False

    rem_tgt = [i for i in range(len(tgt_items)) if i not in used_tgt]
    still_unmatched = 0
    for _, c_lay, c_closed, c_xyb in unmatched_cand:
        matched_idx: int | None = None
        for r_pos, ti in enumerate(rem_tgt):
            _, t_lay, t_closed, t_xyb = tgt_items[ti]
            if t_lay != c_lay or t_closed != c_closed or len(t_xyb) != len(c_xyb):
                continue
            if _ordered_xyb_match(c_xyb, t_xyb, c_closed):
                matched_idx = r_pos
                break
        if matched_idx is not None:
            rem_tgt.pop(matched_idx)
        else:
            still_unmatched += 1

    unmatched_count = still_unmatched + len(rem_tgt)
    cand_dim_count = sum(1 for _ in candidate_doc.modelspace().query("DIMENSION"))
    tgt_dim_count = sum(1 for _ in target_doc.modelspace().query("DIMENSION"))
    dim_delta = tgt_dim_count - cand_dim_count

    contours_ok = len(cand_items) == len(tgt_items) and unmatched_count == 0
    dim_ok = dim_delta == int(expected_dim_delta)
    distinct_ok = (not require_distinct_from_audit) or (
        bool(peer_audit_output_sha256)
        and bool(output_dxf_sha256)
        and output_dxf_sha256 != peer_audit_output_sha256
    )
    hashes_present = bool(source_dxf_sha256) and bool(dwg_input_sha256) and bool(output_dxf_sha256)
    status = "VERIFIED" if (contours_ok and dim_ok and distinct_ok and hashes_present) else "FAILED"
    return {
        "status": status,
        "source_dxf_sha256": source_dxf_sha256,
        "dwg_input_sha256": dwg_input_sha256,
        "output_dxf_sha256": output_dxf_sha256,
        "candidate_fab_count": len(cand_items),
        "target_fab_count": len(tgt_items),
        "unmatched_fab_count": unmatched_count,
        "fab_contours_reconciled": contours_ok,
        "ordered_signed_bulge_verified": contours_ok,
        "candidate_fab_fp_digest": cand_fp_digest,
        "target_fab_fp_digest": tgt_fp_digest,
        "candidate_dim_count": cand_dim_count,
        "target_dim_count": tgt_dim_count,
        "expected_dim_delta": int(expected_dim_delta),
        "dim_delta": dim_delta,
        "distinct_from_audit_dxf": distinct_ok,
    }


def _receipt_native_execution_ok(
    receipt: dict[str, Any] | None,
    *,
    require_reconciliation: bool = False,
    expect_live_dim_delta: int | None = None,
) -> bool:
    """Return True only when native receipt proves immutability, exit_code==0, output_sha256, and optional reconciliation."""
    if not _receipt_input_immutable(receipt):
        return False
    assert receipt is not None
    if receipt.get("exit_code") != 0:
        return False
    out_sha = receipt.get("output_sha256")
    if not isinstance(out_sha, str) or not out_sha.strip():
        return False
    if not require_reconciliation:
        return True
    rec = receipt.get("reconciliation")
    if not isinstance(rec, dict) or rec.get("status") != "VERIFIED":
        return False
    if rec.get("fab_contours_reconciled") is not True:
        return False
    if rec.get("ordered_signed_bulge_verified") is not True:
        return False
    if rec.get("dwg_input_sha256") != receipt.get("input_sha256"):
        return False
    if rec.get("output_dxf_sha256") != out_sha:
        return False
    if not rec.get("source_dxf_sha256"):
        return False
    if expect_live_dim_delta is not None:
        if rec.get("dim_delta") != expect_live_dim_delta:
            return False
        if expect_live_dim_delta != 0 and rec.get("distinct_from_audit_dxf") is not True:
            return False
    return True


def save_and_audit_dwg_autocad(
    dxf_path: Path,
    dwg_candidates: list[Path],
    dimstyle: str = "1-50",
    active_layer: str = "Dim",
    accore_exe: Path = ACCORE_DEFAULT,
    scratch_dir: Path | None = None,
    protected_sources: Sequence[Path] = (),
) -> dict[str, Any]:
    """Restore & apply dimstyle across all DIMENSIONs, run AUDIT 0/0, and save DWG with lock fallback."""
    guard_sources = [dxf_path] + list(protected_sources)
    assert_no_source_path_alias(
        guard_sources,
        write_targets=list(dwg_candidates) + ([scratch_dir / "audit_apply_save.scr"] if scratch_dir else []),
        write_dirs=[scratch_dir] if scratch_dir is not None else (),
    )
    if not accore_exe.exists():
        return {"audit_status": "ACCORE_NOT_FOUND", "dwg_path": None, "dwg_lock_fallback": False, "dwg_sha256": None, "exit_code": None}
    dwg_target: Path | None = None
    for cand in dwg_candidates:
        try:
            if cand.exists():
                cand.unlink()
            dwg_target = cand
            break
        except PermissionError:
            continue
    if dwg_target is None:
        return {"audit_status": "ALL_DWG_CANDIDATES_LOCKED", "dwg_path": None, "dwg_lock_fallback": True, "dwg_sha256": None}

    dwg_target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_d:
        work_dir = scratch_dir if scratch_dir is not None else Path(tmp_d)
        work_dir.mkdir(parents=True, exist_ok=True)
        scr = work_dir / "audit_apply_save.scr"
        scr.write_text(
            "\n".join([
                "_.AUDIT",
                "_No",
                "_-DIMSTYLE",
                "_Restore",
                dimstyle,
                "_-DIMSTYLE",
                "_Apply",
                "ALL",
                "",
                "_.CLAYER",
                active_layer,
                "_.AUDIT",
                "_No",
                "_.SAVEAS",
                "2018",
                f'"{dwg_target}"',
                "_.QUIT",
                "_Yes",
                "",
            ]),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [str(accore_exe), "/i", str(dxf_path), "/s", str(scr), "/l", "en-US"],
            capture_output=True, text=True, timeout=180,
        )
        out_clean = ((proc.stdout or "") + "\n" + (proc.stderr or "")).replace("\x00", "")
        ok = (proc.returncode == 0) and ("Total errors found 0 fixed 0" in out_clean) and dwg_target.exists()
        return {
            "audit_status": "PASS_0_0" if ok else f"FAIL_RC_{proc.returncode}",
            "exit_code": proc.returncode,
            "dwg_path": str(dwg_target) if dwg_target.exists() else None,
            "dwg_lock_fallback": bool(dwg_candidates and dwg_target != dwg_candidates[0]),
            "dwg_sha256": sha256_file(dwg_target) if dwg_target.exists() else None,
        }


def _extract_source_records(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for k in ("suon_parts", "parts", "records"):
            if isinstance(data.get(k), list):
                return [r for r in data[k] if isinstance(r, dict)]
    return []


def _collect_audit_gaps(audit_payloads: list[tuple[str, Any]]) -> dict[str, Any]:
    """Scan audit JSON payloads for open source/QCVN gaps and dishonest PASS claims."""
    open_gaps: list[dict[str, Any]] = []
    dishonest_claims: list[dict[str, Any]] = []

    def walk(src_name: str, node: Any, path: str) -> None:
        if isinstance(node, dict):
            if path == "governance":
                return
            unexplained = node.get("unexplained_gaps")
            if isinstance(unexplained, (int, float)) and unexplained > 0:
                open_gaps.append({"file": src_name, "path": f"{path}.unexplained_gaps", "value": unexplained})

            has_missing_or_unverified = False
            for k_list in ("missing_inputs", "unverified_items"):
                v_list = node.get(k_list)
                if isinstance(v_list, list) and len(v_list) > 0:
                    has_missing_or_unverified = True
                    open_gaps.append({"file": src_name, "path": f"{path}.{k_list}", "count": len(v_list)})

            status_val = node.get("status")
            if has_missing_or_unverified and isinstance(status_val, str) and status_val.upper() in ("PASS", "COMPLETE"):
                dishonest_claims.append({"file": src_name, "path": path, "status": status_val})

            for k, v in node.items():
                if k == "governance":
                    continue
                next_p = f"{path}.{k}" if path else str(k)
                if isinstance(v, str):
                    uv = v.upper()
                    if (
                        "MISSING_IN_" in uv
                        or "BLOCKED_NOT_ADMITTED" in uv
                        or uv.startswith("UNVERIFIED")
                        or uv.startswith("REVIEW_ONLY_TEMP")
                        or uv.startswith("SOURCE_GAP")
                    ):
                        open_gaps.append({"file": src_name, "path": next_p, "value": v})
                elif isinstance(v, (dict, list)):
                    walk(src_name, v, next_p)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                walk(src_name, item, f"{path}[{idx}]")

    for fname, payload in audit_payloads:
        walk(fname, payload, "")
    return {"open_gaps": open_gaps, "dishonest_claims": dishonest_claims}


def _detect_stale_primary_dwg(dwg_path: Path | None, active_sha256: str | None) -> dict[str, Any] | None:
    """Detect lock-fallback split-brain where an older unsuffixed primary .dwg sits next to *_R<n>.dwg."""
    if dwg_path is None or not dwg_path.exists():
        return None
    m = re.fullmatch(r"(.+)_R\d+", dwg_path.stem, flags=re.IGNORECASE)
    if not m:
        return None
    primary_dwg = dwg_path.with_name(f"{m.group(1)}{dwg_path.suffix}")
    if not primary_dwg.exists() or primary_dwg.resolve() == dwg_path.resolve():
        return None
    try:
        pri_sha = sha256_file(primary_dwg)
    except PermissionError:
        pri_sha = "LOCKED_UNREADABLE"
    if pri_sha == active_sha256:
        return None
    return {
        "primary_dwg": str(primary_dwg),
        "primary_sha256": pri_sha,
        "active_dwg": str(dwg_path),
        "active_sha256": active_sha256,
        "action_required": "Close locking CAD process and sync/remove stale primary DWG before external review",
    }


def _classify_lwpolyline_role(layer: str, prof: dict[str, Any]) -> str:
    if layer in prof.get("closed_fabrication_contour_layers", []):
        return "CLOSED_FABRICATION_CONTOUR"
    if layer in prof.get("open_structural_profile_layers", []):
        return "OPEN_STRUCTURAL_PROFILE"
    if layer in prof.get("centerline_or_datum_layers", []):
        return "CENTERLINE_OR_DATUM"
    if layer in prof.get("source_witness_layers", []):
        return "SOURCE_WITNESS"
    if layer in prof.get("reference_graphic_layers", []):
        return "REFERENCE_GRAPHIC"
    return "UNCLASSIFIED"


def _run_accore_immutable_dwg(
    accore_exe: Path,
    source_dwg: Path,
    disposable_dwg: Path,
    script_path: Path,
    script_lines: Sequence[str],
    output_dxf: Path,
    ac_bin: str,
    ac_env: dict[str, str],
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], str]:
    """Run accoreconsole on a writable disposable DWG copy with _.QUIT _Yes and verify full immutability."""
    assert_no_source_path_alias([source_dwg], write_targets=[disposable_dwg, script_path, output_dxf])
    if output_dxf.exists():
        output_dxf.unlink()
    shutil.copy2(source_dwg, disposable_dwg)
    primary_before = sha256_file(source_dwg)
    copy_before = sha256_file(disposable_dwg)
    script_text = "\n".join(script_lines) + "\n"
    script_path.write_text(script_text, encoding="utf-8")
    proc = subprocess.run(
        [str(accore_exe), "/i", str(disposable_dwg), "/s", str(script_path), "/l", "en-US"],
        capture_output=True, text=True, timeout=180, cwd=ac_bin, env=ac_env,
    )
    copy_after = sha256_file(disposable_dwg) if disposable_dwg.exists() else None
    primary_after = sha256_file(source_dwg) if source_dwg.exists() else None
    input_immutable = bool(
        copy_before
        and copy_after == copy_before
        and primary_after == primary_before == copy_before
    )
    out_txt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).replace("\x00", "")
    receipt: dict[str, Any] = {
        "accore_exe": str(accore_exe),
        "autocad_version": accore_exe.parent.name,
        "disposable_input_dwg": str(disposable_dwg),
        "primary_dwg_sha256_before": primary_before,
        "primary_dwg_sha256_after": primary_after,
        "input_sha256": copy_before,
        "input_sha256_after": copy_after,
        "read_only_mask_used": False,
        "input_immutable": input_immutable,
        "input_mutation_status": "INPUT_IMMUTABLE_VERIFIED" if input_immutable else "INPUT_MUTATED",
        "command_script": list(script_lines),
        "output_dxf": str(output_dxf),
        "output_sha256": sha256_file(output_dxf) if output_dxf.exists() else None,
        "exit_code": proc.returncode,
    }
    return proc, receipt, out_txt


def _receipt_input_immutable(receipt: dict[str, Any] | None) -> bool:
    """Return True only when native receipt proves both primary and disposable DWG remained immutable."""
    if not isinstance(receipt, dict):
        return False
    if receipt.get("read_only_mask_used", False) is not False:
        return False
    if receipt.get("input_mutation_status") != "INPUT_IMMUTABLE_VERIFIED":
        return False
    pb = receipt.get("primary_dwg_sha256_before")
    pa = receipt.get("primary_dwg_sha256_after")
    b = receipt.get("input_sha256")
    a = receipt.get("input_sha256_after")
    return bool(
        receipt.get("input_immutable") is True
        and pb and pa and b and a
        and pb == pa == b == a
    )


def run_universal_cad_gates(
    dxf_path: Path,
    dwg_path: Path | None = None,
    source_map_path: Path | None = None,
    audit_json_paths: list[Path] | None = None,
    profile: str | Path | dict[str, Any] | None = None,
    source_files: list[Path] | None = None,
    source_manifest: dict[str, str] | None = None,
    claimed_status: str = "PARTIAL",
    skip_autocad: bool = False,
    accore_exe: Path = ACCORE_DEFAULT,
    scratch_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute 3-tier Core + Drawing Profile G01-G09 checks cleanly using PASS/FAIL/SKIP/NOT RUN."""
    prof = load_profile(profile)
    profile_id = str(prof.get("profile_id", "GENERIC_MARINE_2D"))

    # Capture pre-run source hashes for Core C02/C09 immutability verification
    src_hashes_before: dict[str, str | None] = {}
    for sf in (source_files or []):
        src_hashes_before[str(sf)] = sha256_file(sf) if sf.exists() else None

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    used_thk_colors: dict[str, int] = dict(prof.get("thk_colors") or {})

    # Separate ModelSpace vs BLOCKS explicitly (FM-16)
    msp_counts = collections.Counter(e.dxftype() for e in msp)
    blk_counts = collections.Counter()
    for blk in doc.blocks:
        if blk.name.startswith("*Model_Space") or blk.name.startswith("*Paper_Space"):
            continue
        for be in blk:
            blk_counts[be.dxftype()] += 1

    dimstyle_names = [ds.dxf.name for ds in doc.dimstyles]
    tstyle_names = [ts.dxf.name for ts in doc.styles]
    forb_ds_pref = tuple(prof.get("forbidden_dimstyle_prefixes") or ())
    forb_ts_pref = tuple(prof.get("forbidden_text_style_prefixes") or ())
    allowed_ds = prof.get("allowed_dimstyles")
    disallowed_dimstyles = [
        n for n in dimstyle_names
        if (forb_ds_pref and n.startswith(forb_ds_pref)) or (allowed_ds is not None and n not in allowed_ds)
    ]
    disallowed_tstyles = [n for n in tstyle_names if forb_ts_pref and n.startswith(forb_ts_pref)]

    # G01: Style Hygiene & Entity Inventory
    g01_pass = len(disallowed_dimstyles) == 0 and len(disallowed_tstyles) == 0
    g01 = {
        "status": "PASS" if g01_pass else "FAIL",
        "disallowed_dimstyles": disallowed_dimstyles,
        "disallowed_text_styles": disallowed_tstyles,
        "dimstyles": dimstyle_names,
        "text_styles": tstyle_names,
        "modelspace_counts": dict(msp_counts),
        "blocks_counts": dict(blk_counts),
    }

    # Optional AutoCAD Core Console readback + live DIMLINEAR test with full native receipt (G04/G05)
    rt_doc: ezdxf.document.Drawing | None = None
    live_doc: ezdxf.document.Drawing | None = None
    audit_rt_status = "NOT RUN"
    rt_receipt: dict[str, Any] | None = None
    live_receipt: dict[str, Any] | None = None
    p1: subprocess.CompletedProcess[str] | None = None
    p2: subprocess.CompletedProcess[str] | None = None

    if dwg_path is not None and not skip_autocad:
        if not accore_exe.exists():
            audit_rt_status = "FAIL_ACCORE_NOT_FOUND"
        else:
            dxf_in_sha = sha256_file(dxf_path) if dxf_path.exists() else ""
            dwg_in_sha = sha256_file(dwg_path) if dwg_path.exists() else None
            fab_layer_set = set(prof.get("closed_fabrication_contour_layers") or ())
            with tempfile.TemporaryDirectory() as td_fallback:
                work_dir = scratch_dir if scratch_dir is not None else Path(td_fallback)
                copy_dwg = work_dir / f"ro_{dwg_path.name}"
                rt_dxf = work_dir / f"{dwg_path.stem}_GATE_RT.dxf"
                scr1 = work_dir / "gate_dxfout.scr"
                live_dwg = work_dir / f"live_{dwg_path.name}"
                live_dxf = work_dir / f"{dwg_path.stem}_LIVE_DIM_RT.dxf"
                scr2 = work_dir / "gate_live_dim.scr"
                guard_sources = list(source_files or []) + [dxf_path, dwg_path]
                assert_no_source_path_alias(
                    guard_sources,
                    write_targets=[copy_dwg, rt_dxf, scr1, live_dwg, live_dxf, scr2, work_dir / "console_g04.txt", work_dir / "console_g05.txt", work_dir / "receipt.json"],
                    write_dirs=[work_dir] if scratch_dir is not None else (),
                )
                work_dir.mkdir(parents=True, exist_ok=True)
                ac_env = os.environ.copy()
                ac_bin = str(accore_exe.parent)
                ac_env["PATH"] = ac_bin + os.pathsep + ac_env.get("PATH", "")

                scr1_cmds = ["_.AUDIT", "_No", "_DXFOUT", str(rt_dxf), "16", "_.QUIT", "_Yes"]
                p1, rt_receipt, out1 = _run_accore_immutable_dwg(
                    accore_exe, dwg_path, copy_dwg, scr1, scr1_cmds, rt_dxf, ac_bin, ac_env
                )
                rt_receipt["cleanup_status"] = "TEMP_AUTO" if scratch_dir is None else "SCRATCH_RETAINED"
                if scratch_dir is not None:
                    log1 = work_dir / "console_g05.txt"
                    log1.write_text(out1, encoding="utf-8")
                    rt_receipt["console_log"] = str(log1)
                if rt_dxf.exists():
                    rt_doc = ezdxf.readfile(rt_dxf)
                    rt_receipt["reconciliation"] = reconcile_native_dxf_docs(
                        doc,
                        rt_doc,
                        fab_layers=fab_layer_set,
                        expected_dim_delta=0,
                        source_dxf_sha256=dxf_in_sha,
                        dwg_input_sha256=str(rt_receipt.get("input_sha256") or dwg_in_sha or ""),
                        output_dxf_sha256=str(rt_receipt.get("output_sha256") or ""),
                    )
                if not _receipt_input_immutable(rt_receipt):
                    audit_rt_status = "FAIL_INPUT_MUTATED"
                elif p1.returncode != 0:
                    audit_rt_status = f"FAIL_RC_{p1.returncode}"
                else:
                    audit_ok = (
                        ("Total errors found 0 fixed 0" in out1)
                        and rt_dxf.exists()
                        and bool(rt_receipt.get("output_sha256"))
                        and _receipt_native_execution_ok(rt_receipt, require_reconciliation=True, expect_live_dim_delta=0)
                    )
                    audit_rt_status = "PASS_0_0" if audit_ok else f"FAIL_AUDIT_RC_{p1.returncode}"

                scr2_cmds = ["_.DIMLINEAR", "0,-45000", "1000,-45000", "500,-44600", "_DXFOUT", str(live_dxf), "16", "_.QUIT", "_Yes"]
                p2, live_receipt, out2 = _run_accore_immutable_dwg(
                    accore_exe, dwg_path, live_dwg, scr2, scr2_cmds, live_dxf, ac_bin, ac_env
                )
                live_receipt["cleanup_status"] = "TEMP_AUTO" if scratch_dir is None else "SCRATCH_RETAINED"
                if scratch_dir is not None:
                    log2 = work_dir / "console_g04.txt"
                    log2.write_text(out2, encoding="utf-8")
                    live_receipt["console_log"] = str(log2)
                if live_dxf.exists():
                    live_doc = ezdxf.readfile(live_dxf)
                    live_receipt["reconciliation"] = reconcile_native_dxf_docs(
                        rt_doc or doc,
                        live_doc,
                        fab_layers=fab_layer_set,
                        expected_dim_delta=1,
                        source_dxf_sha256=dxf_in_sha,
                        dwg_input_sha256=str(live_receipt.get("input_sha256") or dwg_in_sha or ""),
                        output_dxf_sha256=str(live_receipt.get("output_sha256") or ""),
                        peer_audit_output_sha256=str(rt_receipt.get("output_sha256") or ""),
                        require_distinct_from_audit=True,
                    )
                if scratch_dir is not None:
                    (work_dir / "receipt.json").write_text(
                        json.dumps(
                            {
                                "profile_id": profile_id,
                                "dxf_path": str(dxf_path),
                                "dxf_sha256": dxf_in_sha or None,
                                "dwg_path": str(dwg_path),
                                "dwg_sha256": dwg_in_sha,
                                "g05_audit_dxfout": rt_receipt,
                                "g04_live_dimlinear": live_receipt,
                            },
                            indent=2,
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )

    def _check_header(target_doc: ezdxf.document.Drawing) -> dict[str, Any]:
        exp = dict(prof.get("header_expectations") or {})
        mm = {}
        for k, ev in exp.items():
            av = target_doc.header.get(k, "")
            if isinstance(ev, (int, float)) and isinstance(av, (int, float)):
                if abs(float(av) - float(ev)) > 1e-6:
                    mm[k] = {"actual": av, "expected": ev}
            elif av != ev:
                mm[k] = {"actual": av, "expected": ev}
        return mm

    # G02: Profile-Bound Header & Style Consistency
    dxf_hdr_mm = _check_header(doc)
    rt_hdr_mm = _check_header(rt_doc) if rt_doc is not None else {}
    rt_disallowed_ds = (
        [
            d.dxf.name for d in rt_doc.dimstyles
            if (forb_ds_pref and d.dxf.name.startswith(forb_ds_pref)) or (allowed_ds is not None and d.dxf.name not in allowed_ds)
        ]
        if rt_doc is not None else []
    )
    g02_pass = (len(dxf_hdr_mm) == 0) and (len(rt_hdr_mm) == 0) and (len(rt_disallowed_ds) == 0)
    g02 = {
        "status": "PASS" if g02_pass else "FAIL",
        "dxf_header_mismatches": dxf_hdr_mm,
        "roundtrip_header_mismatches": rt_hdr_mm,
        "roundtrip_disallowed_dimstyles": rt_disallowed_ds,
    }

    # G03: Profile-Aware DIM Override Classification (DOCUMENTED vs UNJUSTIFIED)
    ov_pol = prof.get("dim_override_policy") or {}
    allow_txt_res = [re.compile(rx) for rx in (ov_pol.get("allow_text_override_regexes") or [])]
    allowed_dstyle = set(int(g) for g in (ov_pol.get("allowed_dstyle_gcodes") or []))
    forbidden_dstyle = set(int(g) for g in (ov_pol.get("forbidden_dstyle_gcodes") or []))
    exp_used_ds = prof.get("expected_used_dimstyles")

    def _audit_dims(target_doc: ezdxf.document.Drawing, check_mtext: bool = False) -> dict[str, int]:
        counts = {
            "total": 0,
            "documented_text_overrides": 0,
            "unjustified_text_overrides": 0,
            "override_hiding_mismatch": 0,
            "documented_dstyle_dims": 0,
            "unjustified_dstyle_dims": 0,
            "wrong_dimstyle": 0,
            "missing_block": 0,
            "nonuniform_mtext": 0,
        }
        live_exp = prof.get("live_dimlinear_expectations") if check_mtext else None
        for d in target_doc.modelspace().query("DIMENSION"):
            counts["total"] += 1
            if exp_used_ds is not None and d.dxf.get("dimstyle", "") not in exp_used_ds:
                counts["wrong_dimstyle"] += 1
            raw_t = getattr(d.dxf, "text", "<>")
            if raw_t not in ("", "<>"):
                if any(rx.match(raw_t) for rx in allow_txt_res):
                    counts["documented_text_overrides"] += 1
                else:
                    counts["unjustified_text_overrides"] += 1
                    if "<>" not in raw_t:
                        counts["override_hiding_mismatch"] += 1
            ov_map = extract_dstyle_overrides(d)
            if ov_map:
                unjust = [k for k in ov_map if (k in forbidden_dstyle) or (k not in allowed_dstyle)]
                if unjust:
                    counts["unjustified_dstyle_dims"] += 1
                else:
                    counts["documented_dstyle_dims"] += 1
            g = d.dxf.get("geometry", "")
            if not g or g not in target_doc.blocks:
                counts["missing_block"] += 1
            elif live_exp is not None:
                for be in target_doc.blocks.get(g):
                    if be.dxftype() == "MTEXT":
                        if (
                            abs(float(be.dxf.get("char_height", 0.0)) - float(live_exp["mtext_height"])) > 0.1
                            or be.dxf.get("color") != int(live_exp["mtext_color"])
                            or be.dxf.get("style") != live_exp["mtext_style"]
                        ):
                            counts["nonuniform_mtext"] += 1
        return counts

    dxf_dim_stats = _audit_dims(doc, check_mtext=False)
    rt_dim_stats = _audit_dims(rt_doc, check_mtext=True) if rt_doc is not None else None
    g03_pass = (
        dxf_dim_stats["unjustified_text_overrides"] == 0
        and dxf_dim_stats["override_hiding_mismatch"] == 0
        and dxf_dim_stats["unjustified_dstyle_dims"] == 0
        and dxf_dim_stats["wrong_dimstyle"] == 0
        and dxf_dim_stats["missing_block"] == 0
        and (
            rt_dim_stats is None or (
                rt_dim_stats["unjustified_text_overrides"] == 0
                and rt_dim_stats["override_hiding_mismatch"] == 0
                and rt_dim_stats["unjustified_dstyle_dims"] == 0
                and rt_dim_stats["wrong_dimstyle"] == 0
                and rt_dim_stats["missing_block"] == 0
                and rt_dim_stats["nonuniform_mtext"] == 0
            )
        )
    )
    g03 = {
        "status": "PASS" if g03_pass else "FAIL",
        "dxf_dim_audit": dxf_dim_stats,
        "roundtrip_dim_audit": rt_dim_stats,
    }

    # G04: Native AutoCAD Live DIMLINEAR Smoke (NOT RUN unless actually executed)
    if dwg_path is None or skip_autocad:
        g04 = {"status": "NOT RUN", "reason": "NO_DWG" if dwg_path is None else "SKIP_AUTOCAD_FLAG"}
        g04_ok = True
    else:
        live_info: dict[str, Any] = {"found": False}
        g04_ok = False
        live_exp = prof.get("live_dimlinear_expectations")
        if live_doc is not None:
            cands = [
                de for de in live_doc.modelspace().query("DIMENSION")
                if abs(de.dxf.defpoint2.y - (-45000.0)) < 1.0 and abs(de.dxf.defpoint3.y - (-45000.0)) < 1.0
            ]
            if cands:
                ld = cands[-1]
                lblk = live_doc.blocks.get(ld.dxf.get("geometry", ""))
                mts = [be for be in lblk if be.dxftype() == "MTEXT"] if lblk else []
                sols = [be for be in lblk if be.dxftype() == "SOLID"] if lblk else []
                l_ov = [k for k in extract_dstyle_overrides(ld) if (k in forbidden_dstyle) or (k not in allowed_dstyle)]
                mt0 = mts[0] if mts else None
                live_info = {
                    "found": True,
                    "dimstyle": ld.dxf.get("dimstyle"),
                    "layer": ld.dxf.get("layer"),
                    "color": ld.dxf.get("color", 256),
                    "actual_measurement": round(float(ld.dxf.get("actual_measurement", -1.0)), 4),
                    "mtext_plain": mt0.plain_text() if mt0 else None,
                    "mtext_height": round(float(mt0.dxf.get("char_height", 0.0)), 3) if mt0 else None,
                    "mtext_color": mt0.dxf.get("color") if mt0 else None,
                    "mtext_style": mt0.dxf.get("style") if mt0 else None,
                    "solid_arrow_count": len(sols),
                    "solid_arrow_colors": sorted({int(s.dxf.get("color", 256)) for s in sols}),
                    "unjustified_dstyle_overrides": l_ov,
                }
                base_live_ok = (
                    abs(live_info["actual_measurement"] - 1000.0) < 1e-3
                    and live_info["mtext_plain"] == "1000"
                    and len(l_ov) == 0
                )
                if live_exp is not None:
                    base_live_ok = (
                        base_live_ok
                        and live_info["dimstyle"] == live_exp["dimstyle"]
                        and live_info["layer"] == live_exp["layer"]
                        and live_info["color"] == 256
                        and abs((live_info["mtext_height"] or 0.0) - float(live_exp["mtext_height"])) < 0.1
                        and live_info["mtext_color"] == int(live_exp["mtext_color"])
                        and live_info["mtext_style"] == live_exp["mtext_style"]
                        and live_info["solid_arrow_count"] >= 2
                        and live_info["solid_arrow_colors"] == [int(live_exp["arrow_color"])]
                    )
                g04_ok = (
                    base_live_ok
                    and _receipt_native_execution_ok(live_receipt, require_reconciliation=True, expect_live_dim_delta=1)
                    and (p2 is not None and p2.returncode == 0)
                    and (rt_receipt is not None and live_receipt is not None and live_receipt.get("input_sha256") == rt_receipt.get("input_sha256"))
                )
        g04 = {"status": "PASS" if g04_ok else "FAIL", **live_info, "native_receipt": live_receipt}

    # G05: UTF-8 Preservation & Native AutoCAD AUDIT (explicitly separates DXF UTF-8 from native AUDIT)
    q_local = [
        e.dxf.text if e.dxftype() == "TEXT" else (e.plain_text() if hasattr(e, "plain_text") else "")
        for e in msp if e.dxftype() in ("TEXT", "MTEXT")
    ]
    q_hits_local = [s for s in q_local if "?" in s]
    if dwg_path is None or skip_autocad:
        g05_ok = len(q_hits_local) == 0
        g05 = {
            "status": "PASS" if g05_ok else "FAIL",
            "dxf_utf8_status": "PASS" if g05_ok else "FAIL",
            "native_audit_status": "NOT RUN",
            "question_mark_count": len(q_hits_local),
            "samples": q_hits_local[:10],
        }
    else:
        q_hits_rt: list[str] = []
        if rt_doc is not None:
            for e in rt_doc.modelspace():
                if e.dxftype() in ("TEXT", "MTEXT"):
                    s = e.dxf.text if e.dxftype() == "TEXT" else (e.plain_text() if hasattr(e, "plain_text") else "")
                    if "?" in s:
                        q_hits_rt.append(s)
        g05_ok = (
            (audit_rt_status == "PASS_0_0")
            and _receipt_native_execution_ok(rt_receipt, require_reconciliation=True, expect_live_dim_delta=0)
            and (p1 is not None and p1.returncode == 0)
            and (rt_doc is not None)
            and len(q_hits_local) == 0
            and len(q_hits_rt) == 0
        )
        g05 = {
            "status": "PASS" if g05_ok else "FAIL",
            "dxf_utf8_status": "PASS" if len(q_hits_local) == 0 else "FAIL",
            "native_audit_status": audit_rt_status,
            "roundtrip_question_mark_count": len(q_hits_rt),
            "samples": q_hits_rt[:10],
            "native_receipt": rt_receipt,
        }

    # G06: Geometry Role Classification & Role-Scoped Contour Integrity
    role_counts: collections.Counter[str] = collections.Counter()
    open_fab_count = 0
    bulge_err_count = 0
    for e in msp.query("LWPOLYLINE"):
        role = _classify_lwpolyline_role(str(e.dxf.layer), prof)
        role_counts[role] += 1
        pts_xy = list(e.get_points("xy"))
        if role == "CLOSED_FABRICATION_CONTOUR" and (not e.closed or len(pts_xy) < 3):
            open_fab_count += 1
        if role in ("CLOSED_FABRICATION_CONTOUR", "OPEN_STRUCTURAL_PROFILE"):
            try:
                sample_lwpolyline_bulge_safe(e)
            except Exception:
                bulge_err_count += 1
    g06_ok = open_fab_count == 0 and bulge_err_count == 0
    g06 = {
        "status": "PASS" if g06_ok else "FAIL",
        "lwpolyline_role_counts": dict(role_counts),
        "open_fabrication_contour_count": open_fab_count,
        "bulge_sample_errors": bulge_err_count,
    }

    # G07: Source Traceability & Fingerprint-First Identity Verification
    source_records: list[dict[str, Any]] = []
    if source_map_path is not None:
        source_records = _extract_source_records(json.loads(source_map_path.read_text(encoding="utf-8")))

    id_pol = prof.get("identity_policy") or {}
    req_dwg_h = bool(id_pol.get("require_exact_dwg_handle", False))
    fab_layers = set(prof.get("closed_fabrication_contour_layers", []))

    if source_map_path is None:
        g07_ok = True
        g07 = {"status": "NOT RUN", "reason": "NO_SOURCE_MAP"}
    else:
        z1_dups = {
            k: v for k, v in collections.Counter(
                r.get("part_code", "")
                for r in source_records
                if str(r.get("panel", "")).startswith("Z1_") and r.get("part_code")
            ).items()
            if v > 1
        }
        color_err = 0
        missing_ent = 0
        missing_dwg_h = 0
        fp_mismatches = 0
        fp_verified = 0
        rt_fps: dict[str, set[str]] = collections.defaultdict(set)
        if rt_doc is not None:
            for e in rt_doc.modelspace():
                if e.dxftype() == "LWPOLYLINE" and (not fab_layers or e.dxf.layer in fab_layers):
                    rt_fps[compute_geometry_fingerprint(e)].add(e.dxf.handle)

        for r in source_records:
            h = r.get("handle", "")
            ent = msp.entitydb.get(h) if h else None
            if ent is None:
                missing_ent += 1
                continue
            fp = compute_geometry_fingerprint(ent)
            rec_fp = r.get("geometry_fingerprint")
            if rec_fp and rec_fp != fp:
                fp_mismatches += 1
            else:
                fp_verified += 1
            if used_thk_colors and ent.dxf.layer in fab_layers:
                tag = r.get("thickness_tag", "")
                exp_aci = used_thk_colors.get(tag)
                if exp_aci is not None and ent.dxf.color != exp_aci:
                    color_err += 1
            if rt_doc is not None:
                matched_handles = rt_fps.get(fp, set())
                dh = r.get("dwg_handle", "")
                if not matched_handles:
                    rt_ent = rt_doc.entitydb.get(dh) if dh else None
                    if rt_ent is not None and rt_ent.dxftype() == ent.dxftype() and str(rt_ent.dxf.get("layer", "")) == str(ent.dxf.get("layer", "")):
                        p_dxf = list(ent.get_points("xy"))
                        p_rt = list(rt_ent.get_points("xy"))
                        if bool(ent.closed) == bool(rt_ent.closed) and len(p_dxf) == len(p_rt):
                            max_v_err = max((abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(p_dxf, p_rt)), default=0.0)
                            if max_v_err <= 0.01:
                                matched_handles = {dh}
                if not matched_handles:
                    fp_mismatches += 1
                elif req_dwg_h:
                    if not dh or dh not in matched_handles:
                        missing_dwg_h += 1

        g07_ok = (
            len(z1_dups) == 0
            and color_err == 0
            and missing_ent == 0
            and fp_mismatches == 0
            and missing_dwg_h == 0
        )
        g07 = {
            "status": "PASS" if g07_ok else "FAIL",
            "source_record_count": len(source_records),
            "identity_mode": "HANDLE_AND_FINGERPRINT" if req_dwg_h else "FINGERPRINT_FIRST",
            "fingerprint_verified_count": fp_verified,
            "fingerprint_mismatch_count": fp_mismatches,
            "zone1_duplicate_part_codes": z1_dups,
            "fabrication_color_thickness_mismatches": color_err,
            "missing_dxf_entities": missing_ent,
            "missing_or_mismatched_dwg_handles": missing_dwg_h,
        }

    # G08: Output Isolation & Quarantine Honesty (quarantined items on REVIEW_WITNESS are allowed; only FAIL if on fabrication layer or dishonest claim)
    prov_on_fab: list[dict[str, Any]] = []
    quarantined_witness: list[dict[str, Any]] = []
    source_map_open_gaps: list[dict[str, Any]] = []
    source_map_review_status_count = 0
    for r in source_records:
        rlay = str(r.get("layer", ""))
        hit_fields = []
        for fld in ("authority_status", "source_status", "status", "confidence"):
            val = str(r.get(fld, "")).upper()
            if any(tok in val for tok in _QUARANTINE_TOKENS):
                hit_fields.append((fld, r.get(fld)))
        gaps_list = r.get("open_gaps")
        has_open_gaps_field = isinstance(gaps_list, list) and len(gaps_list) > 0
        has_review_gap_status = any(
            any(tok in str(r.get(fld, "")).upper() for tok in ("REVIEW_WITH_GAPS", "CONFLICT"))
            for fld in ("authority_status", "source_status", "status")
        )
        if has_review_gap_status:
            source_map_review_status_count += 1
        if has_open_gaps_field or has_review_gap_status:
            source_map_open_gaps.append({
                "file": "SOURCE_MAP.json",
                "path": f"suon_parts[{r.get('part_code', '')}]",
                "authority_status": r.get("authority_status"),
                "open_gaps": gaps_list if has_open_gaps_field else [],
            })
        if not hit_fields:
            continue
        item = {"part_code": r.get("part_code"), "layer": rlay, "flags": hit_fields}
        if rlay in fab_layers:
            prov_on_fab.append(item)
        else:
            quarantined_witness.append(item)

    audit_payloads: list[tuple[str, Any]] = []
    for ap in (audit_json_paths or []):
        audit_payloads.append((ap.name, json.loads(ap.read_text(encoding="utf-8"))))
    gap_scan = _collect_audit_gaps(audit_payloads)
    g08_ok = (len(prov_on_fab) == 0) and (len(gap_scan["dishonest_claims"]) == 0)
    g08 = {
        "status": "PASS" if g08_ok else "FAIL",
        "provisional_items_on_fabrication_layers": prov_on_fab,
        "quarantined_witness_items": quarantined_witness,
        "source_map_open_gap_count": len(source_map_open_gaps),
        "source_map_review_status_count": source_map_review_status_count,
        "source_map_gap_samples": source_map_open_gaps[:15],
        "dishonest_audit_claims": gap_scan["dishonest_claims"],
    }

    # Source Immutability check (Core C02/C09)
    if not source_files:
        src_immut = {"status": "NOT RUN", "files": []}
    else:
        immut_rows = []
        immut_ok = True
        manifest_norm = {str(Path(k)): v for k, v in (source_manifest or {}).items()}
        for sf in source_files:
            k_str = str(sf)
            sha_b = src_hashes_before.get(k_str)
            sha_a = sha256_file(sf) if sf.exists() else None
            unchanged = (sha_b is not None) and (sha_b == sha_a)
            exp_m = manifest_norm.get(k_str)
            man_ok = (exp_m is None) or (sha_a == exp_m)
            if not (unchanged and man_ok):
                immut_ok = False
            immut_rows.append({
                "path": k_str,
                "sha256_before": sha_b,
                "sha256_after": sha_a,
                "unchanged": unchanged,
                "manifest_match": man_ok,
            })
        src_immut = {"status": "PASS" if immut_ok else "FAIL", "files": immut_rows}

    # G09: Claim-Level Matrix & Stale DWG Split-Brain Detection
    dxf_sha = sha256_file(dxf_path) if dxf_path.exists() else None
    dwg_sha = sha256_file(dwg_path) if (dwg_path is not None and dwg_path.exists()) else None
    stale_primary_warn = _detect_stale_primary_dwg(dwg_path, dwg_sha)

    g07_ok_eff = True if g07["status"] == "NOT RUN" else g07_ok
    src_immut_ok_eff = True if src_immut["status"] == "NOT RUN" else (src_immut["status"] == "PASS")
    native_incomplete = (g04["status"] != "PASS") or (g05.get("native_audit_status") not in ("PASS", "PASS_0_0"))
    all_technical_pass = all([g01_pass, g02_pass, g03_pass, g04_ok, g05_ok, g06_ok, g07_ok_eff, g08_ok, src_immut_ok_eff])
    open_gap_count = len(gap_scan["open_gaps"]) + len(quarantined_witness) + len(source_map_open_gaps)
    combined_gap_samples = (gap_scan["open_gaps"] + source_map_open_gaps)[:15]
    max_pres = "COMPLETE" if (all_technical_pass and open_gap_count == 0 and stale_primary_warn is None and not native_incomplete) else "PARTIAL"
    max_auth = "VERIFIED" if max_pres == "COMPLETE" else "REVIEW_WITH_GAPS"
    claimed_norm = claimed_status.upper()
    g09_ok = (claimed_norm != "COMPLETE") or (max_pres == "COMPLETE")
    g09 = {
        "status": "PASS" if g09_ok else "FAIL",
        "claimed_status": claimed_norm,
        "max_permitted_presentation_status": max_pres,
        "max_permitted_authority_status": max_auth,
        "native_verification_incomplete": native_incomplete,
        "open_gap_count": open_gap_count,
        "open_gap_samples": combined_gap_samples,
        "stale_primary_dwg_warning": stale_primary_warn,
    }

    gates = {
        "G01_CLEAN_STYLES_AND_COUNTS": g01,
        "G02_HEADER_DIMSTYLE_SYNC": g02,
        "G03_DIM_UNIFORMITY_AND_ZERO_OVERRIDES": g03,
        "G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE": g04,
        "G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8": g05,
        "G06_STRUCTURAL_CONTOUR_INTEGRITY": g06,
        "G07_SOURCE_TRACEABILITY_AND_HANDLE_SYNC": g07,
        "G08_PROVISIONAL_ISOLATION_AND_QCVN_HONESTY": g08,
        "G09_CLAIM_LEVEL_MATRIX": g09,
    }
    overall_pass = all(v["status"] in ("PASS", "SKIP", "NOT RUN") for v in gates.values()) and src_immut_ok_eff
    if not overall_pass:
        summary_verdict = "FAIL"
    elif open_gap_count > 0 or stale_primary_warn is not None or native_incomplete:
        summary_verdict = "PARTIAL_WITH_OPEN_GAPS"
    else:
        summary_verdict = "VERIFIED_COMPLETE"

    status_buckets = {
        "verified_pass_gates": [k for k, v in gates.items() if v["status"] == "PASS"],
        "failed_gates": [k for k, v in gates.items() if v["status"] == "FAIL"],
        "skipped_gates": [k for k, v in gates.items() if v["status"] == "SKIP"],
        "not_run_gates": [k for k, v in gates.items() if v["status"] == "NOT RUN"],
        "quarantined_open_gap_count": open_gap_count,
    }
    return {
        "ruleset_status": "REVIEW_ONLY_CANDIDATE",
        "profile_id": profile_id,
        "overall_pass": overall_pass,
        "summary_verdict": summary_verdict,
        "status_buckets": status_buckets,
        "source_immutability": src_immut,
        "dxf_path": str(dxf_path),
        "dxf_sha256": dxf_sha,
        "dwg_path": str(dwg_path) if dwg_path else None,
        "dwg_sha256": dwg_sha,
        "gates": gates,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="3-Tier Zero-Defect CAD Gate Runner (G01-G09)")
    ap.add_argument("--dxf", type=Path, required=True)
    ap.add_argument("--dwg", type=Path, default=None)
    ap.add_argument("--source-map", type=Path, default=None)
    ap.add_argument("--audit-json", type=Path, action="append", default=[])
    ap.add_argument("--profile", default="GENERIC_MARINE_2D")
    ap.add_argument("--source-file", type=Path, action="append", default=[])
    ap.add_argument("--source-manifest", type=Path, default=None)
    ap.add_argument("--claimed-status", choices=["PARTIAL", "COMPLETE"], default="PARTIAL")
    ap.add_argument("--skip-autocad", action="store_true")
    ap.add_argument("--scratch-dir", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    manifest_dict = json.loads(args.source_manifest.read_text(encoding="utf-8")) if args.source_manifest else None
    rep = run_universal_cad_gates(
        dxf_path=args.dxf,
        dwg_path=args.dwg,
        source_map_path=args.source_map,
        audit_json_paths=args.audit_json,
        profile=args.profile,
        source_files=args.source_file,
        source_manifest=manifest_dict,
        claimed_status=args.claimed_status,
        skip_autocad=args.skip_autocad,
        scratch_dir=args.scratch_dir,
    )
    txt_out = json.dumps(rep, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(txt_out, encoding="utf-8")
    print(txt_out)
    return 0 if rep["overall_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

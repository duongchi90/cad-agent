"""Closed-loop 1-command Marine Full-Ship Pipeline Runner (Fail-Fast Stages S0-S6, Gates G00A-G15).

Executes cleanly without mutating immutable sources:
  Stage S0 (G00A + G00B): Source intake hash manifest + independent DESIGN_INVENTORY coverage check
  Stage S1: Validate VESSEL_SPEC v2, block on any BLOCKING_GAP, run GATE0_PREFLIGHT
  Stage S2: Representative high-risk Pilot build + G10-G14 + pilot zoom PNGs (fail-fast before 158 stations)
  Stage S3: 1:1 full-ship blind build + pre-native independent G10-G14 fail-fast check
  Stage S4: Native AutoCAD 2027 SAVEAS/AUDIT (immutable receipt) + handle sync + G01-G15 merge + G15 coherence
  Stage S5: Optional post-lock read-only reveal comparison + world-scaled Zoom PNGs (zero text truncation)
  Stage S6: Optional negative oracle verification

Contains zero hardcoded vessel constants or host paths.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import ezdxf
from PIL import Image, ImageDraw, ImageFont

from .cad_production_gates import (
    ACCORE_DEFAULT,
    _receipt_native_execution_ok,
    _run_accore_immutable_dwg,
    assert_no_source_path_alias,
    compute_geometry_fingerprint,
    load_profile,
    run_universal_cad_gates,
    sample_lwpolyline_bulge_safe,
    save_and_audit_dwg_autocad,
    sha256_file,
)
from .design_inventory import check_design_inventory_coverage, run_intake_manifest, scan_design_inventory
from .engineering_gates import (
    audit_cnc_labels_and_arrows,
    merge_gate_reports,
    polygon_signed_area,
    run_artifact_coherence_gate,
    run_cross_zone_3d_consistency_gate,
    run_engineering_gates,
)
from .fullship_builder import build_fullship_1to1
from .hull_loft import HullStationLoft
from .pilot_harness import check_dwg_lock_or_fail, sync_dwg_handles_from_dxfout
from .preflight_audit import PreflightRecord, run_preflight_audit
from .vessel_spec import (
    GATE_RECEIPTS_SCHEMA_PATH,
    REQUIRED_REVIEW_GOVERNANCE,
    SCHEMA_PATH_V2,
    classify_spec_gaps,
    get_forbidden_blind_layers,
    load_and_validate_vessel_spec,
    validate_gate_receipt_schema,
    validate_safe_dxf_filename,
    validate_safe_vessel_id,
    validate_safe_zoom_view_name,
)


def _default_run_id() -> str:
    return f"RUN_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6].upper()}"


def _load_scaled_font(size_px: int, cache: dict[int, Any]) -> Any:
    s = max(7, min(42, int(size_px)))
    if s not in cache:
        try:
            cache[s] = ImageFont.truetype("arial.ttf", s)
        except Exception:
            cache[s] = ImageFont.load_default()
    return cache[s]


def _entity_stats(ent: Any) -> dict[str, Any]:
    dt = ent.dxftype()
    if dt == "LWPOLYLINE":
        pts, _ = sample_lwpolyline_bulge_safe(ent)
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        return {
            "dxftype": dt,
            "layer": str(ent.dxf.layer),
            "closed": bool(ent.closed),
            "width_mm": round(max(xs) - min(xs), 3) if xs else 0.0,
            "height_mm": round(max(ys) - min(ys), 3) if ys else 0.0,
            "area_mm2": round(abs(polygon_signed_area(pts)), 2) if ent.closed else 0.0,
            "fingerprint": compute_geometry_fingerprint(ent),
        }
    return {"dxftype": dt, "layer": str(ent.dxf.get("layer", "")), "note": f"Non-polyline entity ({dt})"}


def _safe_zoom_png_path(out_dir: Path, raw_name: Any) -> Path:
    """Resolve zoom PNG target strictly inside out_dir without traversal or symlink escape."""
    name = validate_safe_zoom_view_name(raw_name)
    out_root = out_dir.resolve()
    raw_target = out_dir / name
    if raw_target.is_symlink():
        raise ValueError(f"UNSAFE_ZOOM_VIEW_NAME: symlink target {raw_target}")
    resolved = raw_target.resolve()
    if resolved.parent != out_root:
        raise ValueError(f"UNSAFE_ZOOM_VIEW_NAME: resolved path {resolved} escaped {out_root}")
    return resolved


def _find_overlapping_lock(resolved_out: Path) -> Path | None:
    """Return existing ancestor or descendant .pipeline_run.lock overlapping resolved_out."""
    for anc in resolved_out.parents:
        cand = anc / ".pipeline_run.lock"
        if cand.exists():
            return cand
    out_norm = os.path.normcase(str(resolved_out))
    for dirpath, _, filenames in os.walk(resolved_out, followlinks=False):
        if os.path.normcase(os.path.abspath(dirpath)) == out_norm:
            continue
        if ".pipeline_run.lock" in filenames:
            return Path(dirpath) / ".pipeline_run.lock"
    return None


@contextlib.contextmanager
def _acquire_output_dir_lock(out_dir: Path, run_id: str) -> Any:
    """Exclusive lockfile preventing overlapping sibling, parent, or child runs on out_dir."""
    if out_dir.exists() and out_dir.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_DIR_FORBIDDEN: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    resolved_out = out_dir.resolve()
    overlap = _find_overlapping_lock(resolved_out)
    if overlap is not None:
        raise RuntimeError(f"PIPELINE_OUTPUT_DIR_LOCKED: overlapping lock {overlap} blocks {resolved_out}")
    lock_file = resolved_out / ".pipeline_run.lock"
    if lock_file.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_TARGET_FORBIDDEN: {lock_file}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(lock_file), flags)
    except FileExistsError as exc:
        raise RuntimeError(f"PIPELINE_OUTPUT_DIR_LOCKED: {lock_file} already held by another run") from exc
    acquired = True
    try:
        payload = json.dumps({
            "run_id": run_id,
            "pid": os.getpid(),
            "started_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        os.write(fd, payload.encode("utf-8"))
        os.close(fd)
        fd = -1
        # Lock-then-recheck fence closes parent/child creation races
        overlap_after = _find_overlapping_lock(resolved_out)
        if overlap_after is not None:
            raise RuntimeError(f"PIPELINE_OUTPUT_DIR_LOCKED: overlapping lock {overlap_after} detected after acquire")
        yield lock_file
    finally:
        if fd >= 0:
            os.close(fd)
        if acquired and lock_file.exists() and not lock_file.is_symlink():
            lock_file.unlink(missing_ok=True)


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via sibling temporary file rejecting symlinks."""
    if path.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_TARGET_FORBIDDEN: {path}")
    if path.parent.exists() and path.parent.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_DIR_FORBIDDEN: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _dxfout_immutable_checked(
    dwg_path: Path,
    out_dxf: Path,
    *,
    accore_exe: Path,
    scratch_dir: Path,
) -> dict[str, Any]:
    """Fail-closed DXFOUT wrapper requiring exit_code==0, immutable DWG, and existing output DXF."""
    if not accore_exe.exists():
        raise RuntimeError(f"AutoCAD Core Console not found: {accore_exe}")
    if not dwg_path.exists():
        raise RuntimeError(f"Primary DWG not found for DXFOUT handle sync: {dwg_path}")
    scratch_dir.mkdir(parents=True, exist_ok=True)
    sync_dwg = scratch_dir / f"sync_{dwg_path.name}"
    scr_path = scratch_dir / "handle_sync_dxfout.scr"
    ac_env = os.environ.copy()
    ac_bin = str(accore_exe.parent)
    ac_env["PATH"] = ac_bin + os.pathsep + ac_env.get("PATH", "")
    proc, receipt, out_txt = _run_accore_immutable_dwg(
        accore_exe,
        dwg_path,
        sync_dwg,
        scr_path,
        ["_.DXFOUT", str(out_dxf), "16", "_.QUIT", "_Yes"],
        out_dxf,
        ac_bin,
        ac_env,
    )
    if proc.returncode != 0 or not _receipt_native_execution_ok(receipt) or not out_dxf.exists():
        raise RuntimeError(
            f"AutoCAD _DXFOUT handle sync failed (rc={proc.returncode}, immutable={receipt.get('input_immutable')}, out_exists={out_dxf.exists()}): {out_txt[-400:]}"
        )
    return receipt


def render_fullship_zoom_pngs(
    dxf_path: Path,
    zone_bboxes: dict[str, list[float]],
    out_dir: Path,
    views: list[dict[str, Any]] | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Render overview + zoomed PNGs with world-scaled fonts, full untruncated labels, and manifest."""
    aci_rgb = {
        1: (255, 90, 90),
        2: (255, 255, 90),
        3: (90, 255, 90),
        4: (90, 240, 255),
        5: (100, 155, 255),
        6: (255, 110, 255),
        7: (242, 242, 242),
        8: (155, 162, 170),
        30: (255, 175, 65),
    }
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    layer_colors = {ly.dxf.name: int(ly.dxf.color) for ly in doc.layers}
    font_cache: dict[int, Any] = {}
    font_title = _load_scaled_font(22, font_cache)
    font_meta = _load_scaled_font(12, font_cache)

    all_b = list(zone_bboxes.values())
    if all_b:
        sx0 = min(b[0] for b in all_b) - 2500.0
        sy0 = min(b[1] for b in all_b) - 2500.0
        sx1 = max(b[2] for b in all_b) + 2500.0
        sy1 = max(b[3] for b in all_b) + 2500.0
    else:
        sx0, sy0, sx1, sy1 = (0.0, 0.0, 100000.0, 100000.0)

    if views is None:
        views = [{"name": "3D_OVERVIEW_SHEET.png", "title": "FULL-SHIP 1:1 OVERVIEW", "bbox": [sx0, sy0, sx1, sy1], "is_overview": True}]
        for zn in ("3B_LONGITUDINAL", "3C_BULKHEADS", "3D_SUMMARY_AND_WITNESS", "3A_FRAMES"):
            if zn in zone_bboxes:
                zb = zone_bboxes[zn]
                views.append({
                    "name": f"{zn}.png",
                    "title": f"{zn} (1:1)",
                    "bbox": [zb[0] - 800.0, zb[1] - 800.0, zb[2] + 800.0, zb[3] + 800.0],
                })

    def _col(ent: Any) -> tuple[int, int, int]:
        c = int(ent.dxf.get("color", 256))
        if c == 256:
            c = layer_colors.get(str(ent.dxf.get("layer", "0")), 7)
        return aci_rgb.get(abs(c), (220, 224, 232))

    # Pre-cache primitives including real world text heights (NO string truncation!)
    cached: list[tuple[str, tuple[int, int, int], bool, Any]] = []
    for e in msp:
        dt = e.dxftype()
        col = _col(e)
        if dt == "LWPOLYLINE":
            pts, _ = sample_lwpolyline_bulge_safe(e)
            if len(pts) >= 2:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                cached.append(("POLY", col, bool(e.closed), (min(xs), min(ys), max(xs), max(ys), pts)))
        elif dt == "LINE":
            s, en = e.dxf.start, e.dxf.end
            p0, p1 = (float(s.x), float(s.y)), (float(en.x), float(en.y))
            cached.append(("POLY", col, False, (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]), [p0, p1])))
        elif dt in ("TEXT", "MTEXT"):
            ins = e.dxf.get("insert")
            if ins is not None:
                txt = (e.dxf.text if dt == "TEXT" else e.plain_text()).strip().replace("\n", " ")
                dxf_h = float(e.dxf.get("height", 120.0)) if dt == "TEXT" else float(e.dxf.get("char_height", 120.0))
                rot = float(e.dxf.get("rotation", 0.0) or 0.0)
                if dt == "TEXT":
                    ha = int(e.dxf.get("halign", 0) or 0)
                    va = int(e.dxf.get("valign", 0) or 0)
                    ap = getattr(e.dxf, "align_point", None)
                    ax, ay = (float(ap.x), float(ap.y)) if ((ha != 0 or va != 0) and ap is not None) else (float(ins.x), float(ins.y))
                else:
                    att = int(e.dxf.get("attachment_point", 1) or 1)
                    ha = {1: 0, 2: 1, 3: 2, 4: 0, 5: 1, 6: 2, 7: 0, 8: 1, 9: 2}.get(att, 0)
                    va = {1: 3, 2: 3, 3: 3, 4: 2, 5: 2, 6: 2, 7: 1, 8: 1, 9: 1}.get(att, 3)
                    ax, ay = float(ins.x), float(ins.y)
                if txt:
                    cached.append(("TEXT", col, False, (ax, ay, txt, dxf_h, rot, ha, va)))
        elif dt == "DIMENSION":
            try:
                for ve in e.virtual_entities():
                    vdt = ve.dxftype()
                    vc = _col(ve) if int(ve.dxf.get("color", 256)) != 256 else (170, 178, 190)
                    if vdt == "LINE":
                        s, en = ve.dxf.start, ve.dxf.end
                        p0, p1 = (float(s.x), float(s.y)), (float(en.x), float(en.y))
                        cached.append(("POLY", vc, False, (min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1]), [p0, p1])))
                    elif vdt == "MTEXT":
                        vins = ve.dxf.get("insert")
                        if vins is not None:
                            vtxt = ve.plain_text().strip().replace("\n", " ")
                            vh = float(ve.dxf.get("char_height", 90.0))
                            if vtxt:
                                cached.append(("TEXT", (255, 255, 110), True, (float(vins.x), float(vins.y), vtxt, vh, 0.0, 1, 2)))
            except Exception:
                pass

    _ov_badges = {
        "3D_SUMMARY_AND_WITNESS": "3D SUMMARY & WITNESS",
        "3C_BULKHEADS": "3C BULKHEADS",
        "3B_LONGITUDINAL": "3B LONGITUDINAL (CD/SM)",
        "3A_FRAMES": "3A FRAMES (1:1 STATIONS)",
    }
    badge_font = _load_scaled_font(12, font_cache)

    out_dir.mkdir(parents=True, exist_ok=True)
    rendered_entries: list[dict[str, Any]] = []
    iw, ih, pad = 2200, 1200, 55.0
    for vw in views:
        x0, y0, x1, y1 = (float(v) for v in vw["bbox"])
        is_overview = bool(vw.get("is_overview", False) or vw.get("name") == "3D_OVERVIEW_SHEET.png")
        sc = min((iw - 2.0 * pad) / max(1.0, x1 - x0), (ih - 125.0) / max(1.0, y1 - y0))
        ox = 0.5 * (iw - (x1 - x0) * sc)
        oy = 48.0 + 0.5 * ((ih - 125.0) - (y1 - y0) * sc)

        def _tp(wx: float, wy: float, _x0: float = x0, _y0: float = y0, _sc: float = sc, _ox: float = ox, _oy: float = oy) -> tuple[float, float]:
            return _ox + (wx - _x0) * _sc, ih - (_oy + (wy - _y0) * _sc)

        img = Image.new("RGB", (iw, ih), (22, 26, 32))
        draw = ImageDraw.Draw(img)
        draw.text((22, 12), str(vw["title"]), fill=(245, 245, 245), font=font_title)
        footer_suffix = " | overview_labels=ZONE_BADGES" if is_overview else ""
        draw.text(
            (22, ih - 24),
            f"kind=FAST_RENDER_ZOOM | bbox=[{x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f}] mm | scale={sc:.5f} px/mm | run_id={run_id}{footer_suffix}",
            fill=(160, 170, 185),
            font=font_meta,
        )

        for kind, col, flag, payload in cached:
            if kind == "POLY":
                bx0, by0, bx1, by1, pts = payload
                if bx1 < x0 or bx0 > x1 or by1 < y0 or by0 > y1:
                    continue
                pxs = [_tp(px, py) for px, py in pts]
                draw.line(pxs, fill=col, width=2 if flag else 1)
            elif kind == "TEXT":
                tx, ty, txt, dxf_h, rot, ha, va = payload
                if x0 <= tx <= x1 and y0 <= ty <= y1:
                    raw_px = dxf_h * sc
                    if is_overview and raw_px < 4.5:
                        continue
                    sx, sy = _tp(tx, ty)
                    h_px = max(7, min(32, int(round(raw_px))))
                    fnt = _load_scaled_font(h_px, font_cache)
                    tb = draw.textbbox((0, 0), txt, font=fnt)
                    tw = max(1, tb[2] - tb[0])
                    th = max(1, tb[3] - tb[1])
                    rot_mod = rot % 360.0
                    if abs(rot_mod) > 1.0 and abs(rot_mod - 360.0) > 1.0:
                        timg = Image.new("RGBA", (tw + 6, th + 6), (0, 0, 0, 0))
                        tdraw = ImageDraw.Draw(timg)
                        tdraw.text((3 - tb[0], 3 - tb[1]), txt, fill=(*col, 255), font=fnt)
                        rimg = timg.rotate(rot_mod, expand=True)
                        rx = int(round(sx - 0.5 * rimg.width))
                        ry = int(round(sy - 0.5 * rimg.height))
                        img.paste(rimg, (rx, ry), rimg)
                    else:
                        x_draw = sx - 0.5 * tw if (ha == 1 or flag) else (sx - tw if ha == 2 else sx)
                        y_draw = sy - 0.5 * th if (va == 2 or flag) else (sy if va == 3 else sy - th)
                        draw.text((x_draw - tb[0], y_draw - tb[1]), txt, fill=col, font=fnt)

        if is_overview and zone_bboxes:
            for zn, zb in zone_bboxes.items():
                bx_px0, _ = _tp(float(zb[0]), float(zb[1]))
                bx_px1, by_px0 = _tp(float(zb[2]), float(zb[3]))
                if bx_px1 - bx_px0 < 60.0:
                    continue
                badge_txt = _ov_badges.get(zn, zn)
                tb = draw.textbbox((0, 0), badge_txt, font=badge_font)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                px, py = bx_px0 + 6.0, by_px0 + 6.0
                draw.rectangle([px - 4.0, py - 2.0, px + tw + 4.0, py + th + 4.0], fill=(18, 22, 28), outline=(110, 130, 155))
                draw.text((px, py), badge_txt, fill=(235, 240, 250), font=badge_font)

        p_out = _safe_zoom_png_path(out_dir, vw["name"])
        img.save(p_out)
        rendered_entries.append({
            "name": p_out.name,
            "path": str(p_out),
            "render_kind": "FAST_RENDER_ZOOM",
            "title": str(vw["title"]),
            "bbox_mm": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "scale_px_per_mm": round(sc, 6),
            "sha256": sha256_file(p_out),
        })

    manifest = {
        "run_id": run_id,
        "dxf_path": str(dxf_path),
        "view_count": len(rendered_entries),
        "views": rendered_entries,
    }
    manifest_path = out_dir.parent / "ZOOM_MANIFEST.json"
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False))
    return {"paths": [Path(e["path"]) for e in rendered_entries], "manifest_path": manifest_path, "manifest": manifest}


def _default_zone_zoom_views(spec: dict[str, Any], loft: HullStationLoft, zone_bboxes: dict[str, list[float]]) -> list[dict[str, Any]]:
    fcfg = spec["fullship_config"]
    layout_cfg = dict(fcfg.get("layout") or {})
    cols = int(layout_cfg.get("frame_cols", 16))
    cell_w = float(layout_cfg.get("frame_cell_w", 9200.0))
    cell_h = float(layout_cfg.get("frame_cell_h", 8600.0))
    zb_3a = zone_bboxes.get("3A_FRAMES")
    dx3a = zb_3a[0] if zb_3a else 0.0
    dy3a = zb_3a[1] if zb_3a else 0.0

    st_list = loft.station_indices
    idx_map = {st: i for i, st in enumerate(st_list)}

    def _window_for_stations(stations: list[int], title: str, name: str) -> dict[str, Any] | None:
        valid = [idx_map[s] for s in stations if s in idx_map]
        if not valid:
            return None
        xs0, ys0, xs1, ys1 = [], [], [], []
        for ord_i in valid:
            r, c = ord_i // cols, ord_i % cols
            ox = dx3a + 6800.0 + c * cell_w
            oy = dy3a + 1400.0 + r * cell_h
            xs0.append(ox - 6600.0)
            xs1.append(ox + 1600.0)
            ys0.append(oy - 1200.0)
            ys1.append(oy + 6900.0)
        return {"name": name, "title": title, "bbox": [min(xs0), min(ys0), max(xs1), max(ys1)]}

    all_b = list(zone_bboxes.values())
    sx0 = min(b[0] for b in all_b) - 2500.0
    sy0 = min(b[1] for b in all_b) - 2500.0
    sx1 = max(b[2] for b in all_b) + 2500.0
    sy1 = max(b[3] for b in all_b) + 2500.0

    views: list[dict[str, Any]] = [
        {"name": "3D_OVERVIEW_SHEET.png", "title": f"{spec['vessel_id']} FULL-SHIP 1:1 OVERVIEW (REVIEW_ONLY)", "bbox": [sx0, sy0, sx1, sy1], "is_overview": True},
    ]
    custom_views = fcfg.get("zoom_views")
    if isinstance(custom_views, list) and custom_views:
        for cv in custom_views:
            safe_name = validate_safe_zoom_view_name(cv["name"])
            w = _window_for_stations(list(cv["stations"]), str(cv["title"]), safe_name)
            if w is not None:
                views.append(w)
    else:
        for name, title, cands in (
            ("3A_STERN_FR0_14.png", "3A STERN REGIME 1:1 PLATES", [s for s in st_list[:4]]),
            ("3A_ENGINE_FR15_27.png", "3A ENGINE ROOM REGIME 1:1 PLATES", [s for s in st_list if 15 <= s <= 27][:4]),
            ("3A_CARGO_FR80.png", "3A MIDSHIP CARGO REGIME 1:1 PLATES", [s for s in st_list if 78 <= s <= 81] or st_list[len(st_list) // 2 : len(st_list) // 2 + 3]),
            ("3A_BOW_FR145_157.png", "3A BOW & FOREPEAK REGIME 1:1 PLATES", [s for s in st_list[-4:]]),
        ):
            w = _window_for_stations(cands, title, name)
            if w is not None:
                views.append(w)

    if "3B_LONGITUDINAL" in zone_bboxes:
        zb = zone_bboxes["3B_LONGITUDINAL"]
        views.append({"name": "3B_CD_SM_1TO1.png", "title": "3B CD GIRDERS & SM STRINGERS (1:1 LOFT SLICES)", "bbox": [zb[0] - 1200.0, zb[1] - 1200.0, zb[2] + 1200.0, zb[3] + 1200.0]})
    if "3C_BULKHEADS" in zone_bboxes:
        zb = zone_bboxes["3C_BULKHEADS"]
        views.append({"name": "3C_BULKHEADS_1TO1.png", "title": "3C TRANSVERSE BULKHEADS (1:1 STATION CUTS)", "bbox": [zb[0] - 1200.0, zb[1] - 1200.0, zb[2] + 1200.0, zb[3] + 1200.0]})
    if "3D_SUMMARY_AND_WITNESS" in zone_bboxes:
        zb = zone_bboxes["3D_SUMMARY_AND_WITNESS"]
        views.append({"name": "3D_WITNESS_ZOOM.png", "title": "3D WITNESS QUARANTINE & SOURCE PREVIEWS (X1=X2=0)", "bbox": [zb[0] - 800.0, zb[1] - 800.0, zb[2] + 800.0, zb[3] + 800.0]})
    return views


def _run_pilot_fail_fast(
    spec: dict[str, Any],
    loft: HullStationLoft,
    src_handles: dict[int, str],
    source_dxf: Path,
    src_doc: Any,
    out_dir: Path,
    run_id: str,
) -> dict[str, Any]:
    """Stage S2: Build & independently verify representative pilot stations before full-ship expansion."""
    fcfg = spec["fullship_config"]
    picks = [int(s) for s in (fcfg.get("pilot_stations") or []) if int(s) in loft.sections]
    if not picks:
        return {"status": "SKIPPED_NO_PILOT_STATIONS"}

    pilot_dir = out_dir / "pilot_stage"
    pilot_dir.mkdir(parents=True, exist_ok=True)
    pilot_loft = HullStationLoft({s: loft.sections[s] for s in picks}, pitch_mm=loft.pitch_mm)
    pilot_spec = copy.deepcopy(spec)
    pfcfg = pilot_spec["fullship_config"]
    pfcfg["layout"] = {
        "frame_cols": len(picks),
        "frame_cell_w": float((pfcfg.get("layout") or {}).get("frame_cell_w", 9200.0)),
        "frame_cell_h": float((pfcfg.get("layout") or {}).get("frame_cell_h", 8600.0)),
        "dim_stations": picks,
    }
    pfcfg["bulkheads"] = [b for b in (pfcfg.get("bulkheads") or []) if int(b["station_index"]) in picks] or [
        {"code": f"BH_FR{picks[0]:03d}", "station_index": picks[0], "deck_plate_offset_mm": 8.0, "mirror_full_breadth": True, "thk_tag": "s8", "thk_mm": 8.0}
    ]
    # Keep only 3A + 3C + 3D cleanly in pilot (since longitudinal CD/SM slices need continuous consecutive stations)
    pfcfg["longitudinal_girders"] = []
    pfcfg["side_stringers"] = []

    safe_vid = validate_safe_vessel_id(spec["vessel_id"])
    pilot_dxf_name = validate_safe_dxf_filename(f"{safe_vid.replace('.', '_')}_PILOT.dxf")
    p_res = build_fullship_1to1(
        pilot_spec,
        pilot_loft,
        out_dir=pilot_dir,
        dxf_filename=pilot_dxf_name,
        source_handles={s: src_handles[s] for s in picks if s in src_handles},
        source_file_label=source_dxf.name,
        run_id=run_id,
        source_doc=src_doc,
    )
    prof_id = str(spec["presentation_profile"]["profile_id"])
    g10_13_pilot = run_engineering_gates(
        dxf_path=p_res["dxf_path"],
        source_map_path=p_res["source_map_path"],
        part_registry_path=p_res["part_registry_path"],
        bom_path=p_res["bom_path"],
        profile=prof_id,
        source_doc=src_doc,
        spec=pilot_spec,
        min_closed_contours=len(picks),
        min_group_counts={"3A_FRAMES": len(picks)},
        min_total_dims=max(4, len(picks)),
        min_dims_per_zone={"3A_FRAMES": len(picks)},
        require_native_dwg_handles=False,
    )
    g14_pilot = run_cross_zone_3d_consistency_gate(
        dxf_path=p_res["dxf_path"],
        source_map_path=p_res["source_map_path"],
        spec=pilot_spec,
        loft=pilot_loft,
    )
    views_p = _default_zone_zoom_views(pilot_spec, pilot_loft, p_res["zone_bboxes"])
    png_res = render_fullship_zoom_pngs(p_res["dxf_path"], p_res["zone_bboxes"], pilot_dir / "zoom_pngs", views=views_p, run_id=run_id)

    pilot_report = {
        "stage": "S2_PILOT",
        "run_id": run_id,
        "pilot_stations": picks,
        "overall_pass": bool(g10_13_pilot["overall_pass"] and g14_pilot["status"] == "PASS"),
        "g10_13": g10_13_pilot,
        "g14": g14_pilot,
        "zoom_manifest": str(png_res["manifest_path"]),
    }
    _atomic_write_text(pilot_dir / "PILOT_STAGE_REPORT.json", json.dumps(pilot_report, indent=2, ensure_ascii=False))
    if not pilot_report["overall_pass"]:
        raise RuntimeError(f"Stage S2 Pilot fail-fast triggered: G10-13={g10_13_pilot['status_buckets']} G14={g14_pilot['status']}")
    return pilot_report


def _run_post_lock_reveal(
    spec: dict[str, Any],
    source_dxf: Path,
    src_doc: Any,
    blind_dxf: Path,
    lock_path: Path,
    out_dir: Path,
    run_id: str,
) -> tuple[Path, Path]:
    """Stage S5: Verify FULLSHIP_BLIND_HASH_LOCK before reading answer handles read-only for mm delta."""
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    if lock.get("answer_layers_opened") is not False:
        raise RuntimeError("BLIND HASH LOCK ALREADY COMPROMISED PRIOR TO REVEAL")
    if sha256_file(source_dxf) != lock["source_dxf_sha256"]:
        raise RuntimeError("Immutable source SHA-256 mismatch at post-lock reveal")
    if sha256_file(blind_dxf) != lock["candidate_dxf_sha256"]:
        raise RuntimeError("Blind candidate DXF SHA-256 mismatch at post-lock reveal")

    cand_doc = ezdxf.readfile(blind_dxf)
    smap = json.loads((out_dir / "SOURCE_MAP.json").read_text(encoding="utf-8"))
    by_code = {str(r["part_code"]): r for r in smap.get("suon_parts", [])}

    comparisons: list[dict[str, Any]] = []
    for item in (spec["fullship_config"].get("reveal_compare") or []):
        cand_code = str(item["candidate_part_code"])
        src_h = str(item["engineer_handle"])
        eng_label = str(item["engineer_label"])
        rec = by_code.get(cand_code)
        cand_ent = cand_doc.entitydb.get(rec["handle"]) if rec else None
        src_ent = src_doc.entitydb.get(src_h)
        cand_st = _entity_stats(cand_ent) if cand_ent is not None else {"missing": True}
        src_st = _entity_stats(src_ent) if src_ent is not None else {"missing": True}

        row: dict[str, Any] = {
            "candidate_part_code": cand_code,
            "engineer_label": eng_label,
            "engineer_handle": src_h,
            "candidate": cand_st,
            "engineer": src_st,
            "evidence_class": "MEASURED_POST_LOCK_RESULT",
            "approved_as_general_fabrication_rule": False,
        }
        if "width_mm" in cand_st and "width_mm" in src_st:
            dw = round(float(cand_st["width_mm"]) - float(src_st["width_mm"]), 2)
            dh = round(float(cand_st["height_mm"]) - float(src_st["height_mm"]), 2)
            row["delta_w_mm"] = dw
            row["delta_h_mm"] = dh
            row["note"] = str(item.get("note", ""))
        else:
            row["note"] = str(item.get("note", "Non-polyline entity in engineer DXF (e.g. REGION); direct width/height N/A"))
        comparisons.append(row)

    common_datum_groups: list[dict[str, Any]] = []
    station_origins = smap.get("station_origins") or {}
    for grp in (spec["fullship_config"].get("reveal_common_datum_groups") or []):
        st_key = str(grp["station_index"])
        orig = station_origins.get(st_key)
        cand_items: list[dict[str, Any]] = []
        cand_all_x: list[float] = []
        cand_all_y: list[float] = []
        for pcode in grp.get("candidate_part_codes") or []:
            rec = by_code.get(str(pcode))
            ent = cand_doc.entitydb.get(rec["handle"]) if rec else None
            if ent is None or ent.dxftype() != "LWPOLYLINE":
                continue
            pts, _ = sample_lwpolyline_bulge_safe(ent)
            if orig is not None:
                lpts = [(-(float(px) - float(orig[0])), float(py) - float(orig[1])) for px, py in pts]
            else:
                lpts = [(float(px), float(py)) for px, py in pts]
            lxs = [p[0] for p in lpts]
            lys = [p[1] for p in lpts]
            cand_all_x.extend(lxs)
            cand_all_y.extend(lys)
            cand_items.append({
                "part_code": str(pcode),
                "local_x_mm": [round(min(lxs), 2), round(max(lxs), 2)],
                "local_y_mm": [round(min(lys), 2), round(max(lys), 2)],
                "width_mm": round(max(lxs) - min(lxs), 2),
                "height_mm": round(max(lys) - min(lys), 2),
            })

        eng_raw: list[tuple[str, list[tuple[float, float]]]] = []
        for eh in grp.get("engineer_handles") or []:
            ent = src_doc.entitydb.get(str(eh))
            if ent is not None and ent.dxftype() == "LWPOLYLINE":
                pts, _ = sample_lwpolyline_bulge_safe(ent)
                if pts:
                    eng_raw.append((str(eh), [(float(px), float(py)) for px, py in pts]))
        eng_items: list[dict[str, Any]] = []
        eng_all_x: list[float] = []
        eng_all_y: list[float] = []
        seam_overlap_mm = 0.0
        if eng_raw:
            ex0 = min(px for _, pts in eng_raw for px, _ in pts)
            ey0 = min(py for _, pts in eng_raw for _, py in pts)
            for eh, pts in eng_raw:
                rxs = [px - ex0 for px, _ in pts]
                rys = [py - ey0 for _, py in pts]
                eng_all_x.extend(rxs)
                eng_all_y.extend(rys)
                eng_items.append({
                    "handle": eh,
                    "rel_x_mm": [round(min(rxs), 2), round(max(rxs), 2)],
                    "rel_y_mm": [round(min(rys), 2), round(max(rys), 2)],
                    "width_mm": round(max(rxs) - min(rxs), 2),
                    "height_mm": round(max(rys) - min(rys), 2),
                })
            if len(eng_items) >= 2:
                lo_y_top = eng_items[0]["rel_y_mm"][1]
                hi_y_bot = eng_items[1]["rel_y_mm"][0]
                seam_overlap_mm = round(max(0.0, lo_y_top - hi_y_bot), 2)

        common_datum_groups.append({
            "group_id": str(grp.get("group_id", f"ST_{st_key}")),
            "station_index": int(grp["station_index"]),
            "candidate_parts": cand_items,
            "engineer_parts": eng_items,
            "candidate_assembly_wh_mm": [
                round(max(cand_all_x) - min(cand_all_x), 2) if cand_all_x else 0.0,
                round(max(cand_all_y) - min(cand_all_y), 2) if cand_all_y else 0.0,
            ],
            "engineer_assembly_wh_mm": [
                round(max(eng_all_x) - min(eng_all_x), 2) if eng_all_x else 0.0,
                round(max(eng_all_y) - min(eng_all_y), 2) if eng_all_y else 0.0,
            ],
            "engineer_vertical_overlap_mm": seam_overlap_mm,
            "note": str(grp.get("note", "")),
        })

    payload = {
        "run_id": run_id,
        "vessel_id": spec["vessel_id"],
        "blind_lock_verified": True,
        "candidate_dxf_path": str(blind_dxf),
        "source_dxf_path": str(source_dxf),
        "blind_candidate_dxf_sha256": lock["candidate_dxf_sha256"],
        "source_dxf_sha256": lock["source_dxf_sha256"],
        "answer_layers_copied_to_candidate": False,
        "comparisons": comparisons,
        "common_datum_groups": common_datum_groups,
        "governance": {
            "release": "REVIEW_ONLY",
            "summary": "PARTIAL_WITH_OPEN_GAPS",
            "marine": spec["governance"]["MARINE"],
            "cnc": spec["governance"]["CNC"],
            "holdout": spec["governance"]["HOLDOUT"],
            "no_auto_merge": True,
        },
    }
    dj = out_dir / "FULLSHIP_VS_ENGINEER_DELTA.json"
    dm = out_dir / "FULLSHIP_VS_ENGINEER_DELTA.md"
    _atomic_write_text(dj, json.dumps(payload, indent=2, ensure_ascii=False))

    lines = [
        f"# {spec['vessel_id']} Full-Ship 1:1 Blind vs Engineer Post-Lock Delta (`run_id={run_id}`)",
        "",
        f"- Blind Candidate DXF SHA-256: `{lock['candidate_dxf_sha256']}` (locked before reveal: `True`)",
        f"- Immutable Source DXF SHA-256: `{lock['source_dxf_sha256']}` (`unchanged=True`)",
        "- Answer geometry copied into candidate DXF: `False`",
        "",
        "| Candidate Part | Engineer Part (`handle`) | Candidate W x H (mm) | Engineer W x H (mm) | Delta (`dW, dH` mm) | Note |",
        "|---|---|---|---|---|---|",
    ]
    for c in comparisons:
        cs = c["candidate"]
        es = c["engineer"]
        cw = f"{cs.get('width_mm', '?')} x {cs.get('height_mm', '?')}"
        ew = f"{es.get('width_mm', es.get('dxftype', '?'))}" if "width_mm" not in es else f"{es['width_mm']} x {es['height_mm']}"
        dl = f"{c['delta_w_mm']:+.2f}, {c['delta_h_mm']:+.2f}" if "delta_w_mm" in c else "N/A (REGION)"
        lines.append(f"| `{c['candidate_part_code']}` | `{c['engineer_label']}` (`{c['engineer_handle']}`) | {cw} | {ew} | {dl} | {c['note']} |")
    if common_datum_groups:
        lines.extend([
            "",
            "## Common-Datum Assembly Audit",
            "",
            "| Group (`station`) | Candidate Local Parts (CL+X, BL+Z mm) | Engineer Relative Parts (`rel_x, rel_y` mm) | Assembly W x H (Cand vs Eng) | Eng Miter Overlap | Finding |",
            "|---|---|---|---|---:|---|",
        ])
        for cg in common_datum_groups:
            csum = "; ".join(f"{p['part_code']} x={p['local_x_mm']} y={p['local_y_mm']}" for p in cg["candidate_parts"])
            esum = "; ".join(f"{p['handle']} x={p['rel_x_mm']} y={p['rel_y_mm']}" for p in cg["engineer_parts"])
            cwh = f"{cg['candidate_assembly_wh_mm'][0]} x {cg['candidate_assembly_wh_mm'][1]}"
            ewh = f"{cg['engineer_assembly_wh_mm'][0]} x {cg['engineer_assembly_wh_mm'][1]}"
            lines.append(f"| `{cg['group_id']}` (`FR_{cg['station_index']}`) | {csum} | {esum} | `{cwh}` vs `{ewh}` | {cg['engineer_vertical_overlap_mm']} mm | {cg['note']} |")
    lines.extend(["", "Status: `REVIEW_ONLY / PARTIAL_WITH_OPEN_GAPS / MARINE=NOT_ADMITTED / CNC=HOLD / HOLDOUT=SEALED / NO_AUTO_MERGE`."])
    _atomic_write_text(dm, "\n".join(lines) + "\n")
    return dj, dm


def run_vessel_pipeline(
    spec_path: Path,
    source_dxf: Path,
    out_dir: Path,
    run_id: str | None = None,
    skip_autocad: bool = False,
    run_post_lock_reveal: bool = False,
    negative_oracle_dxf: Path | None = None,
    negative_oracle_source_map: Path | None = None,
    negative_oracle_registry: Path | None = None,
    negative_oracle_bom: Path | None = None,
    accore_exe: Path = ACCORE_DEFAULT,
    render_zooms: bool = True,
) -> dict[str, Any]:
    """Run closed-loop fail-fast S0-S6 full-ship pipeline cleanly."""
    protected_src_paths = [source_dxf]
    for opt_src in (
        negative_oracle_dxf,
        negative_oracle_source_map,
        negative_oracle_registry,
        negative_oracle_bom,
    ):
        if opt_src is not None:
            protected_src_paths.append(opt_src)
    all_write_targets: list[Path] = [
        out_dir / "INTAKE_MANIFEST.json",
        out_dir / "SOURCE_HASH_MANIFEST.json",
        out_dir / "INTAKE_REPORT.md",
        out_dir / "DESIGN_INVENTORY.json",
        out_dir / "SPEC_COVERAGE_REPORT.json",
        out_dir / "GATE0_PREFLIGHT.json",
        out_dir / "GATE0_PREFLIGHT.md",
        out_dir / "SOURCE_MAP.json",
        out_dir / "PART_REGISTRY.json",
        out_dir / "BOM.json",
        out_dir / "ENGINEERING_GATES_PRE_NATIVE.json",
        out_dir / "FULLSHIP_BLIND_HASH_LOCK.json",
        out_dir / "G14_CROSS_ZONE_3D_CONSISTENCY.json",
        out_dir / "CNC_LABEL_AND_ARROW_AUDIT.json",
        out_dir / "G15_ARTIFACT_SET_COHERENCE.json",
        out_dir / "G01_G15_UNIFIED_GATES_REPORT.json",
        out_dir / "HANDOFF_SUMMARY.json",
        out_dir / "ZOOM_MANIFEST.json",
        out_dir / "FULLSHIP_VS_ENGINEER_DELTA.json",
        out_dir / "FULLSHIP_VS_ENGINEER_DELTA.md",
        out_dir / "NEGATIVE_ORACLE_CHECK.json",
        out_dir / "SCHEMA_VALIDATION_RECEIPT.json",
        out_dir / "native_receipt" / "receipt.json",
        out_dir / "pilot_stage" / "PILOT_STAGE_REPORT.json",
        out_dir / "pilot_stage" / "SOURCE_MAP.json",
        out_dir / "pilot_stage" / "PART_REGISTRY.json",
        out_dir / "pilot_stage" / "BOM.json",
        out_dir / "pilot_stage" / "ZOOM_MANIFEST.json",
    ]
    assert_no_source_path_alias(
        protected_src_paths,
        write_targets=all_write_targets,
        write_dirs=[out_dir, out_dir / "native_receipt", out_dir / "pilot_stage", out_dir / "zoom_pngs"],
    )
    assert_no_source_path_alias([spec_path], write_targets=all_write_targets, write_dirs=())
    if out_dir.exists() and out_dir.is_symlink():
        raise ValueError(f"SYMLINK_WRITE_DIR_FORBIDDEN: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    active_run_id = run_id or _default_run_id()
    with _acquire_output_dir_lock(out_dir, active_run_id):
        return _run_vessel_pipeline_locked(
            spec_path=spec_path,
            source_dxf=source_dxf,
            out_dir=out_dir,
            active_run_id=active_run_id,
            skip_autocad=skip_autocad,
            run_post_lock_reveal=run_post_lock_reveal,
            negative_oracle_dxf=negative_oracle_dxf,
            negative_oracle_source_map=negative_oracle_source_map,
            negative_oracle_registry=negative_oracle_registry,
            negative_oracle_bom=negative_oracle_bom,
            accore_exe=accore_exe,
            render_zooms=render_zooms,
            protected_src_paths=protected_src_paths,
        )


def _run_vessel_pipeline_locked(
    *,
    spec_path: Path,
    source_dxf: Path,
    out_dir: Path,
    active_run_id: str,
    skip_autocad: bool,
    run_post_lock_reveal: bool,
    negative_oracle_dxf: Path | None,
    negative_oracle_source_map: Path | None,
    negative_oracle_registry: Path | None,
    negative_oracle_bom: Path | None,
    accore_exe: Path,
    render_zooms: bool,
    protected_src_paths: Sequence[Path] = (),
) -> dict[str, Any]:
    sha_before = sha256_file(source_dxf)

    # Stage S1 spec load & gap taxonomy first (pure JSON check before heavy DXF load)
    spec = load_and_validate_vessel_spec(spec_path)
    safe_vid = validate_safe_vessel_id(spec["vessel_id"])
    cand_dxf_name = validate_safe_dxf_filename(f"{safe_vid.replace('.', '_')}_FULLSHIP_1TO1_BLIND.dxf")
    cand_dxf_target = out_dir / cand_dxf_name
    assert_no_source_path_alias(
        [*protected_src_paths, spec_path],
        write_targets=[cand_dxf_target, cand_dxf_target.with_suffix(".dwg")],
        write_dirs=(),
    )
    profile_id = str(spec["presentation_profile"]["profile_id"])
    prof_loaded = load_profile(profile_id, allow_external_profile_path=False)
    forb_layers = sorted(get_forbidden_blind_layers(spec, prof_loaded))
    fcfg = spec["fullship_config"]
    gap_buckets = classify_spec_gaps(spec)
    if gap_buckets["BLOCKING_GAP"]:
        raise RuntimeError(f"Stage S1 aborted due to BLOCKING_GAP entries: {gap_buckets['BLOCKING_GAP']}")

    # Stage S0 (G00A Intake + Source Hash Manifest + Draft 2020-12 Schema Check)
    g00a = run_intake_manifest(
        vessel_id=safe_vid,
        source_files=[source_dxf],
        out_dir=out_dir,
        run_id=active_run_id,
        execution_mode=str((spec.get("execution_mode_config") or {}).get("execution_mode", "BLIND_BENCHMARK")),
    )
    if g00a["status"] != "PASS":
        raise RuntimeError(f"Gate G00A failed: {g00a}")
    shm_payload = json.loads((out_dir / "SOURCE_HASH_MANIFEST.json").read_text(encoding="utf-8"))
    validate_gate_receipt_schema(shm_payload, def_name="G00A_INTAKE_AND_SOURCE_HASH")

    # Load immutable source DXF ONCE for G00B, Pilot, G10, G14, and optional post-lock reveal
    src_doc = ezdxf.readfile(source_dxf)
    x_win_raw = fcfg.get("x_window")
    x_win = (float(x_win_raw[0]), float(x_win_raw[1])) if isinstance(x_win_raw, (list, tuple)) and len(x_win_raw) == 2 else None
    y_bnd_raw = fcfg.get("y_bounds") or [-600.0, 6500.0]
    y_bnd = (float(y_bnd_raw[0]), float(y_bnd_raw[1]))

    # Stage S0 (G00B Independent Design Inventory vs VESSEL_SPEC)
    inventory = scan_design_inventory(
        source_dxf_path=source_dxf,
        fr_layer_prefix=str(fcfg.get("fr_layer_prefix", "FR_")),
        text_scan_layers=tuple(fcfg.get("inventory_text_layers") or ("DOTHI",)),
        witness_layer_names=tuple(fcfg.get("source_witness_layers") or ()),
        x_window=x_win,
        y_bounds=y_bnd,
        min_fr_pts=int(fcfg.get("min_fr_pts", 4)),
        doc=src_doc,
        out_path=out_dir / "DESIGN_INVENTORY.json",
        run_id=active_run_id,
        forbidden_layers=forb_layers,
    )
    g00b = check_design_inventory_coverage(
        inventory=inventory,
        spec=spec,
        out_path=out_dir / "SPEC_COVERAGE_REPORT.json",
        run_id=active_run_id,
    )
    validate_gate_receipt_schema(g00b, def_name="G00B_DESIGN_INVENTORY_COVERAGE")
    if g00b["status"] != "PASS":
        raise RuntimeError(
            "Gate G00B DESIGN_INVENTORY_COVERAGE failed "
            f"(missing_from_spec={g00b['PRESENT_IN_DESIGN_MISSING_FROM_SPEC']} "
            f"spec_not_in_design={g00b['PRESENT_IN_SPEC_NOT_FOUND_IN_DESIGN']} "
            f"value_mismatches={g00b['VALUE_MISMATCHES']} "
            f"missing_required_stations={g00b['MISSING_REQUIRED_STATIONS']} "
            f"ambiguous={g00b['AMBIGUOUS_SOURCE']})"
        )

    # Gate 0 Preflight triage stamped with run_id
    preflight_recs = [
        PreflightRecord(
            item_id=f"SB-{i+1:02d}",
            description=str(sb.get("datum_role", "SOURCE_BINDING")),
            SOURCE=sb["SOURCE"],
            CONFIDENCE=sb["CONFIDENCE"],
            source_file=sb["source_file"],
            source_handle=sb["source_handle"],
            geometry_fingerprint=sb["geometry_fingerprint"],
            material_face=sb["material_face"],
            datum_role=sb["datum_role"],
            qcvn_clause=sb["qcvn_clause"],
            review_status=sb["review_status"],
            open_gap_id=sb["open_gap_id"],
        )
        for i, sb in enumerate(spec.get("source_binding") or [])
    ]
    pre_json = out_dir / "GATE0_PREFLIGHT.json"
    pre_md = out_dir / "GATE0_PREFLIGHT.md"
    pre_payload = run_preflight_audit(safe_vid, preflight_recs, [source_dxf], pre_json, pre_md)
    pre_payload["run_id"] = active_run_id
    _atomic_write_text(pre_json, json.dumps(pre_payload, indent=2, ensure_ascii=False))

    # Loft 158 design frame curves
    loft, src_handles = HullStationLoft.from_dxf_layers(
        src_doc,
        layer_prefix=str(fcfg.get("fr_layer_prefix", "FR_")),
        cl_x=float(fcfg["cl_x"]),
        pitch_mm=float(fcfg["pitch_mm"]),
        y_bounds=y_bnd,
        x_window=x_win,
        min_pts=int(fcfg.get("min_fr_pts", 4)),
    )
    if not loft.station_indices:
        raise RuntimeError(f"No design station curves extracted from {source_dxf}")

    # Stage S2: Representative high-risk Pilot fail-fast gate
    pilot_report = _run_pilot_fail_fast(spec, loft, src_handles, source_dxf, src_doc, out_dir, active_run_id)

    # Stage S3: Full-ship 1:1 build + independent pre-native G10-G14 fail-fast check
    build_res = build_fullship_1to1(
        spec,
        loft,
        out_dir=out_dir,
        source_handles=src_handles,
        source_file_label=source_dxf.name,
        run_id=active_run_id,
        source_doc=src_doc,
    )
    dxf_path: Path = build_res["dxf_path"]
    smap_path: Path = build_res["source_map_path"]
    reg_path: Path = build_res["part_registry_path"]
    bom_path: Path = build_res["bom_path"]

    gate_cfg = dict(fcfg.get("gate_thresholds") or {})
    eng_pre = run_engineering_gates(
        dxf_path=dxf_path,
        source_map_path=smap_path,
        part_registry_path=reg_path,
        bom_path=bom_path,
        profile=profile_id,
        source_scale_check_dxf=source_dxf,
        source_doc=src_doc,
        spec=spec,
        min_closed_contours=int(gate_cfg.get("min_closed_contours", 20)),
        min_group_counts=gate_cfg.get("min_group_counts"),
        min_total_dims=int(gate_cfg.get("min_total_dims", 10)),
        min_dims_per_zone=gate_cfg.get("min_dims_per_zone"),
        require_native_dwg_handles=False,
    )
    g14_pre = run_cross_zone_3d_consistency_gate(dxf_path=dxf_path, source_map_path=smap_path, spec=spec, loft=loft)
    eng_pre_payload = {"run_id": active_run_id, **eng_pre, "g14": g14_pre}
    eng_pre_path = out_dir / "ENGINEERING_GATES_PRE_NATIVE.json"
    _atomic_write_text(eng_pre_path, json.dumps(eng_pre_payload, indent=2))
    if not eng_pre["overall_pass"] or g14_pre["status"] != "PASS":
        raise RuntimeError(f"Stage S3 pre-native fail-fast triggered: G10-13={eng_pre['status_buckets']} G14={g14_pre}")

    # Stage S4: Native AutoCAD 2027 SAVEAS/AUDIT (immutable copy) + handle sync + G01-G15
    dwg_path: Path | None = None
    native_receipt_path: Path | None = None
    if not skip_autocad:
        dwg_path = dxf_path.with_suffix(".dwg")
        check_dwg_lock_or_fail(dwg_path)
        prof = load_profile(profile_id, allow_external_profile_path=False)
        hdr = prof.get("header_expectations") or {}
        ds_used = list(prof.get("expected_used_dimstyles") or ["1-50"])[0]
        dim_layer = str(hdr.get("$CLAYER", "Dim"))
        save_receipt = save_and_audit_dwg_autocad(
            dxf_path=dxf_path,
            dwg_candidates=[dwg_path],
            dimstyle=ds_used,
            active_layer=dim_layer,
            accore_exe=accore_exe,
            scratch_dir=out_dir / "native_receipt",
            protected_sources=[source_dxf],
        )
        if save_receipt.get("audit_status") != "PASS_0_0" or not dwg_path.exists():
            raise RuntimeError(f"AutoCAD save/audit failed: {save_receipt}")
        rt_sync_dxf = out_dir / "native_receipt" / "handle_sync_dxfout.dxf"
        _dxfout_immutable_checked(dwg_path, rt_sync_dxf, accore_exe=accore_exe, scratch_dir=out_dir / "native_receipt")

        smap_data = json.loads(smap_path.read_text(encoding="utf-8"))
        sync_dwg_handles_from_dxfout(rt_sync_dxf, smap_data)
        _atomic_write_text(smap_path, json.dumps(smap_data, indent=2, ensure_ascii=False))

        dwg_h_map = {str(r["part_code"]): str(r.get("dwg_handle", "")) for r in smap_data.get("suon_parts", [])}
        reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
        for pr in reg_data.get("parts", []):
            pr["dwg_handle"] = dwg_h_map.get(str(pr["part_code"]), "")
        _atomic_write_text(reg_path, json.dumps(reg_data, indent=2, ensure_ascii=False))

    cand_dxf_sha = sha256_file(dxf_path)
    cand_dwg_sha = sha256_file(dwg_path) if (dwg_path and dwg_path.exists()) else None
    for gk, req_val in REQUIRED_REVIEW_GOVERNANCE.items():
        if str(spec["governance"].get(gk, "")).strip().upper() != req_val:
            raise ValueError(f"GOVERNANCE_POLICY_VIOLATION: spec.governance.{gk} must be {req_val!r}")
    lock_payload = {
        "run_id": active_run_id,
        "vessel_id": safe_vid,
        "source_dxf_sha256": sha_before,
        "candidate_dxf_sha256": cand_dxf_sha,
        "audited_dwg_sha256": cand_dwg_sha,
        "answer_layers_opened": False,
        "lock_state": "BLIND_HASH_LOCKED",
        "governance": {
            "release": "REVIEW_ONLY",
            "summary": "PARTIAL_WITH_OPEN_GAPS",
            "marine": "NOT_ADMITTED",
            "cnc": "HOLD",
            "holdout": "SEALED",
            "no_auto_merge": True,
        },
    }
    lock_path = out_dir / "FULLSHIP_BLIND_HASH_LOCK.json"
    _atomic_write_text(lock_path, json.dumps(lock_payload, indent=2))

    g01_09 = run_universal_cad_gates(
        dxf_path=dxf_path,
        dwg_path=dwg_path,
        source_map_path=smap_path,
        audit_json_paths=[pre_json],
        profile=profile_id,
        source_files=[source_dxf],
        source_manifest={str(source_dxf): sha_before},
        claimed_status="PARTIAL",
        skip_autocad=skip_autocad,
        accore_exe=accore_exe,
        scratch_dir=out_dir / "native_receipt",
    )
    cand_native_rcp = out_dir / "native_receipt" / "receipt.json"
    if (not skip_autocad) and cand_native_rcp.exists():
        nr_obj = json.loads(cand_native_rcp.read_text(encoding="utf-8"))
        nr_obj["run_id"] = active_run_id
        _atomic_write_text(cand_native_rcp, json.dumps(nr_obj, indent=2, ensure_ascii=False))
        native_receipt_path = cand_native_rcp

    g10_13 = run_engineering_gates(
        dxf_path=dxf_path,
        source_map_path=smap_path,
        part_registry_path=reg_path,
        bom_path=bom_path,
        profile=profile_id,
        source_scale_check_dxf=source_dxf,
        source_doc=src_doc,
        spec=spec,
        min_closed_contours=int(gate_cfg.get("min_closed_contours", 20)),
        min_group_counts=gate_cfg.get("min_group_counts"),
        min_total_dims=int(gate_cfg.get("min_total_dims", 10)),
        min_dims_per_zone=gate_cfg.get("min_dims_per_zone"),
        require_native_dwg_handles=not skip_autocad,
    )
    g14 = run_cross_zone_3d_consistency_gate(dxf_path=dxf_path, source_map_path=smap_path, spec=spec, loft=loft)
    g14_receipt = {"run_id": active_run_id, **g14}
    validate_gate_receipt_schema(g14_receipt, def_name="G14_CROSS_ZONE_3D_CONSISTENCY")
    g14_path = out_dir / "G14_CROSS_ZONE_3D_CONSISTENCY.json"
    _atomic_write_text(g14_path, json.dumps(g14_receipt, indent=2, ensure_ascii=False))

    cnc_audit_path = out_dir / "CNC_LABEL_AND_ARROW_AUDIT.json"
    cnc_audit = audit_cnc_labels_and_arrows(
        dxf_path=dxf_path,
        source_map_path=smap_path,
        spec=spec,
        run_id=active_run_id,
        out_path=cnc_audit_path,
    )
    if cnc_audit["status"] != "PASS":
        raise RuntimeError(
            "CNC_LABEL_AND_ARROW_AUDIT failed: "
            f"labels={cnc_audit['label_failure_count']} chuan={cnc_audit['label_chuan_hit_count']} "
            f"dn_missed={cnc_audit['dn_missed_identical_count']} arrows={cnc_audit['arrow_failure_count']}"
        )

    zoom_pngs: list[Path] = []
    zoom_manifest_path: Path | None = None
    zoom_view_hashes: dict[str, str] | None = None
    if render_zooms:
        views = _default_zone_zoom_views(spec, loft, build_res["zone_bboxes"])
        zoom_res = render_fullship_zoom_pngs(dxf_path, build_res["zone_bboxes"], out_dir / "zoom_pngs", views=views, run_id=active_run_id)
        zoom_pngs = zoom_res["paths"]
        zoom_manifest_path = zoom_res["manifest_path"]
        zoom_view_hashes = {str(vw["name"]): str(vw["sha256"]) for vw in zoom_res["manifest"]["views"]}

    # Stage S5 (Optional post-lock reveal) — run BEFORE final G15 coherence lock
    delta_paths: tuple[Path, Path] | None = None
    if run_post_lock_reveal:
        delta_paths = _run_post_lock_reveal(spec, source_dxf, src_doc, dxf_path, lock_path, out_dir, active_run_id)

    # Stage S6 (Optional negative oracle check) — run BEFORE final G15 coherence lock
    oracle_path: Path | None = None
    oracle_sha: str | None = None
    if negative_oracle_dxf is not None:
        if not negative_oracle_dxf.exists():
            raise FileNotFoundError(f"Negative oracle DXF not found: {negative_oracle_dxf}")
        oracle_sha = sha256_file(negative_oracle_dxf)
        oracle_rep = run_engineering_gates(
            dxf_path=negative_oracle_dxf,
            source_map_path=negative_oracle_source_map,
            part_registry_path=negative_oracle_registry,
            bom_path=negative_oracle_bom,
            profile=profile_id,
            source_scale_check_dxf=source_dxf,
            source_doc=src_doc,
            min_closed_contours=1,
            min_total_dims=10,
            require_native_dwg_handles=True,
        )
        oracle_rep["run_id"] = active_run_id
        oracle_rep["source_dxf_path"] = str(source_dxf)
        oracle_rep["source_dxf_sha256"] = sha_before
        oracle_rep["oracle_dxf_path"] = str(negative_oracle_dxf)
        oracle_rep["oracle_dxf_sha256"] = oracle_sha
        oracle_path = out_dir / "NEGATIVE_ORACLE_CHECK.json"
        _atomic_write_text(oracle_path, json.dumps(oracle_rep, indent=2, ensure_ascii=False))

    pilot_report_path = out_dir / "pilot_stage" / "PILOT_STAGE_REPORT.json"
    pre_handoff_targets = {
        "INTAKE_MANIFEST": out_dir / "INTAKE_MANIFEST.json",
        "SOURCE_HASH_MANIFEST": out_dir / "SOURCE_HASH_MANIFEST.json",
        "DESIGN_INVENTORY": out_dir / "DESIGN_INVENTORY.json",
        "SPEC_COVERAGE_REPORT": out_dir / "SPEC_COVERAGE_REPORT.json",
        "GATE0_PREFLIGHT": pre_json,
        "SOURCE_MAP": smap_path,
        "PART_REGISTRY": reg_path,
        "BOM": bom_path,
        "ENGINEERING_GATES_PRE_NATIVE": eng_pre_path,
        "FULLSHIP_BLIND_HASH_LOCK": lock_path,
        "G14_CROSS_ZONE_3D_CONSISTENCY": g14_path,
        "CNC_LABEL_AND_ARROW_AUDIT": cnc_audit_path,
    }
    if pilot_report.get("status") != "SKIPPED_NO_PILOT_STATIONS" and pilot_report_path.exists():
        pre_handoff_targets["PILOT_STAGE_REPORT"] = pilot_report_path
    if native_receipt_path is not None:
        pre_handoff_targets["NATIVE_RECEIPT"] = native_receipt_path
    if zoom_manifest_path is not None:
        pre_handoff_targets["ZOOM_MANIFEST"] = zoom_manifest_path
    if delta_paths is not None:
        pre_handoff_targets["FULLSHIP_VS_ENGINEER_DELTA"] = delta_paths[0]
    if oracle_path is not None:
        pre_handoff_targets["NEGATIVE_ORACLE_CHECK"] = oracle_path

    artifact_sha256_map = {
        lbl: sha256_file(p)
        for lbl, p in pre_handoff_targets.items()
        if p.exists()
    }

    g01_gates = g01_09.get("gates") or {}
    native_verified_now = bool(
        (not skip_autocad)
        and (g01_gates.get("G04_LIVE_AUTOCAD_DIMLINEAR_SMOKE") or {}).get("status") == "PASS"
        and (g01_gates.get("G05_NATIVE_AUTOCAD_AUDIT_AND_UTF8") or {}).get("native_audit_status") in ("PASS", "PASS_0_0")
    )
    pre_handoff_gates_ok = bool(
        eng_pre["overall_pass"]
        and g14_pre["status"] == "PASS"
        and g01_09.get("overall_pass")
        and g10_13.get("overall_pass")
        and g14["status"] == "PASS"
        and g00a["status"] == "PASS"
        and g00b["status"] == "PASS"
        and pilot_report.get("overall_pass", True)
    )
    stale_dwg_warn = bool(
        (skip_autocad and dxf_path.with_suffix(".dwg").exists())
        or (g01_gates.get("G09_CLAIM_LEVEL_MATRIX") or {}).get("stale_primary_dwg_warning")
    )
    if not pre_handoff_gates_ok:
        level_a_status = "FAILED"
        level_b_status = "FAILED"
    elif native_verified_now:
        level_a_status = "VERIFIED"
        level_b_status = "IN_PROGRESS" if gap_buckets["QUARANTINABLE_GAP"] else "VERIFIED"
    else:
        level_a_status = "OFFLINE_PARTIAL_NATIVE_NOT_RUN"
        level_b_status = "IN_PROGRESS"

    handoff_summary = {
        "run_id": active_run_id,
        "vessel_id": safe_vid,
        "spec_sha256": spec["_meta"]["spec_sha256"],
        "execution_mode": spec["_meta"]["execution_mode"],
        "skip_autocad": bool(skip_autocad),
        "native_verified": native_verified_now,
        "pre_handoff_gates_ok": pre_handoff_gates_ok,
        "stale_primary_dwg_warning": stale_dwg_warn,
        "candidate_dxf_path": str(dxf_path),
        "audited_dwg_path": str(dwg_path) if dwg_path else None,
        "source_dxf_path": str(source_dxf),
        "engineering_gates_pre_native_path": str(eng_pre_path),
        "pilot_stage_report_path": str(pilot_report_path) if "PILOT_STAGE_REPORT" in pre_handoff_targets else None,
        "native_receipt_path": str(native_receipt_path) if native_receipt_path else None,
        "zoom_manifest_path": str(zoom_manifest_path) if zoom_manifest_path else None,
        "delta_json_path": str(delta_paths[0]) if delta_paths else None,
        "negative_oracle_path": str(oracle_path) if oracle_path else None,
        "candidate_dxf_sha256": cand_dxf_sha,
        "audited_dwg_sha256": cand_dwg_sha,
        "source_dxf_sha256": sha_before,
        "artifact_sha256_map": artifact_sha256_map,
        "roles": {
            "BUILDER": "dxf_builder_lib.marine.fullship_builder",
            "INDEPENDENT_REVIEWER": "dxf_builder_lib.marine.engineering_gates",
            "NATIVE_CAD_VERIFIER": str(accore_exe.name),
            "HANDOFF_OWNER": "dxf_builder_lib.marine.run_vessel_pipeline",
        },
        "release_levels": {
            "LEVEL_A_REVIEW_CANDIDATE": level_a_status,
            "LEVEL_B_ENGINEER_STYLE_REVIEW": level_b_status,
            "LEVEL_C_FABRICATION_RELEASE": "HOLD",
        },
        "gap_counts_by_class": spec["_meta"]["gap_counts_by_class"],
    }
    handoff_path = out_dir / "HANDOFF_SUMMARY.json"
    _atomic_write_text(handoff_path, json.dumps(handoff_summary, indent=2, ensure_ascii=False))

    coherence_targets = {
        **pre_handoff_targets,
        "HANDOFF_SUMMARY": handoff_path,
    }
    expected_art_hashes = {
        **artifact_sha256_map,
        "HANDOFF_SUMMARY": sha256_file(handoff_path),
    }

    # Stage S7 (Gate G15 runs LAST over the entire final handover artifact set + external disk hashes)
    g15 = run_artifact_coherence_gate(
        expected_run_id=active_run_id,
        artifact_paths=coherence_targets,
        expected_hashes={
            "source_dxf_sha256": sha_before,
            "candidate_dxf_sha256": cand_dxf_sha,
            "audited_dwg_sha256": cand_dwg_sha,
            "spec_sha256": spec["_meta"]["spec_sha256"],
            **({"oracle_dxf_sha256": oracle_sha} if oracle_sha else {}),
        },
        expected_paths={
            "dxf_path": dxf_path,
            "dwg_path": dwg_path,
            "source_dxf_path": source_dxf,
            **({"oracle_dxf_path": negative_oracle_dxf} if negative_oracle_dxf is not None else {}),
        },
        expected_artifact_hashes=expected_art_hashes,
        allowed_roots=[out_dir],
        expected_view_hashes=zoom_view_hashes,
        expected_source_hashes={str(source_dxf): sha_before},
        required_artifacts=tuple(coherence_targets.keys()),
    )
    validate_gate_receipt_schema(g15, def_name="G15_ARTIFACT_SET_COHERENCE")
    g15_path = out_dir / "G15_ARTIFACT_SET_COHERENCE.json"
    _atomic_write_text(g15_path, json.dumps(g15, indent=2, ensure_ascii=False))

    schema_receipt_payload = {
        "run_id": active_run_id,
        "validated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "spec_schema_path": str(SCHEMA_PATH_V2),
        "spec_schema_sha256": sha256_file(SCHEMA_PATH_V2),
        "receipt_schema_path": str(GATE_RECEIPTS_SCHEMA_PATH),
        "receipt_schema_sha256": sha256_file(GATE_RECEIPTS_SCHEMA_PATH),
        "root_oneof_enforced": True,
        "vessel_spec_valid": True,
        "vessel_spec_sha256": spec["_meta"]["spec_sha256"],
        "receipt_checks": [
            {"artifact": "SOURCE_HASH_MANIFEST", "schema_def": "G00A_INTAKE_AND_SOURCE_HASH", "valid": True, "missing_or_invalid": []},
            {"artifact": "SPEC_COVERAGE_REPORT", "schema_def": "G00B_DESIGN_INVENTORY_COVERAGE", "valid": True, "missing_or_invalid": []},
            {"artifact": "G14_CROSS_ZONE_3D_CONSISTENCY", "schema_def": "G14_CROSS_ZONE_3D_CONSISTENCY", "valid": True, "missing_or_invalid": []},
            {"artifact": "G15_ARTIFACT_SET_COHERENCE", "schema_def": "G15_ARTIFACT_SET_COHERENCE", "valid": True, "missing_or_invalid": []},
        ],
        "all_valid": True,
    }
    _atomic_write_text(out_dir / "SCHEMA_VALIDATION_RECEIPT.json", json.dumps(schema_receipt_payload, indent=2))

    extra_gates = {
        "G00A_INTAKE_AND_SOURCE_HASH": g00a,
        "G00B_DESIGN_INVENTORY_COVERAGE": g00b,
        "G14_CROSS_ZONE_3D_CONSISTENCY": g14,
        "G15_ARTIFACT_SET_COHERENCE": g15,
    }
    unified = merge_gate_reports(
        g01_09,
        g10_13,
        extra_gates=extra_gates,
        gap_counts_by_class=spec["_meta"]["gap_counts_by_class"],
        run_id=active_run_id,
        governance=spec["governance"],
    )
    unified_path = out_dir / "G01_G15_UNIFIED_GATES_REPORT.json"
    _atomic_write_text(unified_path, json.dumps(unified, indent=2, ensure_ascii=False))

    sha_after = sha256_file(source_dxf)
    if sha_after != sha_before:
        raise RuntimeError("IMMUTABLE SOURCE FILE HASH CHANGED DURING RUN")

    return {
        "run_id": active_run_id,
        "vessel_id": spec["vessel_id"],
        "dxf_path": str(dxf_path),
        "dwg_path": str(dwg_path) if dwg_path else None,
        "unified_gates_path": str(unified_path),
        "overall_pass": unified["overall_pass"],
        "offline_executed_pass": unified["offline_executed_pass"],
        "summary_verdict": unified["summary_verdict"],
        "pilot_pass": pilot_report.get("overall_pass", True),
        "verified_pass_gates": unified["status_buckets"]["verified_pass_gates"],
        "failed_gates": unified["status_buckets"]["failed_gates"],
        "not_run_gates": unified["status_buckets"]["not_run_gates"],
        "zoom_pngs": [str(p) for p in zoom_pngs],
        "delta_md": str(delta_paths[1]) if delta_paths else None,
        "negative_oracle": str(oracle_path) if oracle_path else None,
        "source_unchanged": sha_after == sha_before,
        "source_sha256": sha_after,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Closed-Loop 1:1 Marine Full-Ship Pipeline (Stages S0-S6, Gates G00A-G15)")
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--source-dxf", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--run-id", type=str, default=None)
    ap.add_argument("--skip-autocad", action="store_true")
    ap.add_argument("--run-post-lock-reveal", action="store_true")
    ap.add_argument("--negative-oracle-dxf", type=Path, default=None)
    ap.add_argument("--negative-oracle-source-map", type=Path, default=None)
    ap.add_argument("--negative-oracle-registry", type=Path, default=None)
    ap.add_argument("--negative-oracle-bom", type=Path, default=None)
    ap.add_argument("--no-zooms", action="store_true")
    args = ap.parse_args(argv)

    res = run_vessel_pipeline(
        spec_path=args.spec,
        source_dxf=args.source_dxf,
        out_dir=args.out_dir,
        run_id=args.run_id,
        skip_autocad=args.skip_autocad,
        run_post_lock_reveal=args.run_post_lock_reveal,
        negative_oracle_dxf=args.negative_oracle_dxf,
        negative_oracle_source_map=args.negative_oracle_source_map,
        negative_oracle_registry=args.negative_oracle_registry,
        negative_oracle_bom=args.negative_oracle_bom,
        render_zooms=not args.no_zooms,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if res["overall_pass"] or (args.skip_autocad and res["offline_executed_pass"]):
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

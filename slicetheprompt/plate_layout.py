"""Druckbett-Layout je Projekt: Verschieben & Drehen einzelner Objekte auf dem Bett
(ohne model.py oder Original-3MF zu verändern) + Freigängigkeitsprüfung für 'Nach Objekt drucken'."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from . import import3mf, meshcheck as mc
from .config import load_config, project_printer
from .pipeline import body_names, body_slug, load_spec
from .slicer import normalize_print_sequence
from .stlio import read_stl, write_stl

LAYOUT_FILE = "plate_layout.json"
DEFAULT_CLEARANCE_RADIUS_MM = 32.0  # Typischer Druckkopf-Freiraum (Radius ab Objektkontur)


def layout_path(d: Path) -> Path:
    return d / "out" / LAYOUT_FILE


def default_layout(d: Path) -> dict[str, Any]:
    spec = load_spec(d)
    raw_seq = spec.get("druckreihenfolge") if spec.get("druckreihenfolge") is not None else spec.get("print_sequence")
    try:
        seq = normalize_print_sequence(raw_seq)
    except ValueError:
        seq = "by layer"
    return {
        "version": 1,
        "print_sequence": seq,
        "quality": str(spec.get("qualitaet") or "standard").lower(),
        "material": str(spec.get("material") or "").lower(),
        "objects": {},
    }


def load_layout(d: Path) -> dict[str, Any]:
    """Lädt out/plate_layout.json (oder Standardwerte aus spec.yaml)."""
    base = default_layout(d)
    p = layout_path(d)
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
    except Exception:
        return base

    out = dict(base)
    if raw.get("print_sequence") not in (None, ""):
        try:
            out["print_sequence"] = normalize_print_sequence(raw["print_sequence"])
        except ValueError:
            pass
    if raw.get("quality") in ("fein", "standard", "grob"):
        out["quality"] = raw["quality"]
    if isinstance(raw.get("material"), str):
        out["material"] = raw["material"].strip().lower()

    objs_clean: dict[str, dict[str, float]] = {}
    raw_objs = raw.get("objects")
    if isinstance(raw_objs, dict):
        for k, v in raw_objs.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            try:
                dx = float(v.get("dx", 0.0))
                dy = float(v.get("dy", 0.0))
                rot_z = float(v.get("rot_z", 0.0))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(dx) and math.isfinite(dy) and math.isfinite(rot_z)):
                continue
            objs_clean[k] = {
                "dx": round(dx, 3),
                "dy": round(dy, 3),
                "rot_z": round(rot_z % 360.0, 2),
            }
    out["objects"] = objs_clean
    return out


def save_layout(d: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validiert und speichert out/plate_layout.json."""
    cur = load_layout(d)
    if "print_sequence" in payload and payload["print_sequence"] not in (None, ""):
        cur["print_sequence"] = normalize_print_sequence(payload["print_sequence"])
    if "quality" in payload and payload["quality"]:
        q = str(payload["quality"]).strip().lower()
        if q not in ("fein", "standard", "grob"):
            raise ValueError(f"Unbekannte Qualität '{q}' (erlaubt: fein, standard, grob)")
        cur["quality"] = q
    if "material" in payload and payload["material"] is not None:
        cur["material"] = str(payload["material"]).strip().lower()
    if "objects" in payload:
        if not isinstance(payload["objects"], dict):
            raise ValueError("Feld 'objects' muss ein Objekt sein")
        objs: dict[str, dict[str, float]] = {}
        for k, v in payload["objects"].items():
            if not isinstance(k, str) or not isinstance(v, dict):
                raise ValueError(f"Ungültiger Layout-Eintrag für '{k}'")
            dx = float(v.get("dx", 0.0))
            dy = float(v.get("dy", 0.0))
            rot_z = float(v.get("rot_z", 0.0))
            if not (math.isfinite(dx) and math.isfinite(dy) and math.isfinite(rot_z)):
                raise ValueError(f"Ungültige Zahlen im Layout für '{k}'")
            if abs(dx) > 1000 or abs(dy) > 1000:
                raise ValueError(f"Verschiebung ausserhalb zulässiger Grenzen für '{k}'")
            objs[k] = {
                "dx": round(dx, 3),
                "dy": round(dy, 3),
                "rot_z": round(rot_z % 360.0, 2),
            }
        cur["objects"] = objs

    out = d / "out"
    out.mkdir(parents=True, exist_ok=True)
    layout_path(d).write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    return cur


def reset_layout(d: Path) -> dict[str, Any]:
    """Löscht out/plate_layout.json und liefert die Standardwerte."""
    p = layout_path(d)
    if p.is_file():
        p.unlink()
    return default_layout(d)


def has_layout_transforms(layout: dict[str, Any]) -> bool:
    for v in (layout.get("objects") or {}).values():
        if abs(float(v.get("dx", 0.0))) > 1e-4 or abs(float(v.get("dy", 0.0))) > 1e-4 or abs(float(v.get("rot_z", 0.0)) % 360.0) > 1e-4:
            return True
    return False


def apply_transform_to_tris(
    tris: np.ndarray,
    base_center_xy: tuple[float, float],
    dx: float = 0.0,
    dy: float = 0.0,
    rot_z_deg: float = 0.0,
) -> np.ndarray:
    """Dreht ein Dreiecksnetz (N, 3, 3) um base_center_xy um rot_z_deg (CCW) und verschiebt um (dx, dy, 0)."""
    arr = np.asarray(tris, dtype=np.float64)
    if abs(dx) < 1e-9 and abs(dy) < 1e-9 and abs(rot_z_deg % 360.0) < 1e-9:
        return arr
    out = arr.copy()
    cx, cy = float(base_center_xy[0]), float(base_center_xy[1])
    ang = math.radians(float(rot_z_deg))
    if abs(ang) > 1e-12:
        c, s = math.cos(ang), math.sin(ang)
        x = out[:, :, 0] - cx
        y = out[:, :, 1] - cy
        out[:, :, 0] = cx + x * c - y * s + float(dx)
        out[:, :, 1] = cy + x * s + y * c + float(dy)
    else:
        out[:, :, 0] += float(dx)
        out[:, :, 1] += float(dy)
    return out


def transformed_bbox_xy(
    base_bbox: list[list[float]],
    base_center_xy: tuple[float, float],
    dx: float = 0.0,
    dy: float = 0.0,
    rot_z_deg: float = 0.0,
) -> tuple[float, float, float, float]:
    """Berechnet die AABB [xmin, ymin, xmax, ymax] nach Rotation um base_center_xy und Verschiebung (dx, dy)."""
    x0, y0 = float(base_bbox[0][0]), float(base_bbox[0][1])
    x1, y1 = float(base_bbox[1][0]), float(base_bbox[1][1])
    cx, cy = float(base_center_xy[0]), float(base_center_xy[1])
    ang = math.radians(float(rot_z_deg))
    c, s = math.cos(ang), math.sin(ang)
    xs = []
    ys = []
    for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        rx = px - cx
        ry = py - cy
        xs.append(cx + rx * c - ry * s + float(dx))
        ys.append(cy + rx * s + ry * c + float(dy))
    return min(xs), min(ys), max(xs), max(ys)


def split_connected_meshes(tris: np.ndarray) -> list[np.ndarray]:
    """Zerlegt ein Dreiecksnetz (N, 3, 3) anhand gemeinsamer Ecken in unverbundene Volumenkörper."""
    if len(tris) == 0:
        return []
    verts, faces = mc.weld(tris, decimals=4)
    n_verts = len(verts)
    parent = list(range(n_verts))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, c in faces:
        ra, rb, rc = find(int(a)), find(int(b)), find(int(c))
        if ra != rb:
            parent[rb] = ra
        if ra != rc:
            parent[rc] = ra

    groups: dict[int, list[int]] = {}
    for idx, f in enumerate(faces):
        r = find(int(f[0]))
        groups.setdefault(r, []).append(idx)
    if len(groups) <= 1:
        return [tris]
    parts = [tris[idxs] for idxs in groups.values()]
    parts.sort(key=lambda t: (float(t.reshape(-1, 3)[:, 0].mean()), float(t.reshape(-1, 3)[:, 1].mean())))
    return parts


def group_disjoint_bboxes(bboxes: list[tuple[np.ndarray, np.ndarray]], tol: float = 0.25) -> list[list[int]]:
    """Gruppiert Indizes über 3D-BBox-Überlappung (sich berührende Körper bleiben 1 Objekt)."""
    n = len(bboxes)
    if n <= 1:
        return [list(range(n))] if n == 1 else []
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        min_i, max_i = bboxes[i]
        for j in range(i + 1, n):
            min_j, max_j = bboxes[j]
            if np.all(min_i <= max_j + tol) and np.all(min_j <= max_i + tol):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    clusters: dict[int, list[int]] = {}
    for idx in range(n):
        clusters.setdefault(find(idx), []).append(idx)
    return list(clusters.values())


def _clearance_radius_for_printer(cfg: dict[str, Any]) -> float:
    return float(cfg.get("printer", {}).get("extruder_clearance_radius", DEFAULT_CLEARANCE_RADIUS_MM))


def check_plate_clearance(
    objects: list[dict[str, Any]],
    bed: dict[str, Any],
    usable_xy: list[float] | None = None,
    by_object: bool = False,
    clearance_radius_mm: float = DEFAULT_CLEARANCE_RADIUS_MM,
) -> dict[str, Any]:
    """Prüft Bettgrenzen, Objekt-Überlappungen und Druckkopf-Freiraum bei 'Nach Objekt drucken'."""
    bx = float(bed.get("x", 260))
    by = float(bed.get("y", 260))
    ux = float((usable_xy or [bx - 10, by - 10])[0])
    uy = float((usable_xy or [bx - 10, by - 10])[1])
    mx = max(0.0, (bx - ux) * 0.5)
    my = max(0.0, (by - uy) * 0.5)

    out_of_bounds: list[str] = []
    overlaps: list[dict[str, Any]] = []
    clearance_issues: list[dict[str, Any]] = []
    boxes: list[tuple[str, str, tuple[float, float, float, float]]] = []

    for obj in objects:
        tf = obj.get("transform") or {}
        bb = transformed_bbox_xy(
            obj["base_bbox"],
            tuple(obj["base_center_xy"]),
            float(tf.get("dx", 0.0)),
            float(tf.get("dy", 0.0)),
            float(tf.get("rot_z", 0.0)),
        )
        boxes.append((obj["key"], obj["name"], bb))
        if bb[0] < mx - 0.1 or bb[2] > bx - mx + 0.1 or bb[1] < my - 0.1 or bb[3] > by - my + 0.1:
            out_of_bounds.append(obj["key"])

    for i in range(len(boxes)):
        ki, ni, bi = boxes[i]
        for j in range(i + 1, len(boxes)):
            kj, nj, bj = boxes[j]
            gap_x = max(0.0, max(bi[0] - bj[2], bj[0] - bi[2]))
            gap_y = max(0.0, max(bi[1] - bj[3], bj[1] - bi[3]))
            gap = math.hypot(gap_x, gap_y)
            if gap < 0.1:
                overlaps.append({"a": ki, "b": kj, "names": [ni, nj], "gap_mm": round(gap, 2)})
            elif by_object and gap < clearance_radius_mm:
                clearance_issues.append({
                    "a": ki,
                    "b": kj,
                    "names": [ni, nj],
                    "gap_mm": round(gap, 1),
                    "min_mm": round(clearance_radius_mm, 1),
                })

    ok = (not out_of_bounds) and (not overlaps) and (not clearance_issues)
    return {
        "ok": ok,
        "out_of_bounds": out_of_bounds,
        "overlaps": overlaps,
        "clearance_issues": clearance_issues,
        "clearance_radius_mm": clearance_radius_mm,
    }


def _ensure_split_part_stls(d: Path, print_stl: Path) -> list[tuple[str, str, np.ndarray]]:
    """Zerlegt ein einfarbiges out/print.stl in separate Preview-STLs, falls es > 1 unverbundene Teile enthält."""
    tris = read_stl(print_stl)
    parts = split_connected_meshes(tris)
    if len(parts) <= 1:
        return [(d.name, "out/print.stl", tris)]

    st = print_stl.stat()
    cache_dir = d / "out" / ".plate_parts"
    sig_file = cache_dir / "sig.json"
    sig = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "count": len(parts)}
    need_write = True
    if sig_file.is_file():
        try:
            if json.loads(sig_file.read_text(encoding="utf-8")) == sig:
                need_write = not all((cache_dir / f"part_{i}.stl").is_file() for i in range(len(parts)))
        except Exception:
            pass
    if need_write:
        cache_dir.mkdir(parents=True, exist_ok=True)
        for old in cache_dir.glob("part_*.stl"):
            old.unlink(missing_ok=True)
        for i, p_tris in enumerate(parts):
            write_stl(cache_dir / f"part_{i}.stl", p_tris)
        sig_file.write_text(json.dumps(sig), encoding="utf-8")

    return [(f"{d.name}_{i + 1}", f"out/.plate_parts/part_{i}.stl", p_tris) for i, p_tris in enumerate(parts)]


def build_plate_state(
    d: Path,
    filename: str | None = None,
    plate: str | None = None,
    base_files_url: str = "",
) -> dict[str, Any]:
    """Erzeugt den kompletten Druckbett-Zustand für die Studio-Ansicht 'Druckbett'."""
    kind = import3mf.project_kind(d)
    if kind == "assembly":
        return {"supported": False, "objects": [], "layout": default_layout(d), "clearance": {"ok": True}}

    cfg = load_config(project_printer(d))
    bed = cfg.get("printer", {}).get("bed", {"x": 260, "y": 260, "z": 300})
    usable_xy = cfg.get("rules", {}).get("max_part_xy", [250, 250])
    clearance_r = _clearance_radius_for_printer(cfg)
    layout = load_layout(d)
    saved_objs = layout.get("objects") or {}

    objects_out: list[dict[str, Any]] = []

    if kind == "import":
        try:
            prev = import3mf.preview(d, filename)
        except (ValueError, OSError):
            return {"supported": False, "objects": [], "layout": layout, "clearance": {"ok": True}}
        plates = prev.get("plates") or []
        active_plate = plate if plate in {p["id"] for p in plates} else (plates[0]["id"] if plates else "1")
        bodies = [b for b in prev.get("bodies", []) if b["plate"] == active_plate] or prev.get("bodies", [])
        if not bodies:
            return {"supported": False, "objects": [], "layout": layout, "clearance": {"ok": True}}

        # Gemeinsamen Bett-Shift exakt wie in jobs._build_import_slice_objects bestimmen
        all_mins = np.array([b["bbox"][0] for b in bodies], dtype=np.float64)
        all_maxs = np.array([b["bbox"][1] for b in bodies], dtype=np.float64)
        gmin = all_mins.min(axis=0)
        gmax = all_maxs.max(axis=0)
        shift = np.array([
            bed["x"] / 2.0 - 0.5 * (gmin[0] + gmax[0]),
            bed["y"] / 2.0 - 0.5 * (gmin[1] + gmax[1]),
            -gmin[2],
        ], dtype=np.float64)

        # Nach (object_id, instance) gruppieren
        grouped: dict[tuple[str, int], list[dict]] = {}
        for b in bodies:
            k = (str(b.get("object_id", b["id"])), int(b.get("instance", 0)))
            grouped.setdefault(k, []).append(b)

        for (oid, inst), group in grouped.items():
            key = f"obj_{oid}_{inst}"
            b_mins = np.array([b["bbox"][0] for b in group], dtype=np.float64) + shift
            b_maxs = np.array([b["bbox"][1] for b in group], dtype=np.float64) + shift
            omin = b_mins.min(axis=0)
            omax = b_maxs.max(axis=0)
            cx = round(float(0.5 * (omin[0] + omax[0])), 3)
            cy = round(float(0.5 * (omin[1] + omax[1])), 3)
            merged_settings: dict[str, str] = {}
            for b in group:
                merged_settings.update(b.get("object_settings") or {})
                merged_settings.update(b.get("part_settings") or {})
            tf = saved_objs.get(key, {"dx": 0.0, "dy": 0.0, "rot_z": 0.0})
            parts_meta = [
                {
                    "id": b["id"],
                    "name": b["name"],
                    "color": b.get("color", "#4682B4"),
                    "stl_url": f"{base_files_url}{b['stl']}" if base_files_url else b["stl"],
                    "extruder": int(b.get("extruder", 1)),
                }
                for b in group
            ]
            objects_out.append({
                "key": key,
                "name": group[0].get("object_name") or group[0]["name"],
                "color": group[0].get("color", "#4682B4"),
                "extruder": int(group[0].get("extruder", 1)),
                "settings": merged_settings,
                "bed_shift": [round(float(v), 4) for v in shift],
                "base_center_xy": [cx, cy],
                "base_bbox": [[round(float(v), 3) for v in omin], [round(float(v), 3) for v in omax]],
                "size_mm": [round(float(omax[i] - omin[i]), 2) for i in range(3)],
                "transform": {"dx": float(tf.get("dx", 0.0)), "dy": float(tf.get("dy", 0.0)), "rot_z": float(tf.get("rot_z", 0.0))},
                "parts": parts_meta,
            })

        # Projekt-print_sequence aus 3MF als Default respektieren, falls kein eigenes Layout existiert
        if not layout_path(d).is_file():
            pseq = (prev.get("project_settings") or {}).get("print_sequence")
            if pseq:
                try:
                    layout["print_sequence"] = normalize_print_sequence(pseq)
                except ValueError:
                    pass
    else:
        # CAD-Projekt (model.py)
        out_dir = d / "out"
        names = body_names(d)
        spec = load_spec(d)
        je_koerper = spec.get("slicer_je_koerper") or {}
        if names:
            entries = []
            bboxes = []
            for n in names:
                slug = body_slug(n)
                p_stl = out_dir / f"print_{slug}.stl"
                if not p_stl.is_file():
                    continue
                tris = read_stl(p_stl)
                pts = tris.reshape(-1, 3)
                bboxes.append((pts.min(axis=0), pts.max(axis=0)))
                entries.append((n, slug, f"out/print_{slug}.stl"))
            clusters = group_disjoint_bboxes(bboxes)
            for idx, idxs in enumerate(clusters):
                c_min = np.min([bboxes[i][0] for i in idxs], axis=0)
                c_max = np.max([bboxes[i][1] for i in idxs], axis=0)
                first_name = entries[idxs[0]][0]
                key = f"cad_{body_slug(first_name)}" if len(clusters) > 1 else "cad_0"
                cx = round(float(0.5 * (c_min[0] + c_max[0])), 3)
                cy = round(float(0.5 * (c_min[1] + c_max[1])), 3)
                tf = saved_objs.get(key, {"dx": 0.0, "dy": 0.0, "rot_z": 0.0})
                merged_settings = {}
                parts_meta = []
                for i in idxs:
                    n, slug, rel = entries[i]
                    merged_settings.update({k: str(v) for k, v in (je_koerper.get(n) or {}).items()})
                    parts_meta.append({
                        "id": f"cad_{slug}",
                        "name": n,
                        "color": "#4682B4",
                        "stl_url": f"{base_files_url}{rel}" if base_files_url else rel,
                        "extruder": i + 1,
                    })
                objects_out.append({
                    "key": key,
                    "name": first_name if len(idxs) == 1 else f"{d.name} ({', '.join(entries[i][0] for i in idxs)})",
                    "color": "#4682B4",
                    "extruder": 1,
                    "settings": merged_settings,
                    "bed_shift": [0.0, 0.0, 0.0],
                    "base_center_xy": [cx, cy],
                    "base_bbox": [[round(float(v), 3) for v in c_min], [round(float(v), 3) for v in c_max]],
                    "size_mm": [round(float(c_max[i] - c_min[i]), 2) for i in range(3)],
                    "transform": {"dx": float(tf.get("dx", 0.0)), "dy": float(tf.get("dy", 0.0)), "rot_z": float(tf.get("rot_z", 0.0))},
                    "parts": parts_meta,
                })
        elif (out_dir / "print.stl").is_file():
            split_parts = _ensure_split_part_stls(d, out_dir / "print.stl")
            for idx, (pname, rel, tris) in enumerate(split_parts):
                pts = tris.reshape(-1, 3)
                omin = pts.min(axis=0)
                omax = pts.max(axis=0)
                cx = round(float(0.5 * (omin[0] + omax[0])), 3)
                cy = round(float(0.5 * (omin[1] + omax[1])), 3)
                key = f"cad_{idx}"
                tf = saved_objs.get(key, {"dx": 0.0, "dy": 0.0, "rot_z": 0.0})
                objects_out.append({
                    "key": key,
                    "name": pname,
                    "color": "#4682B4",
                    "extruder": 1,
                    "settings": {},
                    "bed_shift": [0.0, 0.0, 0.0],
                    "base_center_xy": [cx, cy],
                    "base_bbox": [[round(float(v), 3) for v in omin], [round(float(v), 3) for v in omax]],
                    "size_mm": [round(float(omax[i] - omin[i]), 2) for i in range(3)],
                    "transform": {"dx": float(tf.get("dx", 0.0)), "dy": float(tf.get("dy", 0.0)), "rot_z": float(tf.get("rot_z", 0.0))},
                    "parts": [{
                        "id": key,
                        "name": pname,
                        "color": "#4682B4",
                        "stl_url": f"{base_files_url}{rel}" if base_files_url else rel,
                        "extruder": 1,
                    }],
                })

    clearance = check_plate_clearance(
        objects_out,
        bed=bed,
        usable_xy=usable_xy,
        by_object=(layout.get("print_sequence") == "by object"),
        clearance_radius_mm=clearance_r,
    )
    return {
        "supported": len(objects_out) > 0,
        "objects": objects_out,
        "layout": layout,
        "clearance": clearance,
        "clearance_radius_mm": clearance_r,
    }

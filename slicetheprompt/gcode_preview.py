"""Schneller G-Code-Parser & Binär-Cache für die Druckdatei-Ansicht im Studio.

Eigenständige Implementierung (keine externen G-Code-Viewer-Bibliotheken).
Unterstützt G0/G1, G2/G3 (Bögen mit I/J/K oder R, G17/G18/G19, Vollkreise & Helices),
G90/G91, M82/M83, G92, G20/G21, Werkzeugwechsel T0..T15, Bahntypen (;TYPE:/;FEATURE:),
chronologische Schichten (auch bei 'Nach Objekt drucken' mit rückspringendem Z) und grosse
Dateien (> 30 MB) über ein kompaktes Zero-Copy-Binärformat.
"""

from __future__ import annotations

from array import array
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import tempfile
from typing import Any

MAGIC = b"STPG"
FORMAT_VERSION = 1
CACHE_SUBDIR = ".gcode_cache"

# Feste Bahntyp-Tabelle (IDs 0..12, Platz bis 15 für Shader-Array)
TYPE_DEFS: list[dict[str, Any]] = [
    {"id": 0, "key": "outer_wall", "label": "Aussenwand", "color": "#ff8c24", "defaultVisible": True},
    {"id": 1, "key": "inner_wall", "label": "Innenwand", "color": "#f5d033", "defaultVisible": True},
    {"id": 2, "key": "top_surface", "label": "Deckfläche", "color": "#e84855", "defaultVisible": True},
    {"id": 3, "key": "bottom_surface", "label": "Bodenfläche", "color": "#38bdf8", "defaultVisible": True},
    {"id": 4, "key": "solid_infill", "label": "Volle Füllung", "color": "#a855f7", "defaultVisible": True},
    {"id": 5, "key": "sparse_infill", "label": "Füllung", "color": "#ec4899", "defaultVisible": True},
    {"id": 6, "key": "bridge", "label": "Brücke / Überhang", "color": "#2563eb", "defaultVisible": True},
    {"id": 7, "key": "gap_infill", "label": "Lückenfüllung", "color": "#e2e8f0", "defaultVisible": True},
    {"id": 8, "key": "skirt_brim", "label": "Skirt / Brim", "color": "#22c55e", "defaultVisible": True},
    {"id": 9, "key": "support", "label": "Stützstruktur", "color": "#14b8a6", "defaultVisible": True},
    {"id": 10, "key": "prime_tower", "label": "Spülturm", "color": "#84cc16", "defaultVisible": True},
    {"id": 11, "key": "custom", "label": "Start / Sonstiges", "color": "#94a3b8", "defaultVisible": True},
    {"id": 12, "key": "travel", "label": "Leerfahrt", "color": "#60a5fa", "defaultVisible": False},
]

TYPE_CUSTOM = 11
TYPE_TRAVEL = 12

# Standard-Werkzeugfarben, falls G-Code/slice.json keine Spulenfarben liefern
DEFAULT_TOOL_COLORS = [
    "#38bdf8", "#f97316", "#22c55e", "#e879f9",
    "#facc15", "#fb7185", "#2dd4bf", "#a78bfa",
    "#60a5fa", "#f59e0b", "#4ade80", "#f472b6",
    "#94a3b8", "#fb923c", "#34d399", "#c084fc",
]

# Zuordnung bekannter Slicer-Bahntypnamen (OrcaSlicer, Creality Print, Bambu Studio, PrusaSlicer, Cura)
_TYPE_EXACT: dict[str, int] = {
    "outer wall": 0,
    "external perimeter": 0,
    "wall-outer": 0,
    "outer perimeter": 0,
    "inner wall": 1,
    "perimeter": 1,
    "wall-inner": 1,
    "inner perimeter": 1,
    "top surface": 2,
    "top solid infill": 2,
    "ironing": 2,
    "bottom surface": 3,
    "bottom solid infill": 3,
    "internal solid infill": 4,
    "solid infill": 4,
    "skin": 4,
    "sparse infill": 5,
    "internal infill": 5,
    "infill": 5,
    "fill": 5,
    "bridge": 6,
    "internal bridge": 6,
    "bridge infill": 6,
    "overhang wall": 6,
    "overhang perimeter": 6,
    "gap infill": 7,
    "gap fill": 7,
    "skirt": 8,
    "brim": 8,
    "skirt/brim": 8,
    "support": 9,
    "support material": 9,
    "support interface": 9,
    "support material interface": 9,
    "support transition": 9,
    "raft": 9,
    "prime tower": 10,
    "wipe tower": 10,
    "custom": 11,
}


def map_feature_type(raw_name: str) -> int:
    """Ordnet einen ;TYPE:- / ;FEATURE:-String einer festen Bahntyp-ID (0..11) zu."""
    s = raw_name.strip().lower()
    if s in _TYPE_EXACT:
        return _TYPE_EXACT[s]
    if "outer" in s or "external" in s:
        return 0
    if "wall" in s or "perimeter" in s:
        return 1
    if "top" in s or "ironing" in s:
        return 2
    if "bottom" in s:
        return 3
    if "bridge" in s or "overhang" in s:
        return 6
    if "gap" in s:
        return 7
    if "solid" in s or "skin" in s:
        return 4
    if "infill" in s or "fill" in s:
        return 5
    if "skirt" in s or "brim" in s:
        return 8
    if "support" in s or "raft" in s:
        return 9
    if "tower" in s or "prime" in s or "wipe" in s:
        return 10
    return TYPE_CUSTOM


def _tessellate_arc(
    x0: float, y0: float, z0: float,
    x1: float, y1: float, z1: float,
    cw: bool,
    plane: int,
    i_off: float | None, j_off: float | None, k_off: float | None,
    radius_val: float | None,
    max_chord_err: float = 0.08,
    max_segs: int = 48,
) -> list[tuple[float, float, float]]:
    """Zerlegt einen G2/G3-Bogen in eine Liste von Zielpunkten (ohne Startpunkt, inkl. Endpunkt).

    plane: 17 = XY (Standard), 18 = XZ, 19 = YZ.
    I/J/K sind relativ zum Startpunkt (Marlin/Klipper/RepRap-Konvention).
    """
    if plane == 17:
        u0, v0, w0 = x0, y0, z0
        u1, v1, w1 = x1, y1, z1
        ou, ov = i_off, j_off
    elif plane == 18:
        # G18 (XZ): Rechtsdrehend in XZ entspricht (Z, X) als (u, v)
        u0, v0, w0 = z0, x0, y0
        u1, v1, w1 = z1, x1, y1
        ou, ov = k_off, i_off
    else:
        # G19 (YZ)
        u0, v0, w0 = y0, z0, x0
        u1, v1, w1 = y1, z1, x1
        ou, ov = j_off, k_off

    cu: float
    cv: float
    radius: float

    if ou is not None or ov is not None:
        du = ou or 0.0
        dv = ov or 0.0
        cu = u0 + du
        cv = v0 + dv
        radius = math.hypot(du, dv)
    elif radius_val is not None and radius_val != 0.0:
        du = u1 - u0
        dv = v1 - v0
        chord = math.hypot(du, dv)
        if chord < 1e-9:
            return [(x1, y1, z1)]
        r_abs = abs(radius_val)
        if r_abs < 0.5 * chord:
            r_abs = 0.5 * chord
        h = math.sqrt(max(0.0, r_abs * r_abs - 0.25 * chord * chord))
        # Normale links von (du, dv): (-dv/chord, du/chord)
        nx = -dv / chord
        ny = du / chord
        # Vorzeichen so wählen, dass R > 0 den kürzeren (<= 180°) und R < 0 den längeren Bogen wählt
        sign = -1.0 if cw else 1.0
        if radius_val < 0.0:
            sign = -sign
        cu = 0.5 * (u0 + u1) + sign * h * nx
        cv = 0.5 * (v0 + v1) + sign * h * ny
        radius = r_abs
    else:
        return [(x1, y1, z1)]

    if radius < 1e-6 or not math.isfinite(radius):
        return [(x1, y1, z1)]

    a0 = math.atan2(v0 - cv, u0 - cu)
    a1 = math.atan2(v1 - cv, u1 - cu)
    r1 = math.hypot(u1 - cu, v1 - cv)

    same_uv = (u1 - u0) ** 2 + (v1 - v0) ** 2 < 1e-10
    if same_uv:
        sweep = -2.0 * math.pi if cw else 2.0 * math.pi
    else:
        sweep = a1 - a0
        if cw:
            if sweep >= 0.0:
                sweep -= 2.0 * math.pi
        else:
            if sweep <= 0.0:
                sweep += 2.0 * math.pi

    abs_sweep = abs(sweep)
    if abs_sweep < 1e-6:
        return [(x1, y1, z1)]

    # Adaptive Segmentzahl anhand max. Sehnenfehler und max. Winkel (~12°)
    if radius > max_chord_err:
        cos_half = max(-1.0, min(1.0, 1.0 - max_chord_err / radius))
        max_angle = min(0.22, 2.0 * math.acos(cos_half))
    else:
        max_angle = 0.35
    n_segs = max(2, min(max_segs, int(math.ceil(abs_sweep / max(max_angle, 0.05)))))

    pts: list[tuple[float, float, float]] = []
    dw = w1 - w0
    dr = r1 - radius
    for step in range(1, n_segs):
        t = step / n_segs
        ang = a0 + sweep * t
        r_cur = radius + dr * t
        u = cu + r_cur * math.cos(ang)
        v = cv + r_cur * math.sin(ang)
        w = w0 + dw * t
        if plane == 17:
            pts.append((u, v, w))
        elif plane == 18:
            pts.append((v, w, u))
        else:
            pts.append((w, u, v))
    pts.append((x1, y1, z1))
    return pts


def _extract_hex_colors(raw: str) -> list[str]:
    out = []
    for part in raw.replace(",", ";").split(";"):
        p = part.strip().strip('"').strip("'")
        if len(p) >= 7 and p[0] == "#":
            hx = p[:7]
            try:
                int(hx[1:], 16)
                out.append(hx.upper())
            except ValueError:
                pass
    return out


def list_project_gcodes(project_dir: Path) -> list[dict[str, Any]]:
    """Listet alle fertigen .gcode-Dateien in `<projekt>/out/` (neueste zuerst)."""
    out_dir = project_dir / "out"
    if not out_dir.is_dir():
        return []
    active_name = None
    slice_json = out_dir / "slice.json"
    if slice_json.is_file():
        try:
            sj = json.loads(slice_json.read_text(encoding="utf-8"))
            if sj.get("gcode"):
                active_name = Path(sj["gcode"]).name
        except Exception:
            pass
    files = sorted(
        (p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() == ".gcode"),
        key=lambda p: (p.name != active_name, -p.stat().st_mtime, p.name.casefold()),
    )
    items = []
    for p in files:
        st = p.stat()
        ts_dt = dt.datetime.fromtimestamp(st.st_mtime)
        items.append({
            "name": p.name,
            "size_bytes": st.st_size,
            "mtime": round(st.st_mtime, 2),
            "mtime_hhmm": ts_dt.strftime("%H:%M"),
            "mtime_date": ts_dt.strftime("%d.%m."),
            "active": p.name == active_name,
        })
    if items and not any(it["active"] for it in items):
        items[0]["active"] = True
    return items


def resolve_project_gcode(project_dir: Path, filename: str | None = None) -> Path:
    """Löst eine sichere .gcode-Datei innerhalb von `<projekt>/out/` auf."""
    out_dir = (project_dir / "out").resolve()
    if not out_dir.is_dir():
        raise FileNotFoundError("Kein out/-Ordner im Projekt vorhanden")
    if not filename:
        gcodes = list_project_gcodes(project_dir)
        if not gcodes:
            raise FileNotFoundError("Noch keine geslicete Druckdatei (.gcode) in diesem Projekt vorhanden")
        filename = gcodes[0]["name"]
    if "/" in filename or "\\" in filename or ".." in filename or Path(filename).suffix.lower() != ".gcode":
        raise PermissionError(f"Ungültiger G-Code-Dateiname: {filename}")
    cand = (out_dir / filename).resolve()
    if not cand.is_relative_to(out_dir) or not cand.is_file():
        raise FileNotFoundError(f"G-Code-Datei nicht gefunden: {filename}")
    return cand


def parse_gcode_to_binary(gcode_path: Path, slot_colors: dict[int, str] | None = None) -> bytes:
    """Parst eine G-Code-Datei in das kompakte STPG-Binärformat für den 3D-G-Code-Viewer."""
    st = gcode_path.stat()
    size_bytes = st.st_size

    # Adaptive Tesselierung & Kurzsegment-Filterung für sehr grosse Dateien (> 15 MB / > 30 MB),
    # damit Parse-Zeit und WebGL-Speicher auch bei > 30 MB flüssig bleiben.
    if size_bytes > 30 * 1024 * 1024:
        arc_chord_err = 0.35
        arc_max_segs = 6
        min_extrude_len_sq = 0.20 * 0.20
    elif size_bytes > 15 * 1024 * 1024:
        arc_chord_err = 0.18
        arc_max_segs = 16
        min_extrude_len_sq = 0.10 * 0.10
    else:
        arc_chord_err = 0.08
        arc_max_segs = 48
        min_extrude_len_sq = 0.0

    positions = array("f")      # 6 floats je Segment: x0, y0, z0, x1, y1, z1
    types_arr = bytearray()     # 2 bytes je Segment (1 je Vertex)
    tools_arr = bytearray()     # 2 bytes je Segment (1 je Vertex)
    layers_arr = array("H")     # 2 uint16 je Segment (1 je Vertex)

    pos_extend = positions.extend
    typ_extend = types_arr.extend
    tol_extend = tools_arr.extend
    lay_extend = layers_arr.extend

    cur_x = 0.0
    cur_y = 0.0
    cur_z = 0.0
    cur_e = 0.0
    # Startpunkt der aktuellen zusammengezogenen Linie (für Mikro-Segment-Reduktion)
    emit_x = 0.0
    emit_y = 0.0
    emit_z = 0.0
    emit_pending = False
    emit_type = TYPE_CUSTOM
    emit_tool = 0

    abs_xyz = True
    abs_e = True
    unit_scale = 1.0
    arc_plane = 17  # XY

    cur_type = TYPE_CUSTOM
    cur_tool = 0
    cur_object = ""

    # Schichtverwaltung: chronologisch (funktioniert für 'by layer' UND 'by object')
    layers: list[dict[str, Any]] = []
    cur_layer_idx = -1
    cur_lay_dict: dict[str, Any] | None = None
    pending_layer_change = False
    seen_layer_marker = False
    last_extrude_z: float | None = None
    has_z_drop = False
    max_extrude_z_seen = 0.0

    seg_count = 0
    extrude_count = 0
    travel_count = 0
    arc_count = 0
    total_length = 0.0
    type_counts = [0] * len(TYPE_DEFS)
    tool_counts = [0] * 16

    min_x = float("inf")
    min_y = float("inf")
    min_z = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")
    max_z = float("-inf")

    header_colors: list[str] = []
    meta_time = ""
    meta_filament_g = ""
    meta_layer_h = ""
    meta_print_seq = ""

    sqrt = math.sqrt
    _float = float

    with open(gcode_path, "r", encoding="utf-8", errors="replace", buffering=1 << 20) as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue

            ch0 = line[0]
            if ch0 == ";":
                # Schnelle Kommentar-Auswertung
                if line.startswith(";TYPE:"):
                    cur_type = map_feature_type(line[6:])
                elif line.startswith(";FEATURE:"):
                    cur_type = map_feature_type(line[9:])
                elif line.startswith(";LAYER_CHANGE"):
                    seen_layer_marker = True
                    pending_layer_change = True
                    if cur_lay_dict is not None:
                        cur_lay_dict["seg_end"] = seg_count
                    cur_layer_idx = len(layers)
                    cur_lay_dict = {
                        "index": cur_layer_idx,
                        "z": round(cur_z, 4),
                        "seg_start": seg_count,
                        "seg_end": seg_count,
                        "extrude_count": 0,
                        "object": cur_object,
                    }
                    layers.append(cur_lay_dict)
                elif line.startswith(";Z:"):
                    if pending_layer_change and cur_lay_dict is not None:
                        try:
                            cur_lay_dict["z"] = round(_float(line[3:].strip()), 4)
                            pending_layer_change = False
                        except ValueError:
                            pass
                elif line.startswith(";LAYER:"):
                    seen_layer_marker = True
                    pending_layer_change = False
                    if cur_lay_dict is not None:
                        cur_lay_dict["seg_end"] = seg_count
                    cur_layer_idx = len(layers)
                    cur_lay_dict = {
                        "index": cur_layer_idx,
                        "z": round(cur_z, 4),
                        "seg_start": seg_count,
                        "seg_end": seg_count,
                        "extrude_count": 0,
                        "object": cur_object,
                    }
                    layers.append(cur_lay_dict)
                elif line.startswith("; printing object "):
                    cur_object = line[18:].strip()
                    if cur_lay_dict is not None and not cur_lay_dict["object"]:
                        cur_lay_dict["object"] = cur_object
                elif line.startswith("; stop printing object"):
                    cur_object = ""
                elif line.startswith("; MESH:"):
                    name_m = line[7:].strip()
                    cur_object = "" if name_m.upper() == "NONMESH" else name_m
                elif not header_colors and ("filament_colour" in line or "filament_color" in line):
                    if "=" in line:
                        cols = _extract_hex_colors(line.split("=", 1)[1])
                        if cols:
                            header_colors = cols
                elif not meta_print_seq and "print_sequence" in line and "=" in line:
                    meta_print_seq = line.split("=", 1)[1].strip()
                elif not meta_time and "estimated printing time" in line and "=" in line:
                    meta_time = line.split("=", 1)[1].strip()
                elif not meta_filament_g and "total filament used [g]" in line and "=" in line:
                    meta_filament_g = line.split("=", 1)[1].strip()
                elif not meta_layer_h and line.startswith("; layer_height") and "=" in line:
                    meta_layer_h = line.split("=", 1)[1].strip()
                continue

            # Inline-Kommentar abschneiden
            semi = line.find(";")
            if semi != -1:
                line = line[:semi].strip()
                if not line:
                    continue

            ch0 = line[0]
            if ch0 == "G" or ch0 == "g":
                parts = line.split()
                cmd = parts[0]
                if cmd == "G1" or cmd == "G0" or cmd == "g1" or cmd == "g0" or cmd == "G01" or cmd == "G00":
                    nx = cur_x
                    ny = cur_y
                    nz = cur_z
                    ne = cur_e
                    has_e = False
                    has_xyz = False
                    for tok in parts[1:]:
                        c = tok[0]
                        if c == "X" or c == "x":
                            try:
                                v = _float(tok[1:]) * unit_scale
                                nx = v if abs_xyz else (cur_x + v)
                                has_xyz = True
                            except ValueError:
                                pass
                        elif c == "Y" or c == "y":
                            try:
                                v = _float(tok[1:]) * unit_scale
                                ny = v if abs_xyz else (cur_y + v)
                                has_xyz = True
                            except ValueError:
                                pass
                        elif c == "Z" or c == "z":
                            try:
                                v = _float(tok[1:]) * unit_scale
                                nz = v if abs_xyz else (cur_z + v)
                                has_xyz = True
                            except ValueError:
                                pass
                        elif c == "E" or c == "e":
                            try:
                                v = _float(tok[1:])
                                ne = v if abs_e else (cur_e + v)
                                has_e = True
                            except ValueError:
                                pass
                    de = (ne - cur_e) if has_e else 0.0
                    if has_xyz:
                        is_ext = de > 1e-7
                        seg_t = cur_type if is_ext else TYPE_TRAVEL
                        # Mikro-Segmente derselben Extrusionsbahn bei sehr grossen Dateien sanft zusammenfassen
                        if is_ext and min_extrude_len_sq > 0.0:
                            if not emit_pending:
                                emit_x, emit_y, emit_z = cur_x, cur_y, cur_z
                                emit_type, emit_tool = seg_t, cur_tool
                                emit_pending = True
                            dx_e = nx - emit_x
                            dy_e = ny - emit_y
                            dz_e = nz - emit_z
                            d2 = dx_e * dx_e + dy_e * dy_e + dz_e * dz_e
                            if seg_t == emit_type and cur_tool == emit_tool and abs(dz_e) < 1e-4 and d2 < min_extrude_len_sq:
                                cur_x, cur_y, cur_z = nx, ny, nz
                                if has_e:
                                    cur_e = ne
                                continue
                            x0, y0, z0 = emit_x, emit_y, emit_z
                            emit_x, emit_y, emit_z = nx, ny, nz
                            emit_type, emit_tool = seg_t, cur_tool
                        else:
                            if emit_pending and (abs(cur_x - emit_x) > 1e-4 or abs(cur_y - emit_y) > 1e-4 or abs(cur_z - emit_z) > 1e-4):
                                # Offenes Rest-Mikrosegment abschliessen
                                if cur_lay_dict is None:
                                    cur_layer_idx = 0
                                    cur_lay_dict = {"index": 0, "z": round(cur_z, 4), "seg_start": 0, "seg_end": 0, "extrude_count": 0, "object": cur_object}
                                    layers.append(cur_lay_dict)
                                lc = cur_layer_idx if cur_layer_idx < 65535 else 65535
                                tc = emit_tool if 0 <= emit_tool < 16 else 0
                                pos_extend((emit_x, emit_y, emit_z, cur_x, cur_y, cur_z))
                                typ_extend((emit_type, emit_type))
                                tol_extend((tc, tc))
                                lay_extend((lc, lc))
                                type_counts[emit_type] += 1
                                tool_counts[tc] += 1
                                extrude_count += 1
                                cur_lay_dict["extrude_count"] += 1
                                seg_count += 1
                            emit_pending = False
                            x0, y0, z0 = cur_x, cur_y, cur_z

                        dx = nx - x0
                        dy = ny - y0
                        dz = nz - z0
                        d2 = dx * dx + dy * dy + dz * dz
                        if d2 > 1e-12:
                            if is_ext:
                                if not seen_layer_marker:
                                    if last_extrude_z is None or abs(nz - last_extrude_z) > 0.02:
                                        if cur_lay_dict is not None:
                                            cur_lay_dict["seg_end"] = seg_count
                                        cur_layer_idx = len(layers)
                                        cur_lay_dict = {"index": cur_layer_idx, "z": round(nz, 4), "seg_start": seg_count, "seg_end": seg_count, "extrude_count": 0, "object": cur_object}
                                        layers.append(cur_lay_dict)
                                elif cur_lay_dict is None:
                                    cur_layer_idx = 0
                                    cur_lay_dict = {"index": 0, "z": round(nz, 4), "seg_start": 0, "seg_end": 0, "extrude_count": 0, "object": cur_object}
                                    layers.append(cur_lay_dict)
                                if (z0 if z0 < nz else nz) + 0.05 < max_extrude_z_seen and cur_layer_idx > 0:
                                    has_z_drop = True
                                if nz > max_extrude_z_seen:
                                    max_extrude_z_seen = nz
                                last_extrude_z = nz
                                extrude_count += 1
                                cur_lay_dict["extrude_count"] += 1
                                if cur_object and not cur_lay_dict["object"]:
                                    cur_lay_dict["object"] = cur_object
                                if x0 < min_x: min_x = x0
                                if nx < min_x: min_x = nx
                                if y0 < min_y: min_y = y0
                                if ny < min_y: min_y = ny
                                if z0 < min_z: min_z = z0
                                if nz < min_z: min_z = nz
                                if x0 > max_x: max_x = x0
                                if nx > max_x: max_x = nx
                                if y0 > max_y: max_y = y0
                                if ny > max_y: max_y = ny
                                if z0 > max_z: max_z = z0
                                if nz > max_z: max_z = nz
                                tc = cur_tool if 0 <= cur_tool < 16 else 0
                                tool_counts[tc] += 1
                            else:
                                if cur_lay_dict is None:
                                    cur_layer_idx = 0
                                    cur_lay_dict = {"index": 0, "z": round(nz, 4), "seg_start": 0, "seg_end": 0, "extrude_count": 0, "object": cur_object}
                                    layers.append(cur_lay_dict)
                                travel_count += 1
                                tc = cur_tool if 0 <= cur_tool < 16 else 0

                            lc = cur_layer_idx if cur_layer_idx < 65535 else 65535
                            pos_extend((x0, y0, z0, nx, ny, nz))
                            typ_extend((seg_t, seg_t))
                            tol_extend((tc, tc))
                            lay_extend((lc, lc))
                            type_counts[seg_t] += 1
                            total_length += sqrt(d2)
                            seg_count += 1

                        cur_x, cur_y, cur_z = nx, ny, nz
                    if has_e:
                        cur_e = ne
                    continue

                cmd_u = cmd.upper()
                if cmd_u in ("G2", "G3", "G02", "G03"):
                    emit_pending = False
                    cw = cmd_u in ("G2", "G02")
                    nx, ny, nz, ne = cur_x, cur_y, cur_z, cur_e
                    i_off = j_off = k_off = r_val = None
                    has_e = False
                    for tok in parts[1:]:
                        if len(tok) < 2:
                            continue
                        code = tok[0].upper()
                        try:
                            val = _float(tok[1:])
                        except ValueError:
                            continue
                        if code == "X":
                            nx = val * unit_scale if abs_xyz else (cur_x + val * unit_scale)
                        elif code == "Y":
                            ny = val * unit_scale if abs_xyz else (cur_y + val * unit_scale)
                        elif code == "Z":
                            nz = val * unit_scale if abs_xyz else (cur_z + val * unit_scale)
                        elif code == "I":
                            i_off = val * unit_scale
                        elif code == "J":
                            j_off = val * unit_scale
                        elif code == "K":
                            k_off = val * unit_scale
                        elif code == "R":
                            r_val = val * unit_scale
                        elif code == "E":
                            ne = val if abs_e else (cur_e + val)
                            has_e = True
                    de = (ne - cur_e) if has_e else 0.0
                    is_ext = de > 1e-7
                    seg_t = cur_type if is_ext else TYPE_TRAVEL
                    arc_pts = _tessellate_arc(
                        cur_x, cur_y, cur_z, nx, ny, nz, cw, arc_plane,
                        i_off, j_off, k_off, r_val,
                        max_chord_err=arc_chord_err, max_segs=arc_max_segs,
                    )
                    arc_count += 1
                    px, py, pz = cur_x, cur_y, cur_z
                    if is_ext:
                        if not seen_layer_marker:
                            if last_extrude_z is None or abs(nz - last_extrude_z) > 0.02:
                                if cur_lay_dict is not None:
                                    cur_lay_dict["seg_end"] = seg_count
                                cur_layer_idx = len(layers)
                                cur_lay_dict = {"index": cur_layer_idx, "z": round(nz, 4), "seg_start": seg_count, "seg_end": seg_count, "extrude_count": 0, "object": cur_object}
                                layers.append(cur_lay_dict)
                        elif cur_lay_dict is None:
                            cur_layer_idx = 0
                            cur_lay_dict = {"index": 0, "z": round(nz, 4), "seg_start": 0, "seg_end": 0, "extrude_count": 0, "object": cur_object}
                            layers.append(cur_lay_dict)
                        if (cur_z if cur_z < nz else nz) + 0.05 < max_extrude_z_seen and cur_layer_idx > 0:
                            has_z_drop = True
                        if nz > max_extrude_z_seen:
                            max_extrude_z_seen = nz
                        last_extrude_z = nz
                    elif cur_lay_dict is None:
                        cur_layer_idx = 0
                        cur_lay_dict = {"index": 0, "z": round(nz, 4), "seg_start": 0, "seg_end": 0, "extrude_count": 0, "object": cur_object}
                        layers.append(cur_lay_dict)
                    lc = cur_layer_idx if cur_layer_idx < 65535 else 65535
                    tc = cur_tool if 0 <= cur_tool < 16 else 0
                    for ax, ay, az in arc_pts:
                        dx = ax - px
                        dy = ay - py
                        dz = az - pz
                        d2 = dx * dx + dy * dy + dz * dz
                        if d2 > 1e-12:
                            pos_extend((px, py, pz, ax, ay, az))
                            typ_extend((seg_t, seg_t))
                            tol_extend((tc, tc))
                            lay_extend((lc, lc))
                            type_counts[seg_t] += 1
                            total_length += sqrt(d2)
                            seg_count += 1
                            if is_ext:
                                extrude_count += 1
                                cur_lay_dict["extrude_count"] += 1
                                tool_counts[tc] += 1
                                if px < min_x: min_x = px
                                if ax < min_x: min_x = ax
                                if py < min_y: min_y = py
                                if ay < min_y: min_y = ay
                                if pz < min_z: min_z = pz
                                if az < min_z: min_z = az
                                if px > max_x: max_x = px
                                if ax > max_x: max_x = ax
                                if py > max_y: max_y = py
                                if ay > max_y: max_y = ay
                                if pz > max_z: max_z = pz
                                if az > max_z: max_z = az
                            else:
                                travel_count += 1
                        px, py, pz = ax, ay, az
                    cur_x, cur_y, cur_z = nx, ny, nz
                    if has_e:
                        cur_e = ne
                elif cmd_u == "G90":
                    abs_xyz = True
                elif cmd_u == "G91":
                    abs_xyz = False
                elif cmd_u == "G92":
                    emit_pending = False
                    for tok in parts[1:]:
                        if len(tok) < 2:
                            continue
                        code = tok[0].upper()
                        try:
                            val = _float(tok[1:])
                        except ValueError:
                            continue
                        if code == "X":
                            cur_x = val * unit_scale
                        elif code == "Y":
                            cur_y = val * unit_scale
                        elif code == "Z":
                            cur_z = val * unit_scale
                        elif code == "E":
                            cur_e = val
                elif cmd_u == "G17":
                    arc_plane = 17
                elif cmd_u == "G18":
                    arc_plane = 18
                elif cmd_u == "G19":
                    arc_plane = 19
                elif cmd_u == "G20":
                    unit_scale = 25.4
                elif cmd_u == "G21":
                    unit_scale = 1.0
                continue

            if ch0 == "M" or ch0 == "m":
                cmd = line.split(None, 1)[0].upper()
                if cmd == "M82":
                    abs_e = True
                elif cmd == "M83":
                    abs_e = False
                continue

            if ch0 == "T" or ch0 == "t":
                cmd = line.split(None, 1)[0]
                if len(cmd) >= 2 and cmd[1:].isdigit():
                    t_num = int(cmd[1:])
                    if 0 <= t_num < 16:
                        cur_tool = t_num
                continue

            if line.startswith("EXCLUDE_OBJECT_START"):
                idx_n = line.find("NAME=")
                if idx_n != -1:
                    cur_object = line[idx_n + 5:].strip().split()[0]
                    if cur_lay_dict is not None and not cur_lay_dict["object"]:
                        cur_lay_dict["object"] = cur_object
            elif line.startswith("EXCLUDE_OBJECT_END"):
                cur_object = ""

    if cur_lay_dict is not None:
        cur_lay_dict["seg_end"] = seg_count

    # Leere Anfangs-/Endschichten ohne jegliche Segmente entfernen, Indizes aber fortlaufend halten
    non_empty_layers = [lay for lay in layers if lay["seg_end"] > lay["seg_start"]]
    if not non_empty_layers:
        non_empty_layers = [{"index": 0, "z": 0.0, "seg_start": 0, "seg_end": seg_count,
                             "extrude_count": extrude_count, "object": ""}]
    else:
        # Falls leere Schichten gefiltert wurden, layer_index im Layer-Array angleichen
        if len(non_empty_layers) != len(layers):
            old_to_new = {lay["index"]: new_i for new_i, lay in enumerate(non_empty_layers)}
            for i in range(len(layers_arr)):
                layers_arr[i] = old_to_new.get(layers_arr[i], 0)
            for new_i, lay in enumerate(non_empty_layers):
                lay["index"] = new_i

    if not math.isfinite(min_x):
        bbox = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    else:
        bbox = [
            [round(min_x, 3), round(min_y, 3), round(min_z, 3)],
            [round(max_x, 3), round(max_y, 3), round(max_z, 3)],
        ]

    # Werkzeug-Palette zusammenbauen (Priorität: slice.json-Spulenfarben > G-Code-Header > Default)
    tools_meta = []
    for t in range(16):
        if tool_counts[t] == 0 and t > 0:
            continue
        col = None
        if slot_colors and t in slot_colors:
            col = slot_colors[t]
        elif t < len(header_colors):
            col = header_colors[t]
        else:
            col = DEFAULT_TOOL_COLORS[t % len(DEFAULT_TOOL_COLORS)]
        tools_meta.append({
            "tool": t,
            "label": f"T{t}",
            "color": col,
            "count": tool_counts[t],
        })

    types_meta = [
        {**td, "count": type_counts[td["id"]]}
        for td in TYPE_DEFS
    ]

    seq_detected = meta_print_seq or ("by object" if has_z_drop else "by layer")

    meta = {
        "file": gcode_path.name,
        "size_bytes": size_bytes,
        "seg_count": seg_count,
        "extrude_seg_count": extrude_count,
        "travel_seg_count": travel_count,
        "arc_count": arc_count,
        "total_length_mm": round(total_length, 1),
        "bbox": bbox,
        "types": types_meta,
        "tools": tools_meta,
        "layers": non_empty_layers,
        "print_sequence": seq_detected,
        "info": {
            "time": meta_time,
            "filament_g": meta_filament_g,
            "layer_height": meta_layer_h,
        },
    }

    json_bytes = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad_len = (-len(json_bytes)) % 4
    if pad_len:
        json_bytes += b" " * pad_len

    # Little-Endian sicherstellen (auf x86/ARM Windows/Linux standardmässig LE)
    pos_bytes = positions.tobytes()
    lay_bytes = layers_arr.tobytes()
    header = struct.pack("<4sIIIIIII", MAGIC, FORMAT_VERSION, len(json_bytes), seg_count, 0, 0, 0, 0)

    return b"".join((header, json_bytes, pos_bytes, bytes(types_arr), bytes(tools_arr), lay_bytes))


def _slot_colors_from_project(project_dir: Path) -> dict[int, str]:
    sj_path = project_dir / "out" / "slice.json"
    if not sj_path.is_file():
        return {}
    try:
        sj = json.loads(sj_path.read_text(encoding="utf-8"))
        out: dict[int, str] = {}
        for sl in sj.get("slots") or []:
            if "tool" in sl and sl.get("color"):
                out[int(sl["tool"])] = str(sl["color"]).upper()
        return out
    except Exception:
        return {}


def get_preview_binary(project_dir: Path, filename: str | None = None) -> tuple[bytes, Path]:
    """Liefert das STPG-Binärpaket für eine Projekt-G-Code-Datei (mit Festplatten-Cache)."""
    gcode_path = resolve_project_gcode(project_dir, filename)
    st = gcode_path.stat()
    slot_colors = _slot_colors_from_project(project_dir)
    sig_src = f"{gcode_path.name}|{st.st_mtime_ns}|{st.st_size}|{sorted(slot_colors.items())}"
    cache_key = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:20]
    cache_dir = project_dir / "out" / CACHE_SUBDIR
    cache_file = cache_dir / f"v{FORMAT_VERSION}_{cache_key}.stpgc"
    if cache_file.is_file():
        try:
            data = cache_file.read_bytes()
            if len(data) >= 32 and data[:4] == MAGIC:
                return data, gcode_path
        except OSError:
            pass

    data = parse_gcode_to_binary(gcode_path, slot_colors=slot_colors)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        # Atomisch schreiben, damit parallele Requests keine halbe Datei lesen
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".stpgc", dir=cache_dir)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            Path(tmp_name).replace(cache_file)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    except OSError:
        pass
    return data, gcode_path

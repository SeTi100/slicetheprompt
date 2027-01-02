"""Slicen mit Spulenwahl (CFS) und Freigabe-Token; Druckstart nur für genau den gezeigten G-Code.

Werkzeug-Nummer = logischer CFS-Platz: T0 = T1A, T1 = T1B, … (siehe slicetheprompt.cfs).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import secrets
import shutil
import time
from pathlib import Path

from . import cfs as cfsmod, plate_layout, spulen
from .anycubic import KobraLan
from .config import STANDARD_DRUCKER, STATE_DIR, load_config, material_cfg, printer_id, project_dir, project_printer
from .moonraker import Moonraker, PrinterError
from .pipeline import body_names, body_slug, load_spec, render
from .slicer import filament_file, gcode_info, gcode_safety, normalize_print_sequence, slice_model
from .stlio import read_stl
from .threemf import write_multiobject_3mf, write_multipart_3mf

APPROVALS = STATE_DIR / "approvals.json"
TOKEN_TTL_S = 6 * 3600
BUSY = {"printing", "paused"}


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load() -> dict:
    if APPROVALS.exists():
        return json.loads(APPROVALS.read_text(encoding="utf-8"))
    return {}


def _save(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    APPROVALS.write_text(json.dumps(d, indent=2), encoding="utf-8")


def _per_body(value, names: list[str]) -> dict:
    """spec-Wert (None | str | dict) → {Körper: Wert}."""
    if isinstance(value, dict):
        return {n: value.get(n) for n in names}
    return {n: value for n in names}


def _plan_ohne_abfrage(names: list[str], want: dict, prof_want: dict, material: str, cfg: dict,
                       catalog: dict, default_by_type: dict) -> tuple[list[dict], list[str]]:
    """Werkzeuge verteilen, wenn die Belegung des Druckers nicht abgefragt werden kann (Kobra S1 mit ACE).
    Platzangaben (T1A–T1D) gelten, Farben bekommen der Reihe nach freie Plätze; gleicher Wunsch = gleicher Platz."""
    platz = [f"T1{b}" for b in "ABCD"][:cfg["printer"].get("werkzeuge", 4)]
    keys = {}
    for n in names:
        w = want[n].strip() if isinstance(want[n], str) else want[n]
        if w and not isinstance(w, str):
            raise LookupError(f"Filament für '{n}' nicht lesbar: {w!r}")
        if w and re.fullmatch(r"T\d+[A-Z]", w, re.I):
            if w.upper() not in platz:
                raise LookupError(f"Platz {w.upper()} gibt es am {cfg['printer']['name']} nicht "
                                  f"(vorhanden: {', '.join(platz)})")
            keys[n] = (w.upper(), None)
        elif w:
            farbe = cfsmod.COLOR_NAMES.get(w.lower()) or cfsmod._hex(w)
            if not farbe:
                raise LookupError(f"'{w}' ist weder Platz (z. B. T1C) noch bekannte Farbe")
            keys[n] = (None, (farbe, prof_want[n]))
        else:
            keys[n] = (None, (None, prof_want[n]))
    frei = [p for p in platz if p not in {k[0] for k in keys.values()}]
    tool_of = {}
    plan = []
    for n in names:
        slot, wunsch = keys[n]
        if not slot:
            if wunsch not in tool_of:
                if not frei:
                    raise LookupError(f"Mehr als {len(platz)} verschiedene Filamente – der {cfg['printer']['name']} hat "
                                      f"{len(platz)} Plätze")
                tool_of[wunsch] = frei.pop(0)
            slot = tool_of[wunsch]
        prof = prof_want[n] or default_by_type.get(material)
        farbe = wunsch[0] if wunsch else None
        plan.append({"body": n, "slot": slot, "tool": platz.index(slot),
                     "type": (catalog.get(prof) or {}).get("type") or material.upper(),
                     "color": f"#{farbe}" if farbe else None, "color_name": want[n] if farbe else None,
                     "code": None, "remain_pct": None, "profile": prof})
    belegt = {p["slot"]: f"{p['slot']} = {p['type']}" + (f" {p['color_name']}" if p["color_name"] else "") for p in plan}
    return plan, ["Belegung der Spulen ist nicht bekannt. Vor dem Druck selbst prüfen: "
                  + ", ".join(belegt[k] for k in sorted(belegt)) + "."]


def _plan_kobra(names: list[str], want: dict, prof_want: dict, material: str, cfg: dict, catalog: dict,
                default_by_type: dict, state: dict) -> tuple[list[dict], list[str]]:
    """Spulen für den Kobra S1: aus dem ACE, sonst von der externen Spule, sonst ohne Abfrage verteilen."""
    def eintrag(n: str, s: dict, tool: int) -> dict:
        return {"body": n, "slot": s["slot"], "tool": tool,
                **{k: s.get(k) for k in ("type", "color", "color_name", "code", "remain_pct")},
                "profile": prof_want[n] or default_by_type.get((s["type"] or "").lower()) or default_by_type.get(material)}

    ext = state.get("external")
    will_ext = [isinstance(want[n], str) and want[n].strip().upper() == "EXT" for n in names]
    im_ace = any(s["loaded"] for s in state["slots"])
    if any(will_ext) or (ext and not im_ace):
        if any(will_ext) and not all(will_ext):
            raise LookupError("Externe Spule (EXT) und ACE lassen sich in einem Druck nicht mischen")
        if not ext:      # nicht jede Firmware meldet sie; ausdrücklich verlangt gilt sie als eingelegt
            ext = {"slot": "EXT", "type": material.upper()}
            return ([eintrag(n, ext, 0) for n in names],
                    [f"Druck von der externen Spule. Der Drucker meldet sie nicht: selbst prüfen, dass {material.upper()} "
                     "eingelegt ist."])
        if not all(will_ext) and len({w for w in want.values() if w}) > 1:
            raise LookupError("Im ACE ist nichts geladen und die externe Spule hat nur eine Farbe – mehrfarbig geht so nicht")
        if (ext["type"] or "").lower() != material:
            raise LookupError(f"Externe Spule ist {ext['type']}, gewünscht ist {material.upper()}")
        return [eintrag(n, ext, 0) for n in names], ["Druck von der externen Spule, ohne ACE."]
    if im_ace:
        plan = []
        for n in names:
            w = want[n]
            fest = isinstance(w, str) and re.fullmatch(r"T\d+[A-Z]", w.strip(), re.I)
            s = cfsmod.choose_slot(w, None if fest else material, state)
            plan.append(eintrag(n, s, s["tool"]))
        return plan, []
    plan, notes = _plan_ohne_abfrage(names, want, prof_want, material, cfg, catalog, default_by_type)
    if state.get("error"):
        notes.append(state["error"])
    return plan, notes


def _import_bodies_info(d: Path, plate: str | None = None) -> tuple[dict, list[dict]]:
    """Körper einer importierten 3MF-Platte mit eindeutigen Namen und Original-Metadaten laden."""
    from . import import3mf
    prev = import3mf.preview(d)
    plates = prev.get("plates") or []
    active_plate = plate if plate in {p["id"] for p in plates} else (plates[0]["id"] if plates else "1")
    raw_bodies = [b for b in prev["bodies"] if b["plate"] == active_plate] or prev["bodies"]
    seen: dict[str, int] = {}
    bodies = []
    for b in raw_bodies:
        base = b.get("name") or b["id"]
        count = seen.get(base, 0) + 1
        seen[base] = count
        unique_name = base if count == 1 else f"{base} #{count}"
        bodies.append({**b, "plan_name": unique_name})
    return prev, bodies


def _choose_slot_or_fallback(want, material: str, state: dict, fallback_index: int,
                             notes: list[str], body_label: str) -> dict:
    """Spule wählen; schlägt eine aus einer 3MF stammende Wunschfarbe fehl, ehrlich auf Material-Spule ausweichen."""
    explicit_slot = isinstance(want, str) and re.fullmatch(r"T\d+[A-Z]", want.strip(), re.I)
    try:
        return cfsmod.choose_slot(want, None if explicit_slot else material, state)
    except LookupError as exc:
        if not want or explicit_slot:
            raise
        # Wenn eine 3MF eine bestimmte Farbe nennt, die nicht im CFS/ACE liegt, nächste Spule wählen
        loaded = [s for s in state.get("slots", []) if s.get("loaded")]
        mat_slots = [s for s in loaded if (s.get("type") or "").lower() == material.lower()]
        pool = mat_slots or loaded
        if not pool:
            raise exc
        chosen = pool[fallback_index % len(pool)]
        notes.append(
            f"3MF-Farbe {want} für '{body_label}' nicht geladen – nutze {chosen['slot']} "
            f"({chosen.get('color_name') or chosen.get('color') or chosen.get('type')})."
        )
        return chosen


def _split_connected_meshes(tris: np.ndarray) -> list[np.ndarray]:
    """Zerlegt ein Dreiecksnetz (N, 3, 3) anhand gemeinsamer Ecken in unverbundene Volumenkörper."""
    return plate_layout.split_connected_meshes(tris)


def _apply_object_layout(obj: dict, obj_key: str, layout_objs: dict[str, dict]) -> dict:
    """Wendet dx/dy/rot_z aus plate_layout.json um den Objekt-Mittelpunkt auf alle Teilkörper an."""
    tf = layout_objs.get(obj_key)
    if not tf:
        return obj
    dx = float(tf.get("dx", 0.0))
    dy = float(tf.get("dy", 0.0))
    rot_z = float(tf.get("rot_z", 0.0))
    if abs(dx) < 1e-9 and abs(dy) < 1e-9 and abs(rot_z % 360.0) < 1e-9:
        return obj
    import numpy as np
    all_pts = np.concatenate([np.asarray(p["tris"], dtype=np.float64).reshape(-1, 3) for p in obj["parts"]], axis=0)
    pmin, pmax = all_pts.min(axis=0), all_pts.max(axis=0)
    center_xy = (float(0.5 * (pmin[0] + pmax[0])), float(0.5 * (pmin[1] + pmax[1])))
    new_parts = []
    for p in obj["parts"]:
        new_parts.append({
            **p,
            "tris": plate_layout.apply_transform_to_tris(p["tris"], center_xy, dx, dy, rot_z),
        })
    return {**obj, "parts": new_parts}


def _group_cad_bodies_into_objects(
    body_entries: list[tuple[str, object, int, dict]],
    object_name: str,
    separate_disjoint: bool = True,
    layout_objs: dict[str, dict] | None = None,
) -> list[dict]:
    """Gruppiert CAD-Körper zu Druckobjekten: räumlich getrennte Körper werden eigene <object>s,
    sich berührende/ineinanderliegende Körper (z. B. Mehrfarb-Einlage) bleiben zusammen in einem Objekt."""
    import numpy as np
    layout_objs = layout_objs or {}
    if len(body_entries) <= 1 or not separate_disjoint:
        obj = {
            "name": object_name,
            "extruder": int(body_entries[0][2]),
            "settings": {},
            "parts": [
                {"name": name, "tris": tris, "extruder": int(ext), "settings": cfg_b}
                for name, tris, ext, cfg_b in body_entries
            ],
        }
        return [_apply_object_layout(obj, "cad_0", layout_objs)]

    bboxes = []
    for _, tris, _, _ in body_entries:
        pts = np.asarray(tris, dtype=np.float64).reshape(-1, 3)
        bboxes.append((pts.min(axis=0), pts.max(axis=0)))

    clusters = plate_layout.group_disjoint_bboxes(bboxes, tol=0.25)

    if len(clusters) == 1:
        obj = {
            "name": object_name,
            "extruder": int(body_entries[0][2]),
            "settings": {},
            "parts": [
                {"name": name, "tris": tris, "extruder": int(ext), "settings": cfg_b}
                for name, tris, ext, cfg_b in body_entries
            ],
        }
        return [_apply_object_layout(obj, "cad_0", layout_objs)]

    objects = []
    for idxs in clusters:
        parts = [
            {
                "name": body_entries[i][0],
                "tris": body_entries[i][1],
                "extruder": int(body_entries[i][2]),
                "settings": body_entries[i][3],
            }
            for i in idxs
        ]
        first_name = parts[0]["name"]
        obj_key = f"cad_{body_slug(first_name)}"
        name = first_name if len(parts) == 1 else f"{object_name}_{first_name}"
        obj = {
            "name": name,
            "extruder": parts[0]["extruder"],
            "settings": {},
            "parts": parts,
        }
        objects.append(_apply_object_layout(obj, obj_key, layout_objs))
    return objects


def _build_import_slice_objects(
    d: Path,
    plan: list[dict],
    bed: dict,
    je_koerper: dict,
    plate: str | None = None,
    layout_objs: dict[str, dict] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """Erzeugt getrennte 3MF-Objekte samt Einstellungen, Subtypen, Werkzeugzuordnung und Bett-Layout."""
    import numpy as np
    from . import meshcheck as mc

    layout_objs = layout_objs or {}
    prev, bodies = _import_bodies_info(d, plate=plate)
    raw_meshes = [read_stl(d / b["stl"]) for b in bodies]
    combined = np.concatenate(raw_meshes, axis=0)
    placed = mc.place_on_bed(combined, (bed["x"], bed["y"]))
    shift = (placed - combined).reshape(-1, 3)[0]

    plan_by_body = {p["body"]: p for p in plan}
    default_plan = plan[0]

    # Gruppieren nach (object_id, instance) in Originalreihenfolge → getrennte 3MF-Objekte bleiben getrennt
    grouped: dict[tuple[str, int], list[tuple[dict, np.ndarray]]] = {}
    for b, tris in zip(bodies, raw_meshes):
        key = (str(b.get("object_id", b["id"])), int(b.get("instance", 0)))
        grouped.setdefault(key, []).append((b, tris + shift))

    objects: list[dict] = []
    for (oid, inst), group in grouped.items():
        obj_key = f"obj_{oid}_{inst}"
        first_b = group[0][0]
        obj_name = first_b.get("object_name") or first_b["plan_name"]
        obj_settings = dict(first_b.get("object_settings") or {})
        parts = []
        for b, shifted_tris in group:
            p_entry = (
                plan_by_body.get(b["plan_name"])
                or plan_by_body.get(b.get("name"))
                or plan_by_body.get(f"extruder_{b.get('extruder', 1)}")
                or default_plan
            )
            p_settings = dict(b.get("part_settings") or {})
            for key_cand in (b["plan_name"], b.get("name"), obj_name):
                if key_cand and key_cand in je_koerper:
                    p_settings.update({k: str(v) for k, v in je_koerper[key_cand].items()})
            parts.append({
                "name": b["plan_name"],
                "tris": shifted_tris,
                "extruder": int(p_entry["tool"]) + 1,
                "subtype": b.get("subtype") or "normal_part",
                "settings": p_settings,
            })
        obj = {
            "name": obj_name,
            "extruder": parts[0]["extruder"],
            "settings": obj_settings,
            "parts": parts,
        }
        objects.append(_apply_object_layout(obj, obj_key, layout_objs))

    proj_overrides = dict(prev.get("project_settings") or {})
    return objects, proj_overrides


def plan_filaments(project: str, material: str | None = None, filament=None, profile=None) -> dict:
    """Spulen und Profile für ein Projekt bestimmen (ohne zu slicen)."""
    from . import import3mf
    d = project_dir(project)
    cfg = load_config(project_printer(d))
    spec = load_spec(d)
    material = (material or spec.get("material") or cfg.get("default_material", "pla")).lower()
    material_cfg(cfg, material)

    is_import = import3mf.project_kind(d) == "import"
    import_colors: dict[str, str] = {}
    import_ext_index: dict[str, int] = {}
    if is_import:
        _, ibodies = _import_bodies_info(d)
        distinct_ext = sorted({int(b.get("extruder", 1)) for b in ibodies})
        user_fil = filament if filament is not None else spec.get("filament")
        if len(distinct_ext) > 1 or isinstance(user_fil, dict):
            names = [b["plan_name"] for b in ibodies]
            for b in ibodies:
                import_ext_index[b["plan_name"]] = int(b.get("extruder", 1)) - 1
                if b.get("color_explicit") and b.get("color"):
                    import_colors[b["plan_name"]] = b["color"]
        else:
            names = ["_teil"]
    else:
        names = body_names(d) or ["_teil"]

    raw_want = filament if filament is not None else spec.get("filament")
    want = _per_body(raw_want, names)
    from_3mf_color: set[str] = set()
    for n in names:
        if not want[n] and n in import_colors:
            want[n] = import_colors[n]
            from_3mf_color.add(n)

    prof_want = _per_body(profile if profile is not None else spec.get("filament_profile"), names)
    from .slicer import slicer_cfg
    s = slicer_cfg(drucker=cfg["drucker"])
    catalog = s.get("catalog") or {}
    default_by_type = {k: v for k, v in (s.get("filament") or {}).items()}

    if cfg["drucker"] != STANDARD_DRUCKER:
        state = {"connected": False, "slots": []}
        if cfg["printer"].get("host"):
            try:
                state = KobraLan(drucker=cfg["drucker"]).ace()
            except PrinterError as exc:
                state["error"] = str(exc)
        if state.get("slots") and any(sl.get("loaded") for sl in state["slots"]) and from_3mf_color:
            # ACE aktiv + 3MF-Farbwünsche: fehlende Exakt-Farbe ehrlich auf vorhandene Spule mappen
            notes = []
            plan = []
            for idx, n in enumerate(names):
                w = want[n]
                if n in from_3mf_color:
                    sl = _choose_slot_or_fallback(w, material, state, import_ext_index.get(n, idx), notes, n)
                else:
                    fest = isinstance(w, str) and re.fullmatch(r"T\d+[A-Z]", w.strip(), re.I)
                    sl = cfsmod.choose_slot(w, None if fest else material, state)
                plan.append({"body": n, "slot": sl["slot"], "tool": sl["tool"],
                             **{k: sl.get(k) for k in ("type", "color", "color_name", "code", "remain_pct")},
                             "profile": prof_want[n] or default_by_type.get((sl["type"] or "").lower()) or default_by_type.get(material)})
        else:
            plan, notes = _plan_kobra(names, want, prof_want, material, cfg, catalog, default_by_type, state)
        if len({p["type"] for p in plan}) > 1:
            notes.append("Materialmix – Haftung zwischen den Materialien ist schlecht.")
        return {"project": d.name, "drucker": cfg["drucker"], "material": material, "multicolor": names != ["_teil"],
                "plan": plan, "notes": notes, "cfs": state}

    notes = []
    try:
        state = Moonraker().cfs()
    except PrinterError as exc:
        state = {"connected": False, "slots": [], "error": str(exc)}
    use_cfs = state.get("connected") and any(sl["loaded"] for sl in state["slots"])
    if not use_cfs:
        notes.append("CFS nicht erreichbar oder leer – Werkzeug T0 und Standardprofil, Spule vor dem Start prüfen.")
    if use_cfs and not state.get("map_identity"):
        notes.append("CFS-Platzzuordnung (map) ist umgestellt – Werkzeugnummern wurden entsprechend umgerechnet.")

    plan = []
    for idx, n in enumerate(names):
        w = want[n]
        if use_cfs:
            if n in from_3mf_color:
                slot = _choose_slot_or_fallback(w, material, state, import_ext_index.get(n, idx), notes, n)
            else:
                explicit_slot = isinstance(w, str) and re.fullmatch(r"T[1-4][A-Da-d]", w.strip(), re.I)
                slot = cfsmod.choose_slot(w, None if explicit_slot else material, state)
            prof = prof_want[n] or cfsmod.match_profile(slot, catalog, default_by_type)
            plan.append({"body": n, "slot": slot["slot"], "tool": slot["tool"], "type": slot["type"],
                         "color": slot["color"], "color_name": slot["color_name"], "code": slot["code"],
                         "remain_pct": slot["remain_pct"], "profile": prof})
        else:
            tool = import_ext_index.get(n, 0) if (is_import and names != ["_teil"]) else 0
            prof = prof_want[n] or default_by_type.get(material)
            plan.append({"body": n, "slot": None, "tool": tool, "type": material.upper(),
                         "color": import_colors.get(n), "color_name": None, "code": None,
                         "remain_pct": None, "profile": prof})
    types = {p["type"] for p in plan}
    if len(types) > 1:
        notes.append(f"Materialmix {', '.join(sorted(types))} – Haftung zwischen den Materialien ist schlecht.")
    for p in plan:
        if p["remain_pct"] is not None and p["remain_pct"] < 15:
            notes.append(f"Spule {p['slot']} ist fast leer ({p['remain_pct']} %).")
    return {"project": d.name, "drucker": cfg["drucker"], "material": material, "multicolor": names != ["_teil"], "plan": plan,
            "notes": notes, "cfs": state}


def _gebaut_fuer(d: Path) -> set[str]:
    """Drucker, für die Modell und Drucklage zuletzt erzeugt wurden (ältere Projekte ohne Angabe: Hi)."""
    return {json.loads(p.read_text(encoding="utf-8")).get("drucker") or STANDARD_DRUCKER
            for p in (d / "out" / "build.json", d / "out" / "print.json") if p.exists()} or {STANDARD_DRUCKER}


def _freigeben(gcode: Path, projekt: str, drucker: str, quality: str, slots: list[dict]) -> str:
    token = secrets.token_hex(3)
    ap = _load()
    ap[token] = {"gcode": str(gcode), "sha256": _sha(gcode), "created": time.time(), "project": projekt,
                 "drucker": drucker, "quality": quality, "used": False, "slots": slots}
    _save(ap)
    return token


def release_gcode(path: str, drucker: str, slot: str = "EXT", material: str = "") -> dict:
    """Vorhandenen einfarbigen G-Code für den Kobra S1 prüfen und einen Freigabe-Token ausstellen (startet nichts).
    material: was laut Nutzer auf der externen Spule ist, falls der Drucker sie nicht meldet."""
    gcode = Path(path).resolve()
    if printer_id(drucker) == STANDARD_DRUCKER:
        raise ValueError("Freigabe vorhandener Dateien gibt es nur für den Kobra S1")
    if gcode.suffix.lower() != ".gcode" or not gcode.is_file():
        raise FileNotFoundError(f"Keine G-Code-Datei: {gcode}")
    cfg, info, ace = load_config(drucker), gcode_info(gcode), KobraLan(drucker=drucker).ace()
    slot = slot.strip().upper()
    spule = ace["external"] if slot == "EXT" else next((s for s in ace["slots"] if s["slot"] == slot and s["loaded"]), None)
    if not spule and slot == "EXT" and material:
        spule = {"slot": "EXT", "type": material.upper()}
    if not spule:
        raise LookupError(f"Drucker meldet auf {slot} keine Spule – am Drucker laden und Material setzen")
    s = {"body": "_single", "tool": 0 if slot == "EXT" else spule["tool"],
         **{k: spule.get(k) for k in ("slot", "type", "code", "color")}}
    problems = gcode_safety(info, cfg, None, expected_tools={s["tool"]: s["type"]})
    problems += _kobra_probleme(gcode, [s])
    if not info["filament_types"]:
        problems.append("Kein Material im G-Code angegeben")
    return {"gcode": str(gcode), "spule": s, "info": info, "blocked": problems,
            "approval_token": None if problems else _freigeben(gcode, gcode.stem, drucker, "", [s]),
            "hinweis": "Erst starten, wenn der Nutzer 'drucken' geschrieben hat und das Bett leer ist."}


def _kobra_probleme(gcode: Path, slots: list[dict]) -> list[str]:
    """Bei Druck ohne ACE löst jedes M117 nach dem ersten einen Filamentwechsel am Drucker aus."""
    if any(s["slot"] == "EXT" for s in slots):
        with open(gcode, encoding="utf-8", errors="replace") as f:
            if sum(z.startswith("M117") for z in f) > 1:
                return ["G-Code enthält mehrere M117, das löst beim Druck von der externen Spule Filamentwechsel aus"]
    return []


def _print_kobra(ap: dict, entry: dict, gcode: Path) -> dict:
    k = KobraLan(drucker=entry["drucker"])
    slots = entry["slots"]
    if not all(s.get("slot") for s in slots):
        raise PermissionError("Spulen waren beim Slicen nicht lesbar – Drucker einschalten und erneut slicen")
    probs = _kobra_probleme(gcode, slots)
    st = k.status()
    if st["busy"]:
        raise PrinterError(f"Drucker ist beschäftigt ({st['state']}). Laden und Vorheizen zählen dazu.")
    ace = k.ace()
    extern = slots[0]["slot"] == "EXT"
    if extern:
        ext = ace["external"]
        ace = {"connected": True, "slots": [{**ext, "tool": 0}] if ext else []}
    if not extern or ext:       # meldet der Drucker die externe Spule nicht, gilt die Angabe des Nutzers
        probs += _check_slots(entry, ace)
    if probs:
        raise PermissionError("Druck nicht gestartet: " + "; ".join(probs))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    stamm = re.sub(r"[^A-Za-z0-9_-]", "_", gcode.stem)[:70]
    name = k.hochladen(gcode, f"stp_{stamp}_{stamm}.gcode")
    # Vor dem Startbefehl verbrauchen: Auch bei unklarer Antwort darf er nie ein zweites Mal gesendet werden
    entry.update(used=True, started=time.time(), remote=name)
    _save(ap)
    start = k.starten(name, None if extern else [{f: s[f] for f in ("tool", "color", "type")}
                                                 for s in {s["tool"]: s for s in slots}.values()])
    try:
        spulen.abziehen(entry["drucker"], slots, gcode_info(gcode))
    except Exception:       # nur Anzeige; der Druck läuft schon
        pass
    try:
        st = k.status()
    except PrinterError:
        st = start
    return {"started": True, "remote_file": name, "slots": slots, "status": st}


def _timestamped_gcode_path(out_dir: Path, base: str) -> Path:
    """Erzeugt einen eindeutigen G-Code-Dateinamen mit Uhrzeit (HH-MM; Doppelpunkt ist unter Windows verboten).
    Bei mehreren Slices innerhalb derselben Minute werden Sekunden (-SS) angehängt."""
    now = dt.datetime.now()
    cand = out_dir / f"{base}_{now:%H-%M}.gcode"
    if not cand.exists():
        return cand
    cand = out_dir / f"{base}_{now:%H-%M-%S}.gcode"
    idx = 2
    while cand.exists():
        cand = out_dir / f"{base}_{now:%H-%M-%S}_{idx}.gcode"
        idx += 1
    return cand


def slice_project(project: str, material: str | None = None, quality: str | None = None,
                  filament=None, profile=None, print_sequence: str | None = None,
                  plate: str | None = None) -> dict:
    from . import import3mf, mesh_edit
    d = project_dir(project)
    drucker = project_printer(d)
    cfg = load_config(drucker)
    spec = load_spec(d)
    has_saved_layout = plate_layout.layout_path(d).is_file()
    saved_layout = plate_layout.load_layout(d) if has_saved_layout else {"objects": {}}
    layout_objs = saved_layout.get("objects") or {}
    quality = (quality or (saved_layout.get("quality") if has_saved_layout else None) or spec.get("qualitaet") or "standard").lower()
    if material in (None, "") and has_saved_layout and saved_layout.get("material"):
        material = saved_layout["material"]
    is_import = import3mf.project_kind(d) == "import"
    report_p = d / "out" / "report.json"
    if not report_p.exists() or _gebaut_fuer(d) != {drucker}:
        if is_import:
            mesh_edit.prepare_import(project, plate=plate)
        elif report_p.exists():
            raise RuntimeError(f"Teil wurde nicht für '{drucker}' gebaut (Drucker in spec.yaml geändert) – erst neu "
                               "prüfen (build_and_check), damit Toleranzen und Lage stimmen")
        else:
            raise RuntimeError("Erst prüfen (build_and_check), dann slicen")
    report = json.loads(report_p.read_text(encoding="utf-8"))
    if not report.get("passed"):
        raise RuntimeError("Prüfung nicht bestanden – Fehler zuerst beheben: "
                           + "; ".join(e["rule"] for e in report.get("errors", [])))

    fp = plan_filaments(project, material, filament, profile)
    plan = fp["plan"]
    notes = list(fp["notes"])
    # spec.yaml → slicer_je_koerper: {Körper: {Slicer-Schlüssel: Wert}}
    je_koerper = spec.get("slicer_je_koerper") or {}
    if not is_import:
        unknown = set(je_koerper) - {p["body"] for p in plan}
        if unknown:
            raise ValueError(f"slicer_je_koerper: unbekannte Körper {', '.join(sorted(map(str, unknown)))}")
    work = d / "out" / "slice"
    work.mkdir(parents=True, exist_ok=True)

    # Filamentliste positionsgenau: Position i = Werkzeug T(i-1); Lücken mit dem ersten Profil füllen
    max_tool = max(p["tool"] for p in plan)
    by_tool = {p["tool"]: filament_file(p["profile"], p["color"], work, drucker) for p in plan}
    filler = by_tool[plan[0]["tool"]]
    fil_files = [by_tool.get(t, filler) for t in range(max_tool + 1)]

    spec_seq_raw = print_sequence if print_sequence not in (None, "") else (
        saved_layout.get("print_sequence") if (has_saved_layout and saved_layout.get("print_sequence")) else (
            spec.get("druckreihenfolge") if spec.get("druckreihenfolge") is not None else spec.get("print_sequence")
        )
    )

    process_overrides: dict[str, str] = {}
    slice_objects: list[dict] | None = None

    if is_import:
        # 3MF-Import: Objekte bleiben getrennt inkl. Objekt-/Part-Einstellungen, Farben & Bett-Layout
        slice_objects, import_proj_overrides = _build_import_slice_objects(
            d, plan, cfg["printer"]["bed"], je_koerper, plate=plate, layout_objs=layout_objs
        )
        process_overrides.update(import_proj_overrides)
        seq = normalize_print_sequence(
            spec_seq_raw if spec_seq_raw not in (None, "") else import_proj_overrides.get("print_sequence")
        )
        process_overrides["print_sequence"] = seq
        model = write_multiobject_3mf(work / f"{d.name}.3mf", slice_objects)
        res = slice_model(model, fil_files, quality, outdir=work, drucker=drucker,
                          process_overrides=process_overrides or None)
    else:
        seq = normalize_print_sequence(spec_seq_raw)
        if seq == "by object":
            process_overrides["print_sequence"] = seq
        if fp["multicolor"]:
            entries = [
                (p["body"], read_stl(d / "out" / f"print_{body_slug(p['body'])}.stl"),
                 p["tool"] + 1, je_koerper.get(p["body"], {}))
                for p in plan
            ]
            slice_objects = _group_cad_bodies_into_objects(entries, d.name, separate_disjoint=True, layout_objs=layout_objs)
            model = write_multiobject_3mf(work / f"{d.name}.3mf", slice_objects)
            res = slice_model(model, fil_files, quality, outdir=work, drucker=drucker,
                              process_overrides=process_overrides or None)
        elif seq == "by object" or str(spec.get("objekte") or "").lower() in ("getrennt", "separate") or plate_layout.has_layout_transforms(saved_layout):
            # Einfarbiges CAD-Projekt mit mehreren getrennten Körpern oder Bett-Verschiebung → als 3MF slicen
            parts_tris = _split_connected_meshes(read_stl(d / "out" / "print.stl"))
            tool_1 = plan[0]["tool"] + 1
            slice_objects = [
                _apply_object_layout(
                    {
                        "name": d.name if len(parts_tris) == 1 else f"{d.name}_{idx + 1}",
                        "extruder": tool_1,
                        "settings": {},
                        "parts": [{"name": f"{d.name}_{idx + 1}", "tris": t, "extruder": tool_1, "settings": {}}],
                    },
                    f"cad_{idx}",
                    layout_objs,
                )
                for idx, t in enumerate(parts_tris)
            ]
            model = write_multiobject_3mf(work / f"{d.name}.3mf", slice_objects)
            res = slice_model(model, fil_files, quality, outdir=work, drucker=drucker,
                              process_overrides=process_overrides or None)
        else:
            res = slice_model(d / "out" / "print.stl", fil_files, quality, filament_ids=[plan[0]["tool"] + 1],
                              outdir=work, drucker=drucker, process_overrides=process_overrides or None)

    obj_names = [o["name"] for o in slice_objects] if slice_objects else [d.name]
    obj_settings_summary = {}
    if slice_objects:
        for o in slice_objects:
            merged_s = dict(o.get("settings") or {})
            for p_item in o.get("parts") or []:
                merged_s.update(p_item.get("settings") or {})
            if merged_s:
                obj_settings_summary[o["name"]] = merged_s
    if seq == "by object":
        if len(obj_names) <= 1:
            notes.append("Nach Objekt drucken ist aktiv, es wurde aber nur 1 Objekt erkannt.")
        else:
            notes.append(f"Nach Objekt drucken aktiv ({len(obj_names)} getrennte Objekte).")

    tag = "_".join(sorted({p["type"].lower() for p in plan}))
    fuer = "" if drucker == STANDARD_DRUCKER else f"_{drucker}"
    final = _timestamped_gcode_path(d / "out", f"{d.name}_{tag}_{quality}{fuer}")
    shutil.copyfile(res["gcode"], final)
    info = gcode_info(final)
    expected = {p["tool"]: p["type"] for p in plan}
    problems = gcode_safety(info, cfg, fp["material"], expected_tools=expected)

    # Vorschau in den echten Spulenfarben (bei Import-Projekten die Originalfarben erhalten)
    cols = {p["body"]: p["color"] for p in plan if p["color"]}
    if cols and not is_import:
        try:
            render(project, colors=cols if fp["multicolor"] else {"_single": plan[0]["color"]})
        except Exception:
            pass

    # Ohne Netzverbindung zum Drucker gibt es nichts zu starten, also auch keinen Freigabe-Token
    nur_datei = cfg["printer"].get("verbindung") == "datei"
    token = None
    if not problems and not nur_datei:
        token = _freigeben(final, d.name, drucker, quality,
                           [{k: p[k] for k in ("body", "slot", "tool", "type", "code", "color")} for p in plan])
    slots = [{"body": p["body"], "slot": p["slot"], "tool": p["tool"], "type": p["type"], "code": p["code"],
              "color": p["color"], "profile": p["profile"]} for p in plan]
    (d / "out" / "slice.json").write_text(json.dumps({"gcode": str(final), "drucker": drucker, "material": fp["material"],
                                                      "quality": quality, "print_sequence": seq, "objects": obj_names,
                                                      "slots": slots, "created": time.time()},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        from .kosten import for_gcode
        kosten = for_gcode(final, slots, fp["material"])
    except Exception as exc:  # Kosten sind Zusatzinfo, dürfen das Slicen nie scheitern lassen
        kosten = {"fehler": str(exc)}
    return {
        "gcode": str(final), "drucker": cfg["printer"]["name"], "quality": quality,
        "print_sequence": seq, "objekte": obj_names,
        **({"objekt_einstellungen": obj_settings_summary} if obj_settings_summary else {}),
        "filamente": [{"körper": (p["body"] if fp["multicolor"] else None), "spule": p["slot"],
                       "werkzeug": f"T{p['tool']}", "material": p["type"],
                       "farbe": f"{p['color_name']} {p['color']}" if p["color"] else None,
                       "rest_%": p["remain_pct"], "profil": p["profile"]} for p in plan],
        "time": info["time"], "filament_g": info["filament_g"], "filament_g_per_tool": info["filament_g_per_tool"],
        "filament_m": info["filament_m"], "layers": info["layers"], "layer_height": info["layer_height"],
        "tool_changes": info["tool_changes"], "max_nozzle_temp": info["max_nozzle_temp"],
        "max_bed_temp": info["max_bed_temp"], "hinweise": notes, "blocked": problems,
        "approval_token": token, "png": str(d / "out" / "render.png"),
        "slicer_dropped_options": res.get("dropped_options"),
        "kosten": kosten,
        "hinweis": f"Nur Datei: slicetheprompt kann den {cfg['printer']['name']} noch nicht ansprechen. Den G-Code selbst "
                   "auf den Drucker bringen und dort starten." if nur_datei else
                   "Erst nach ausdrücklichem 'drucken' des Nutzers upload_and_print mit diesem Token aufrufen.",
    }


def _check_slots(entry: dict, state: dict) -> list[str]:
    """Liegen beim Start noch dieselben Spulen auf denselben Werkzeugen?"""
    probs = []
    if not any(s.get("slot") for s in entry.get("slots", [])):
        return probs  # ohne CFS gesliced
    if not state.get("connected"):
        return ["CFS nicht verbunden"]
    by_slot = {s["slot"]: s for s in state["slots"]}
    for exp in entry["slots"]:
        cur = by_slot.get(exp["slot"])
        if not cur or not cur["loaded"]:
            probs.append(f"Spule {exp['slot']} ist nicht mehr geladen")
            continue
        if cur["tool"] != exp["tool"]:
            probs.append(f"Spule {exp['slot']} liegt jetzt auf T{cur['tool']} statt T{exp['tool']}")
        if (cur["type"] or "").upper() != (exp["type"] or "").upper() or cur["code"] != exp["code"]:
            probs.append(f"Spule {exp['slot']}: jetzt {cur['type']} ({cur['code']}), gesliced für "
                         f"{exp['type']} ({exp['code']})")
        if exp.get("color") and cur["color"] and cur["color"].upper() != exp["color"].upper():
            probs.append(f"Spule {exp['slot']}: Farbe jetzt {cur['color']}, gesliced für {exp['color']}")
        if cur.get("remain_pct") is not None and cur["remain_pct"] <= 0:
            probs.append(f"Spule {exp['slot']} ist leer")
    return probs


def print_gcode(token: str) -> dict:
    ap = _load()
    entry = ap.get(token)
    if not entry:
        raise PermissionError("Unbekannter Freigabe-Token – erst slicen")
    if entry["used"]:
        raise PermissionError("Token wurde schon verwendet – für einen neuen Druck erneut slicen")
    if time.time() - entry["created"] > TOKEN_TTL_S:
        raise PermissionError("Token abgelaufen (älter als 6 h) – erneut slicen")
    gcode = Path(entry["gcode"])
    if not gcode.exists() or _sha(gcode) != entry["sha256"]:
        raise PermissionError("G-Code wurde nach dem Slicen verändert – erneut slicen")
    drucker = entry.get("drucker", STANDARD_DRUCKER)
    cfg = load_config(drucker)
    expected = {s["tool"]: s["type"] for s in entry.get("slots", [])} or None
    problems = gcode_safety(gcode_info(gcode), cfg, None, expected_tools=expected)
    if problems:
        raise PermissionError("Sicherheitsprüfung: " + "; ".join(problems))
    if drucker != STANDARD_DRUCKER:
        return _print_kobra(ap, entry, gcode)
    m = Moonraker()
    st = m.status()
    if st["klipper"] not in (None, "ready"):
        raise PrinterError(f"Klipper nicht bereit: {st['klipper']} {st.get('message') or ''}")
    if st["state"] in BUSY:
        raise PrinterError(f"Drucker ist beschäftigt ({st['state']}: {st['file']})")
    slot_probs = _check_slots(entry, m.cfs())
    if slot_probs:
        raise PermissionError("Spulen haben sich seit dem Slicen geändert: " + "; ".join(slot_probs)
                              + " – erneut slicen")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    remote = re.sub(r"[^A-Za-z0-9_.-]", "_", f"stp_{stamp}_{gcode.name}")
    path = m.upload(gcode, remote)
    m.start(path)
    entry["used"] = True
    entry["started"] = time.time()
    entry["remote"] = path
    _save(ap)
    time.sleep(2)
    try:
        st = m.status()
    except PrinterError:
        st = {}
    return {"started": True, "remote_file": path, "slots": entry.get("slots"), "status": st}

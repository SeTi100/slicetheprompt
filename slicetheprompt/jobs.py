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

from . import cfs as cfsmod, spulen
from .anycubic import KobraLan
from .config import STANDARD_DRUCKER, STATE_DIR, load_config, material_cfg, printer_id, project_dir, project_printer
from .moonraker import Moonraker, PrinterError
from .pipeline import body_names, body_slug, load_spec, render
from .slicer import filament_file, gcode_info, gcode_safety, slice_model
from .stlio import read_stl
from .threemf import write_multipart_3mf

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


def plan_filaments(project: str, material: str | None = None, filament=None, profile=None) -> dict:
    """Spulen und Profile für ein Projekt bestimmen (ohne zu slicen)."""
    d = project_dir(project)
    cfg = load_config(project_printer(d))
    spec = load_spec(d)
    material = (material or spec.get("material") or cfg.get("default_material", "pla")).lower()
    material_cfg(cfg, material)
    names = body_names(d) or ["_teil"]
    want = _per_body(filament if filament is not None else spec.get("filament"), names)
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
    for n in names:
        w = want[n]
        if use_cfs:
            explicit_slot = isinstance(w, str) and re.fullmatch(r"T[1-4][A-Da-d]", w.strip(), re.I)
            slot = cfsmod.choose_slot(w, None if explicit_slot else material, state)
            prof = prof_want[n] or cfsmod.match_profile(slot, catalog, default_by_type)
            plan.append({"body": n, "slot": slot["slot"], "tool": slot["tool"], "type": slot["type"],
                         "color": slot["color"], "color_name": slot["color_name"], "code": slot["code"],
                         "remain_pct": slot["remain_pct"], "profile": prof})
        else:
            prof = prof_want[n] or default_by_type.get(material)
            plan.append({"body": n, "slot": None, "tool": 0, "type": material.upper(), "color": None,
                         "color_name": None, "code": None, "remain_pct": None, "profile": prof})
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


def slice_project(project: str, material: str | None = None, quality: str | None = None,
                  filament=None, profile=None) -> dict:
    d = project_dir(project)
    drucker = project_printer(d)
    cfg = load_config(drucker)
    spec = load_spec(d)
    quality = (quality or spec.get("qualitaet") or "standard").lower()
    report_p = d / "out" / "report.json"
    if not report_p.exists() or _gebaut_fuer(d) != {drucker}:
        from . import import3mf, mesh_edit
        if import3mf.project_kind(d) == "import":
            mesh_edit.prepare_import(project)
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
    # spec.yaml → slicer_je_koerper: {Körper: {Slicer-Schlüssel: Wert}} (nur mit `bodies` in model.py)
    je_koerper = spec.get("slicer_je_koerper") or {}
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

    if fp["multicolor"]:
        bodies = [(p["body"], read_stl(d / "out" / f"print_{body_slug(p['body'])}.stl"), p["tool"] + 1)
                  for p in plan]
        model = write_multipart_3mf(work / f"{d.name}.3mf", bodies, object_name=d.name, settings=je_koerper)
        res = slice_model(model, fil_files, quality, outdir=work, drucker=drucker)
    else:
        res = slice_model(d / "out" / "print.stl", fil_files, quality, filament_ids=[plan[0]["tool"] + 1],
                          outdir=work, drucker=drucker)

    tag = "_".join(sorted({p["type"].lower() for p in plan}))
    fuer = "" if drucker == STANDARD_DRUCKER else f"_{drucker}"
    final = d / "out" / f"{d.name}_{tag}_{quality}{fuer}.gcode"
    shutil.copyfile(res["gcode"], final)
    info = gcode_info(final)
    expected = {p["tool"]: p["type"] for p in plan}
    problems = gcode_safety(info, cfg, fp["material"], expected_tools=expected)

    # Vorschau in den echten Spulenfarben
    cols = {p["body"]: p["color"] for p in plan if p["color"]}
    if cols:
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
                                                      "quality": quality, "slots": slots, "created": time.time()},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        from .kosten import for_gcode
        kosten = for_gcode(final, slots, fp["material"])
    except Exception as exc:  # Kosten sind Zusatzinfo, dürfen das Slicen nie scheitern lassen
        kosten = {"fehler": str(exc)}
    return {
        "gcode": str(final), "drucker": cfg["printer"]["name"], "quality": quality,
        "filamente": [{"körper": (p["body"] if fp["multicolor"] else None), "spule": p["slot"],
                       "werkzeug": f"T{p['tool']}", "material": p["type"],
                       "farbe": f"{p['color_name']} {p['color']}" if p["color"] else None,
                       "rest_%": p["remain_pct"], "profil": p["profile"]} for p in plan],
        "time": info["time"], "filament_g": info["filament_g"], "filament_g_per_tool": info["filament_g_per_tool"],
        "filament_m": info["filament_m"], "layers": info["layers"], "layer_height": info["layer_height"],
        "tool_changes": info["tool_changes"], "max_nozzle_temp": info["max_nozzle_temp"],
        "max_bed_temp": info["max_bed_temp"], "hinweise": fp["notes"], "blocked": problems,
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

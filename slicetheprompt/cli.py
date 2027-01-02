"""Kommandozeile:  uv run slicetheprompt <befehl> …   (dieselben Funktionen wie der MCP-Server)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _cube_stl(path: Path, a: float = 20.0) -> Path:
    from .stlio import write_stl
    v = np.array([[x, y, z] for x in (0, a) for y in (0, a) for z in (0, a)], float)
    q = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    tris = []
    for a_, b, c, d in q:
        tris += [[v[a_], v[b], v[c]], [v[a_], v[c], v[d]]]
    t = np.array(tris)
    from .meshcheck import signed_volume
    if signed_volume(t) < 0:
        t = t[:, ::-1]
    path.parent.mkdir(parents=True, exist_ok=True)
    write_stl(path, t + [120, 120, 0])
    return path


def write_client_configs() -> list[str]:
    """Clients ausserhalb des Projekts eintragen, die schon installiert sind (Codex, Antigravity).
    Claude Code nutzt die versionierte .mcp.json; Claude Desktop: 'slicetheprompt install claude-desktop'."""
    from .clients import install
    done = []
    if (Path.home() / ".gemini" / "config").exists():
        for r in install("antigravity")["results"]:
            done.append(f"Antigravity: {r['file']} ({r['action']})")
    if (Path.home() / ".codex").exists():
        for r in install("codex")["results"]:
            done.append(f"Codex: {r['file']} ({r['action']})")
    return done


def cmd_setup_drucker(a) -> int:
    """Slicer für einen weiteren Drucker einrichten und ein- und zweifarbig testen (ohne Verbindung zum Drucker)."""
    from .config import STATE_DIR, load_config
    from .slicer import gcode_info, gcode_safety, setup_slicer, slice_model, slice_stl
    from .stlio import read_stl
    from .threemf import write_multipart_3mf
    cfg = load_config(a.drucker)
    s = setup_slicer(a.exe, drucker=a.drucker)
    print(f"{cfg['printer']['name']}: {s['machine']}\n  Programm: {s['exe']}\n  Filamentprofile: {len(s['catalog'])}")
    test = STATE_DIR / "test" / a.drucker
    cube = _cube_stl(test / "cube20.stl")
    t = read_stl(cube)
    base, top = t.copy(), t.copy()
    base[:, :, 2] *= 0.25
    top[:, :, 2] = top[:, :, 2] * 0.1 + 5.0
    f3 = write_multipart_3mf(test / "multi.3mf", [("sockel", base, 1), ("deckel", top, 2)])
    fil = s["files"]["filament"]["pla"]
    ok = True
    for titel, res, soll in (
            ("einfarbig", lambda: slice_stl(cube, "pla", outdir=test / "slice", drucker=a.drucker), {0: "PLA"}),
            ("zweifarbig", lambda: slice_model(f3, [fil, fil], outdir=test / "slice_multi", drucker=a.drucker),
             {0: "PLA", 1: "PLA"})):
        gi = gcode_info(res()["gcode"])
        probs = gcode_safety(gi, cfg, "pla", expected_tools=soll)
        ok = ok and not probs
        print(f"  Test {titel}: {gi['time']}, {gi['filament_g']} g, Düse {gi['max_nozzle_temp']:.0f} °C, Bett "
              f"{gi['max_bed_temp']:.0f} °C, {gi['tool_changes']} Wechsel – " + ("; ".join(probs) or "Prüfung ok"))
    return 0 if ok else 1


def cmd_setup(a) -> int:
    from .config import STATE_DIR, load_config
    from .moonraker import Moonraker, PrinterError
    from .slicer import (find_slicers, gcode_info, gcode_safety, reflatten_from_yaml, setup_slicer,
                         slice_model, slice_stl)
    from .stlio import read_stl
    from .threemf import write_multipart_3mf

    ok = True
    print("== 1/5 MCP-Konfiguration")
    print("    Claude Code: .mcp.json im Projekt (versioniert, startet slicetheprompt über uv)")
    for line in write_client_configs():
        print("   ", line)
    print("    Claude Desktop: 'uv run slicetheprompt install claude-desktop' (App vorher beenden)")

    print("== 2/5 Drucker und CFS")
    try:
        m = Moonraker()
        info = m.info()
        print(f"    Moonraker {info.get('api_version_string')}, Klipper: {info.get('klippy_state')}")
        st = m.cfs()
        for sl in st["slots"]:
            print(f"    {sl['slot']} = T{sl['tool']}: " + (f"{sl['type']} {sl['color']} ({sl['color_name']}), "
                  f"{sl['remain_pct']} %, Code {sl['code']}" if sl["loaded"] else "leer"))
    except PrinterError as exc:
        ok = False
        print("    FEHLER:", exc)

    print("== 3/5 Slicer und Profile")
    try:
        if a.keep_selection:
            s = reflatten_from_yaml()
        else:
            if not a.exe:
                for c in find_slicers():
                    print(f"    gefunden: {c['kind']:14s} {c['exe']}")
            s = setup_slicer(a.exe)
        print(f"    Programm : {s['exe']}")
        print(f"    CLI      : {' '.join(s['cli'].get('prefix') or [])} ({len(s['cli'].get('options') or [])} "
              f"Optionen im Hilfetext)")
        print(f"    Drucker  : {s['machine']}")
        for q, n in s["process"].items():
            print(f"    Qualität {q:8s}: {n}")
        for mat, n in s["filament"].items():
            print(f"    Filament {mat:8s}: {n}")
        print(f"    Filamentkatalog: {len(s.get('catalog') or {})} Profile für den Hi")
    except Exception as exc:
        print("    FEHLER:", exc)
        return 1

    print("== 4/5 Test-Slice einfarbig (Würfel 20 mm, PLA)")
    try:
        cube = _cube_stl(STATE_DIR / "test" / "cube20.stl")
        r = slice_stl(cube, "pla", "standard", outdir=STATE_DIR / "test" / "slice")
        gi = gcode_info(r["gcode"])
        print(f"    G-Code: {r['gcode']} ({r['seconds']} s)")
        if r.get("dropped_options"):
            print(f"    (vom Slicer nicht unterstützt, weggelassen: {', '.join(r['dropped_options'])})")
        print(f"    Druckzeit {gi['time']}, {gi['filament_g']} g, {gi['layers']} Schichten, "
              f"Düse max {gi['max_nozzle_temp']:.0f} °C, Bett max {gi['max_bed_temp']:.0f} °C, "
              f"Werkzeuge {gi['tools_used']}")
        probs = gcode_safety(gi, load_config(), "pla", expected_tools={0: "PLA"})
        if probs:
            print("    WARNUNG Sicherheitsprüfung:", "; ".join(probs))
            ok = False
    except Exception as exc:
        print("    FEHLER:", exc)
        ok = False

    print("== 5/5 Test-Slice mehrfarbig (Sockel auf T0, Deckel auf T1)")
    try:
        t = read_stl(_cube_stl(STATE_DIR / "test" / "cube20.stl"))
        base = t.copy()
        base[:, :, 2] *= 0.25                       # 20 x 20 x 5
        top = t.copy()
        top[:, :, 2] = top[:, :, 2] * 0.1 + 5.0     # 20 x 20 x 2 auf z = 5
        f3 = write_multipart_3mf(STATE_DIR / "test" / "multi.3mf", [("sockel", base, 1), ("deckel", top, 2)])
        fil = load_config()["slicer"]["files"]["filament"]["pla"]
        r = slice_model(f3, [fil, fil], "standard", outdir=STATE_DIR / "test" / "slice_multi")
        gi = gcode_info(r["gcode"])
        print(f"    G-Code: {r['gcode']} ({r['seconds']} s), Werkzeuge {gi['tools_used']}, "
              f"{gi['tool_changes']} Wechsel, {gi['time']}")
        if gi["tools_used"] != [0, 1]:
            ok = False
            print("    FEHLER: Mehrfarbzuordnung aus der 3MF wurde nicht übernommen (erwartet T0 und T1)")
    except Exception as exc:
        print("    FEHLER:", exc)
        ok = False
    print("\nFertig." if ok else "\nSetup mit Fehlern beendet – siehe oben.")
    return 0 if ok else 1


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="slicetheprompt", description="Prompt-to-Print für den Creality Hi")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="Slicer/Profile einrichten, Drucker testen, .mcp.json schreiben")
    s.add_argument("--exe", help="Pfad zu CrealityPrint.exe oder orca-slicer.exe")
    s.add_argument("--keep-selection", action="store_true", help="Profilnamen aus slicer.yaml beibehalten")
    s.add_argument("--drucker", default=None, help="weiterer Drucker, z. B. kobra-s1 (Standard: hi)")

    sub.add_parser("doctor", help="Drucker, CFS, Slicer und CAD prüfen (richtet den Slicer bei Bedarf ein)")
    s = sub.add_parser("install", help="slicetheprompt in einen KI-Client eintragen")
    s.add_argument("client", choices=["claude-desktop", "claude-code", "codex", "antigravity"])
    s.add_argument("--force", action="store_true", help="auch wenn die Claude-App läuft")
    s.add_argument("--config", help="Pfad zur Konfigurationsdatei des Clients (Claude Desktop: Einstellungen → Entwickler)")
    s = sub.add_parser("config", help="Regeln, Toleranzen und CAD-Bausteine (wie get_config)")
    s.add_argument("--drucker", default=None)
    sub.add_parser("projects", help="Projekte auflisten")
    s = sub.add_parser("new", help="Projekt anlegen")
    s.add_argument("name")
    s.add_argument("--material", default="pla")
    s.add_argument("--desc", default="")
    s.add_argument("--drucker", default=None, help="hi oder kobra-s1 (leer = Voreinstellung dieses Rechners)")
    for name in ("build", "check"):
        s = sub.add_parser(name)
        s.add_argument("project")
    s = sub.add_parser("render")
    s.add_argument("project")
    s.add_argument("--model", action="store_true", help="Modell statt Drucklage")
    s = sub.add_parser("prepare")
    s.add_argument("project")
    s.add_argument("--orient", default="wie modelliert")
    s = sub.add_parser("run", help="bauen + vorbereiten + prüfen + rendern")
    s.add_argument("project")
    s.add_argument("--orient", default=None)
    s.add_argument("--also-assembly", default="auto", help="Bei Erfolg diese Baugruppe direkt mitbauen (oder 'auto' / 'none')")
    s.add_argument("--clear-feedback", action="store_true", default=True, help="Bei Erfolg erledigtes 3D-UI-Feedback löschen (Standard)")
    s.add_argument("--no-clear-feedback", dest="clear_feedback", action="store_false", help="UI-Feedback nicht löschen")
    s.add_argument("--param", nargs="*", default=None, help="Parameter in model.py überschreiben, z. B. NAME=16")
    s = sub.add_parser("schablone", aliases=["stencil"],
                       help="dünnen Passungs-Testdruck (Scheibe) aus einem Projekt erzeugen")
    s.add_argument("project")
    s.add_argument("--z", nargs="+", type=lambda v: float(v.replace(",", ".")), default=[0.0],
                   help="Schnitthöhe(n) im Original in mm (Standard 0 = Unterseite)")
    s.add_argument("--hoehe", "--height", type=lambda v: float(v.replace(",", ".")), default=2.0,
                   help="Dicke je Scheibe in mm (Standard 2)")
    s = sub.add_parser("baugruppe", aliases=["assembly"],
                       help="Baugruppe (assembly.py) bauen: Teile platzieren, Kollisionen je Pose prüfen")
    s.add_argument("project")
    s = sub.add_parser("baugruppe-neu", aliases=["assembly-new"], help="Baugruppen-Projekt mit assembly.py anlegen")
    s.add_argument("name")
    s.add_argument("teile", nargs="+", help="Teil-Projekte (Namen unter projects/)")
    s.add_argument("--desc", default="")
    s = sub.add_parser("slice")
    s.add_argument("project")
    s.add_argument("--material")
    s.add_argument("--quality")
    s.add_argument("--filament", help="T1C | schwarz | #FF0000 | koerper=weiss,schrift=T1D")
    s.add_argument("--profile", help="exakter Profilname (oder koerper=Profil,…)")
    s.add_argument("--print-sequence", "--druckreihenfolge", dest="print_sequence", default=None,
                   help="Druckreihenfolge: 'schicht' (by layer) oder 'objekt' (by object)")
    s.add_argument("--nach-objekt", action="store_true",
                   help="Kurzform für --print-sequence objekt (Nach Objekt drucken)")
    s = sub.add_parser("plan", help="Spulen-/Profilzuordnung anzeigen, ohne zu slicen")
    s.add_argument("project")
    s.add_argument("--filament")
    s.add_argument("--profile")
    s = sub.add_parser("cfs", help="Spulen im CFS bzw. ACE anzeigen")
    s.add_argument("--drucker", default=None)
    s = sub.add_parser("filaments", help="Filamentprofile eines Druckers auflisten")
    s.add_argument("--type")
    s.add_argument("--drucker", default=None)
    s = sub.add_parser("status")
    s.add_argument("--drucker", default=None, help="hi oder kobra-s1 (leer = Voreinstellung dieses Rechners)")
    s = sub.add_parser("details", help="Weitere Druckerinfos: Sensoren, Lüfter, Statistik, Kamera, System")
    s.add_argument("--drucker", default=None)
    s = sub.add_parser("kosten", help="Druckkosten des zuletzt gesliceten G-Codes")
    s.add_argument("project")
    s = sub.add_parser("preis", help="Rollenpreise: list | set NAME [--preis] [--url] … | delete NAME | refresh")
    s.add_argument("action", choices=["list", "set", "delete", "refresh"])
    s.add_argument("name", nargs="?", default="")
    s.add_argument("--preis", type=lambda v: float(v.replace(",", ".")))
    s.add_argument("--gewicht", type=float, help="Rollengewicht in g (Standard 1000)")
    s.add_argument("--url", help="Digitec-/Galaxus-Produktlink")
    for f in ("material", "code", "profil", "farbe", "slot"):
        s.add_argument(f"--{f}")
    s = sub.add_parser("print", help="G-Code mit Freigabe-Token hochladen und starten")
    s.add_argument("token")
    s = sub.add_parser("release", help="Vorhandenen G-Code für den Kobra S1 prüfen und Freigabe-Token ausstellen")
    s.add_argument("path")
    s.add_argument("--drucker", default="kobra-s1")
    s.add_argument("--slot", default="EXT", help="EXT (externe Spule) oder T1A–T1D")
    s.add_argument("--material", default="", help="Material der externen Spule, falls der Drucker sie nicht meldet")
    for name in ("cancel", "pause", "resume"):
        s = sub.add_parser(name)
        s.add_argument("--drucker", default=None)
    s = sub.add_parser("calib", help="Kalibrier-Testteil anlegen")
    s.add_argument("material")
    s.add_argument("--drucker", default=None)
    s = sub.add_parser("applycal", help="Messwerte eintragen: block_x=20.1 loch5=4.8 …")
    s.add_argument("material")
    s.add_argument("values", nargs="+")
    s.add_argument("--drucker", default=None)

    s = sub.add_parser("ui", help="SliceThePrompt (lokales 3D-Inspektions- & Markierungs-GUI) starten")
    s.add_argument("--project", default=None, help="Direkt dieses Projekt öffnen")
    s.add_argument("--port", type=int, default=8765, help="HTTP-Port (Standard: 8765)")
    s.add_argument("--no-browser", action="store_true", help="Browser nicht automatisch öffnen")

    s = sub.add_parser("feedback", help="Offenes 3D-UI-Feedback eines Projekts anzeigen oder löschen")
    s.add_argument("project", nargs="?", default="")
    s.add_argument("--clear", action="store_true", help="Erledigtes UI-Feedback löschen")

    s = sub.add_parser("versions", help="Versionshistorie eines Projekts anzeigen")
    s.add_argument("project")

    s = sub.add_parser("restore", help="Ältere Projektversion wiederherstellen")
    s.add_argument("project")
    s.add_argument("version")

    s = sub.add_parser("import", help="3MF/STL-Datei als Projekt importieren")
    s.add_argument("path")
    s.add_argument("--name", default="")

    s = sub.add_parser("mesh-replace", help="Bereich in einem 3MF/STL-Projekt entfernen und optional durch anderes Mesh ersetzen")
    s.add_argument("project")
    s.add_argument("--replace", default="", help="Pfad zur Ersatz-3MF/STL-Datei")
    s.add_argument("--bbox", nargs=6, type=lambda v: float(v.replace(",", ".")), default=None,
                   help="x_min y_min z_min x_max y_max z_max (leer = Box aus ui_feedback.json)")
    s.add_argument("--mode", choices=["vase_heal", "cut", "keep"], default="vase_heal")
    s.add_argument("--trim-bottom", type=lambda v: float(v.replace(",", ".")), default=0.0)
    s.add_argument("--scale", type=lambda v: float(v.replace(",", ".")), default=None)
    s.add_argument("--rotate-z", type=lambda v: float(v.replace(",", ".")), default=0.0)
    s.add_argument("--offset", nargs=3, type=lambda v: float(v.replace(",", ".")), default=None)
    s.add_argument("--overlap", type=lambda v: float(v.replace(",", ".")), default=2.0)

    s = sub.add_parser("usage", help="Antigravity Usage-, Pool- & Kosten-Auswertung (5h/Weekly, Projekte, Chats)")
    s.add_argument("--project", default="", help="Detail-Auswertung & Chat-Timeline für ein Teil-Projekt")
    s.add_argument("--conversation", default="", help="Detail-Auswertung für eine bestimmte Conversation-ID")
    s.add_argument("--days", type=float, default=7.0, help="Betrachteter Zeitraum in Tagen (Standard: 7)")
    s.add_argument("--pool", default="", help="Pool für Kalibrierung (z. B. gemini, claude_gpt, argon)")
    s.add_argument("--horizon", choices=["5h", "weekly"], default="weekly", help="Limit-Horizont für Kalibrierung")
    s.add_argument("--pct-left", type=lambda v: float(v.replace(",", ".")), default=None, help="Aktuell angezeigte Rest-Prozent")
    s.add_argument("--resets-in", default="", help="Restzeit bis Reset (z. B. '1d 6h' oder '3h 9m')")
    s.add_argument("--eco", choices=["on", "off"], default=None, help="Energie-/Wasser-Schätzung ein- oder ausschalten")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "setup":
            from .config import STANDARD_DRUCKER, printer_id
            a.drucker = printer_id(a.drucker)
            return cmd_setup(a) if a.drucker == STANDARD_DRUCKER else cmd_setup_drucker(a)
        from . import calibration, jobs, pipeline
        from .config import default_printer
        if getattr(a, "drucker", "") is None:
            a.drucker = default_printer()
        if a.cmd == "doctor":
            from .doctor import run_doctor
            res = run_doctor()
            _out(res)
            return 0 if res["ok"] else 1
        elif a.cmd == "install":
            from .clients import install
            _out(install(a.client, a.force, a.config))
        elif a.cmd == "config":
            from .config import load_config
            from .libref import lib_reference
            c = load_config(a.drucker)
            c.pop("slicer", None)
            _out({**c, "bausteine": lib_reference()})
        elif a.cmd == "projects":
            _out(pipeline.list_projects())
        elif a.cmd == "new":
            _out(pipeline.new_project(a.name, a.material, a.desc, a.drucker))
        elif a.cmd == "build":
            _out(pipeline.build(a.project))
        elif a.cmd == "check":
            _out(pipeline._short(pipeline.check(a.project)))
        elif a.cmd == "render":
            _out(pipeline.render(a.project, "model" if a.model else "print"))
        elif a.cmd == "prepare":
            _out(pipeline.prepare(a.project, a.orient))
        elif a.cmd == "run":
            params = None
            if a.param:
                params = {}
                for item in a.param:
                    if "=" in item:
                        k, v = item.split("=", 1)
                        v_clean = v.strip().replace(",", ".")
                        try:
                            params[k.strip()] = float(v_clean) if "." in v_clean else int(v_clean)
                        except ValueError:
                            params[k.strip()] = v.strip()
            _out(pipeline.run_all(a.project, a.orient, also_assembly=a.also_assembly,
                                  clear_feedback=a.clear_feedback, params=params))
        elif a.cmd in ("schablone", "stencil"):
            _out(pipeline.new_stencil(a.project, a.z, a.hoehe))
        elif a.cmd in ("baugruppe", "assembly"):
            from .assembly import build_assembly
            res = build_assembly(a.project)
            _out(res)
            return 0 if res["ok"] else 2
        elif a.cmd in ("baugruppe-neu", "assembly-new"):
            from .assembly import new_assembly
            _out(new_assembly(a.name, a.teile, a.desc))
        elif a.cmd == "slice":
            from .mcp_server import _parse_map
            seq = "by object" if a.nach_objekt else a.print_sequence
            _out(jobs.slice_project(a.project, a.material, a.quality, _parse_map(a.filament or ""),
                                    _parse_map(a.profile or ""), print_sequence=seq))
        elif a.cmd == "plan":
            from .mcp_server import _parse_map
            r = jobs.plan_filaments(a.project, None, _parse_map(a.filament or ""), _parse_map(a.profile or ""))
            r.pop("cfs", None)
            _out(r)
        elif a.cmd == "cfs":
            from .printers import spools
            st = spools(a.drucker)

            def rest(sl: dict) -> str:
                if sl["remain_pct"] is not None:
                    return f"{sl['remain_pct']} %"
                return f"ca. {sl['remain_g']} g" if "remain_g" in sl else "Rest unbekannt"
            for sl in st["slots"]:
                print(f"{sl['slot']}  T{sl['tool']}  " + (f"{sl['type']:5s} {sl['color']} {sl['color_name']:8s} "
                      f"{rest(sl)}  Code {sl['code']}" if sl["loaded"] else "leer"))
            if (ext := st.get("external")) and "color_name" in ext:
                print(f"EXT  –   {ext['type']} {ext['color']} {ext['color_name']}")
            if a.drucker != "hi" and not st["slots"] and not st.get("external"):
                print("Drucker meldet kein ACE und keine externe Spule")
            if not st["map_identity"]:
                print("Hinweis: Platzzuordnung (map) ist umgestellt")
        elif a.cmd == "filaments":
            from .slicer import filament_catalog
            for f in filament_catalog(a.type, a.drucker):
                print(f"{f['type']:6s} {f['filament_id']:7s} {f['name']}")
        elif a.cmd == "status":
            from .printers import status
            _out(status(a.drucker))
        elif a.cmd == "details":
            from .printers import details
            _out(details(a.drucker))
        elif a.cmd == "kosten":
            from .kosten import for_project
            _out(for_project(a.project))
        elif a.cmd == "preis":
            from . import kosten as K
            if a.action == "list":
                _out({"rollen": K.load_prices(), "standard": K.settings()["rollen"]})
            elif a.action == "set":
                _out(K.set_price(a.name, a.preis, a.gewicht, a.url, material=a.material, code=a.code,
                                 profil=a.profil, farbe=a.farbe, slot=a.slot))
            elif a.action == "delete":
                _out(K.delete_price(a.name))
            else:
                _out(K.refresh_prices())
        elif a.cmd == "print":
            _out(jobs.print_gcode(a.token))
        elif a.cmd in ("cancel", "pause", "resume"):
            from .printers import control
            _out(control(a.cmd, a.drucker))
        elif a.cmd == "release":
            _out(jobs.release_gcode(a.path, a.drucker, a.slot, a.material))
        elif a.cmd == "calib":
            _out(calibration.create_calibration_project(a.material, a.drucker))
        elif a.cmd == "applycal":
            vals = dict(v.split("=", 1) for v in a.values)
            _out(calibration.apply_calibration(a.material, {k: float(x.replace(",", ".")) for k, x in vals.items()},
                                               drucker=a.drucker))
        elif a.cmd == "ui":
            from .ui_server import serve_ui
            return serve_ui(port=a.port, project=a.project, open_browser=not a.no_browser)
        elif a.cmd == "feedback":
            from .config import project_dir
            from .ui_server import clear_project_feedback, read_project_feedback
            if a.clear:
                if not a.project:
                    raise ValueError("Zum Löschen bitte Projektnamen angeben")
                _out(clear_project_feedback(project_dir(a.project)))
            else:
                _out(read_project_feedback(a.project))
        elif a.cmd == "versions":
            from . import history
            _out(history.list_versions(a.project))
        elif a.cmd == "restore":
            from . import history
            _out(history.restore_version(a.project, a.version))
        elif a.cmd == "import":
            from . import mesh_edit
            _out(mesh_edit.import_project(a.path, a.name))
        elif a.cmd == "mesh-replace":
            from . import mesh_edit
            _out(mesh_edit.replace_in_mesh(
                a.project,
                replacement_path=a.replace,
                bbox=a.bbox,
                mode=a.mode,
                trim_bottom_mm=a.trim_bottom,
                scale=a.scale,
                rotate_z_deg=a.rotate_z,
                offset_xyz=a.offset,
                overlap_mm=a.overlap,
            ))
        elif a.cmd == "usage":
            from .usage_eval import (
                build_conversation_detail,
                build_project_detail,
                build_usage_overview,
                calibrate_pool_snapshot,
                update_settings,
            )
            if a.eco is not None:
                update_settings({"show_eco_metrics": a.eco == "on"})
            if a.pool and (a.pct_left is not None or a.resets_in):
                calibrate_pool_snapshot(
                    pool_id=a.pool,
                    horizon=a.horizon,
                    pct_left=a.pct_left,
                    resets_in=a.resets_in or None,
                )
            if a.project:
                _out(build_project_detail(a.project, days=max(a.days, 30.0)))
            elif a.conversation:
                _out(build_conversation_detail(a.conversation))
            else:
                _out(build_usage_overview(days=a.days))
    except Exception as exc:
        print(f"FEHLER: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Mehrere Drucker (Hi, Kobra S1): python tests/test_drucker.py

Echte Slices laufen nur, wenn SLICETHEPROMPT_ORCA_EXE auf OrcaSlicer zeigt oder OrcaSlicer gefunden wird.
"""
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from slicetheprompt import calibration, config, jobs, pipeline, slicer, spulen, ui_server  # noqa: E402
from slicetheprompt.moonraker import PrinterOffline  # noqa: E402

S1 = "Anycubic Kobra S1 0.4 nozzle"


def _raises(exc, fn, *a, **k) -> str:
    try:
        fn(*a, **k)
    except exc as e:
        return str(e)
    raise AssertionError(f"{exc.__name__} erwartet")


def _projects(td: str):
    return (patch.object(pipeline, "PROJECTS_DIR", Path(td)), patch.object(config, "PROJECTS_DIR", Path(td)))


def test_hi_unchanged():
    hi = config.load_config()
    assert hi["drucker"] == "hi" and hi["printer"]["bed"] == {"x": 260, "y": 260, "z": 300}
    assert hi["materials"]["pla"]["hole_add"] == 0.3        # aus calibration.yaml
    assert config.calibration_yaml() == config.CALIBRATION_YAML and config.slicer_yaml("hi") == config.SLICER_YAML


def test_s1_inherits_nothing_measured():
    s1 = config.load_config("kobra-s1")
    assert s1["printer"]["bed"] == {"x": 250, "y": 250, "z": 250}
    assert s1["printer"].get("host") != config.load_config()["printer"]["host"] and "api_key" not in s1["printer"]
    start = config._read_yaml(config.PRINTER_YAML)["materials"]["pla"]
    cal = config._read_yaml(config.calibration_yaml("kobra-s1")).get("materials", {}).get("pla", {})
    assert s1["materials"]["pla"] == {**start, **cal}       # nie die Messwerte des Hi
    assert s1["rules"]["min_wall"] == config.load_config()["rules"]["min_wall"]
    assert "Unbekannter Drucker" in _raises(ValueError, config.load_config, "kobra-s1-max")
    _raises(ValueError, config.load_config, "../slicer")


def test_calibration_per_printer():
    m = dict(block_x=20.1, block_y=20.1, block_z=10, loch5=4.9, loch8=7.9, loch10=9.9, stift8=8.1)
    vorher = config.CALIBRATION_YAML.read_bytes()
    with tempfile.TemporaryDirectory() as td:
        ziel = Path(td) / "kalibrierung.yaml"
        with patch.object(calibration, "calibration_yaml", lambda drucker=None: ziel):
            r = calibration.apply_calibration("pla", m, drucker="kobra-s1")
        assert r["drucker"] == "kobra-s1" and config._read_yaml(ziel)["materials"]["pla"]["hole_add"] == 0.1
    assert config.CALIBRATION_YAML.read_bytes() == vorher


def _lokal(td: str):
    """config/lokal.yaml und config/spulen.yaml für einen Test in einen leeren Ordner legen."""
    return (patch.object(config, "LOKAL_YAML", Path(td) / "lokal.yaml"),
            patch.object(spulen, "SPULEN_YAML", Path(td) / "spulen.yaml"))


def test_voreinstellung_je_rechner():
    """Ohne lokale Datei bleibt es der Hi; mit Voreinstellung gilt sie für neue Teile, nie für alte ohne Angabe."""
    with tempfile.TemporaryDirectory() as td:
        a, b = _lokal(td)
        c, d = _projects(td)
        with a, b, c, d:
            assert config.default_printer() == "hi"
            neu = Path(pipeline.new_project("vorher")["path"])
            assert config.project_printer(neu) == "hi"
            config.set_default_printer("kobra-s1")
            assert config.default_printer() == "kobra-s1"
            assert config.project_printer(Path(pipeline.new_project("nachher")["path"])) == "kobra-s1"
            alt = Path(td) / "alt"
            alt.mkdir()
            (alt / "spec.yaml").write_text("material: pla\n", encoding="utf-8")
            assert config.project_printer(alt) == "hi" and config.load_config()["drucker"] == "hi"
            _raises(ValueError, config.set_default_printer, "gibt-es-nicht")
            for kaputt in ("standard_drucker: weg\n", "[1, 2\n", "nur text\n"):
                config.LOKAL_YAML.write_text(kaputt, encoding="utf-8")
                assert config.default_printer() == "hi", kaputt


def test_restfilament():
    pla = {"slot": "T1D", "tool": 3, "type": "PLA", "color": "#8C3400", "loaded": True}
    zwei = {"slot": "T1A", "tool": 0, "type": "PLA", "color": "#FFFFFF", "loaded": True}
    rest = lambda *s: [x.get("remain_g") for x in spulen.ergaenzen("kobra-s1", [dict(x) for x in s])]  # noqa: E731
    with tempfile.TemporaryDirectory() as td:
        a, b = _lokal(td)
        with a, b:
            spulen.setzen("kobra-s1", pla, 500)
            spulen.setzen("kobra-s1", zwei, 100)
            assert rest(pla, zwei) == [500, 100]
            assert rest({**pla, "color": "#000000"}) == [None]                  # andere Spule eingelegt
            assert "remain_g" not in spulen.ergaenzen("hi", [dict(pla)])[0]
            spulen.abziehen("kobra-s1", [pla], {"filament_g": 40.4, "filament_g_per_tool": None})
            assert rest(pla, zwei) == [460, 100]
            spulen.abziehen("kobra-s1", [pla, zwei], {"filament_g": 160, "filament_g_per_tool": [150, 0, 0, 10]})
            assert rest(pla, zwei) == [450, 0]
            spulen.setzen("kobra-s1", pla, None)
            assert rest(pla) == [None]
            _raises(ValueError, spulen.setzen, "kobra-s1", pla, -1)


def test_studio_druckerwahl():
    """Studio-Schnittstelle: Auswahl, S1-Status, Restfilament und eine einzige Abfrage trotz vieler Anfragen."""
    abfragen = []
    status = {"state": "printing", "progress_pct": 5, "firmware": "2.7", "chamber_c": None}
    slot = {"slot": "T1D", "tool": 3, "loaded": True, "type": "PLA", "color": "#8C3400", "remain_pct": None}

    def uebersicht(name):
        abfragen.append(name)
        if name == "hi":
            raise PrinterOffline("aus")
        return {"status": status, "spulen": {"slots": spulen.ergaenzen(name, [dict(slot)]), "box_temp_c": 24,
                                             "humidity_pct": 34}}

    with tempfile.TemporaryDirectory() as td:
        a, b = _lokal(td)
        with a, b, patch.object(ui_server.printers_mod, "uebersicht", uebersicht), \
                patch.object(ui_server, "_PRINTER_CACHE", {}), patch.object(ui_server, "_DETAILS_CACHE", {}):
            server = ui_server.create_server(host="127.0.0.1", port=0, projects_dir=Path(td))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            basis = f"http://127.0.0.1:{server.server_address[1]}"

            def ruf(pfad, daten=None, **kopf):
                r = requests.request("POST" if daten else "GET", basis + pfad, json=daten, headers=kopf, timeout=10)
                return r.status_code, r.json()
            try:
                p = ruf("/api/printer")[1]
                assert (p["drucker"], p["name"], p["connected"]) == ("hi", "Creality Hi Combo", False)
                assert [x["id"] for x in p["auswahl"]] == ["hi", "kobra-s1"]
                assert ruf("/api/drucker", {"drucker": "kobra-s1"}, Origin="http://boese.example")[0] == 403
                assert ruf("/api/drucker", {"drucker": "unbekannt"})[0] == 422 and config.default_printer() == "hi"
                assert ruf("/api/drucker", {"drucker": "kobra-s1"})[0] == 200
                abfragen.clear()
                p = ruf("/api/printer")[1]
                assert p["connected"] and p["drucker"] == "kobra-s1" and p["cfs"][0]["remain_pct"] is None
                d = ruf("/api/printer/details")[1]
                assert d["firmware"] == "2.7" and d["sensors"][0]["humidity_pct"] == 34
                assert ruf("/api/spule", {"drucker": "kobra-s1", "slot": "T1D", "gramm": "320"})[0] == 200
                assert ruf("/api/printer")[1]["cfs"][0]["remain_g"] == 320
                assert ruf("/api/spule", {"drucker": "kobra-s1", "slot": "T1A", "gramm": "5"})[0] == 422
                assert ruf("/api/spule", {"drucker": "hi", "slot": "T1D", "gramm": "5"})[0] == 422
                assert abfragen == ["kobra-s1"]
            finally:
                server.shutdown()
                server.server_close()


def _gcode(td, printer, body="G9111 bedTemp=55 extruderTemp=215\nT0\nT1\n", types="PLA;PLA"):
    g = Path(td) / f"{abs(hash((printer, body, types)))}.gcode"
    g.write_text(f"{body}; printer_model = {printer}\n; filament_type = {types}\n", encoding="utf-8")
    return slicer.gcode_info(g)


def test_safety_s1():
    s1, hi = config.load_config("kobra-s1"), config.load_config()
    two = {0: "PLA", 1: "PLA"}
    with tempfile.TemporaryDirectory() as td:
        ok = _gcode(td, "Anycubic Kobra S1")
        assert (ok["max_nozzle_temp"], ok["max_bed_temp"]) == (215, 55)
        assert slicer.gcode_safety(ok, s1, expected_tools=two) == []
        assert slicer.gcode_safety(ok, hi, expected_tools=two)                          # S1-Datei nie auf den Hi
        assert slicer.gcode_safety(_gcode(td, "Anycubic Kobra S1 Max"), s1, expected_tools=two)
        assert slicer.gcode_safety(_gcode(td, "Creality Hi 0.4 nozzle"), s1, expected_tools=two)
        heiss = _gcode(td, "Anycubic Kobra S1", "G9111 bedTemp=100 extruderTemp=300\nT0\nT1\n")
        assert len(slicer.gcode_safety(heiss, s1, expected_tools=two)) == 2
        ohne_t = _gcode(td, "Anycubic Kobra S1", "G9111 bedTemp=55 extruderTemp=215\n", "PLA")
        assert slicer.gcode_safety(ohne_t, s1, expected_tools={0: "PLA"}) == []
        assert slicer.gcode_safety(ohne_t, s1, expected_tools={2: "PLA"})


def test_plan_without_query():
    s1 = config.load_config("kobra-s1")
    cat = {"P": {"type": "PLA"}, "G": {"type": "PETG"}}

    def plan(want, prof=None):
        names = list(want)
        p, notes = jobs._plan_ohne_abfrage(names, want, prof or dict.fromkeys(names), "pla", s1, cat, {"pla": "P"})
        assert "selbst prüfen" in notes[0]
        return {x["body"]: x["tool"] for x in p}

    assert plan({"a": None, "b": None}) == {"a": 0, "b": 0}
    assert plan({"a": "weiss", "b": "schwarz", "c": "weiss"}) == {"a": 0, "b": 1, "c": 0}
    assert plan({"a": "weiss", "b": "T1A"}) == {"a": 1, "b": 0}          # fester Platz geht vor
    assert plan({"a": "t1d"}) == {"a": 3}
    assert "T2A" in _raises(LookupError, plan, {"a": "T2A"})
    _raises(LookupError, plan, {"a": "irgendwas"})
    assert "4 Plätze" in _raises(LookupError, plan, {k: f"#00000{i}" for i, k in enumerate("abcde")})


def test_named_profiles():
    base = {"type": "process", "name": "p", "layer_height": "0.2"}
    idx = {S1: {"type": "machine", "data": {"name": S1}, "user": False},
           "p": {"type": "process", "data": base, "user": False},
           "f": {"type": "filament", "data": {"name": "f", "filament_type": ["PLA"], "compatible_printers": [S1]},
                 "user": False},
           "Creality PLA @Creality Hi 0.4 nozzle": {"type": "filament", "data": {"filament_type": ["PLA"]}, "user": False}}
    wahl = {"machine": S1, "process": "p", "filament": {"pla": "f"}, "schichthoehen": {"fein": 0.12, "grob": 0.28},
            "process_zusatz": {"curr_bed_type": "Textured PEI Plate"}}
    sel = slicer.select_named(wahl, idx)
    with tempfile.TemporaryDirectory() as td:
        files = slicer.write_flat_profiles(sel, idx, Path(td), wahl)
        got = {q: json.loads(Path(f).read_text(encoding="utf-8")) for q, f in files["process"].items()}
        assert {q: g["layer_height"] for q, g in got.items()} == {"fein": "0.12", "grob": "0.28"}
        assert got["fein"]["curr_bed_type"] == "Textured PEI Plate"
        assert list(slicer.write_filament_catalog(sel, idx, Path(td), "kobra-s1")) == ["f"]
        for n in ("Anycubic PLA @S1", "Anycubic PLA+ @S1"):
            idx[n] = {"type": "filament", "data": {"name": n, "filament_type": ["PLA"], "compatible_printers": [S1]},
                      "user": False}
        cat = slicer.write_filament_catalog(sel, idx, Path(td), "kobra-s1")
        assert {n: json.loads(Path(e["file"]).read_text(encoding="utf-8"))["name"] for n, e in cat.items()} == {
            n: n for n in ("Anycubic PLA @S1", "Anycubic PLA+ @S1", "f")}
    assert "fehlt" in _raises(RuntimeError, slicer.select_named, {**wahl, "process": "fehlt"}, idx)


def test_project_uses_its_printer():
    """Bauen, prüfen, Drucker wechseln: S1-Toleranzen und S1-Bett, kein Slicen mit altem Build, kein Druckstart."""
    with tempfile.TemporaryDirectory() as td:
        a, b = _projects(td)
        with a, b, patch.object(jobs, "Moonraker", side_effect=AssertionError("Hi darf nicht gefragt werden")), \
                patch.object(jobs, "KobraLan", side_effect=PrinterOffline("Test")):
            p = pipeline.new_project("s1-teil", drucker="kobra-s1")
            d = Path(p["path"])
            m = (d / "model.py").read_text(encoding="utf-8")
            (d / "model.py").write_text(m + 'checks["Zuschlag"] = (tol()["hole_add"], 0.25, 0.001)\n', encoding="utf-8")
            r = pipeline.run_all(d.name, also_assembly="none")
            assert r["report"]["passed"], r
            pts = pipeline.read_stl(d / "out" / "print.stl").reshape(-1, 3)
            assert abs((pts[:, 0].min() + pts[:, 0].max()) / 2 - 125) < 0.1
            spec = d / "spec.yaml"
            spec.write_text(spec.read_text(encoding="utf-8").replace("drucker: kobra-s1", "drucker: hi"), encoding="utf-8")
            assert "neu prüfen" in _raises(RuntimeError, jobs.slice_project, d.name).replace("\n", " ")
            spec.write_text(spec.read_text(encoding="utf-8").replace("drucker: hi", "drucker: kobra-s1"), encoding="utf-8")
            ap = {"abc": {"used": False, "created": 9e12, "gcode": str(spec), "sha256": jobs._sha(spec),
                          "drucker": "kobra-s1"}}
            with patch.object(jobs, "_load", lambda: ap):
                assert "nicht für den Anycubic Kobra S1" in _raises(PermissionError, jobs.print_gcode, "abc")


def _orca():
    exe = os.environ.get("SLICETHEPROMPT_ORCA_EXE")
    return exe or next((c["exe"] for c in slicer.find_slicers() if c["kind"] == "orca"), None)


ZWEIFARBIG = '''
schrift = Pos(0, 0, H - 0.6) * Box(12, 12, 0.6, align=C)
bodies = {"grund": part - schrift, "schrift": schrift}
'''


def test_real_slices():
    if not _orca():
        print("   (übersprungen: OrcaSlicer nicht gefunden)")
        return
    with tempfile.TemporaryDirectory() as td:
        a, b = _projects(td)
        yml = Path(td) / "slicer" / "slicer.yaml"
        echt = config.slicer_yaml
        ziel = lambda drucker=None: yml if drucker == "kobra-s1" else echt(drucker)   # noqa: E731
        with a, b, patch.object(config, "slicer_yaml", ziel), patch.object(slicer, "slicer_yaml", ziel), \
                patch.dict(os.environ, {"SLICETHEPROMPT_ORCA_EXE": _orca()}), \
                patch.object(jobs, "Moonraker", side_effect=AssertionError("Hi darf nicht gefragt werden")), \
                patch.object(jobs, "APPROVALS", Path(td) / "approvals.json"), \
                patch.object(jobs, "KobraLan", side_effect=PrinterOffline("Test")):
            eins = Path(pipeline.new_project("eins", "petg", drucker="kobra-s1")["path"])
            pipeline.run_all(eins.name, also_assembly="none")
            r = jobs.slice_project(eins.name, quality="grob", filament="T1C")
            assert r["blocked"] == [] and r["approval_token"], r
            assert (r["max_nozzle_temp"], r["max_bed_temp"], r["layer_height"]) == (250, 70, 0.28), r
            assert re.search(r"_petg_grob_kobra-s1_\d{2}-\d{2}(-\d{2})?(_\d+)?\.gcode$", r["gcode"]), r["gcode"]

            zwei = Path(pipeline.new_project("zwei", drucker="kobra-s1")["path"])
            with open(zwei / "model.py", "a", encoding="utf-8") as f:
                f.write(ZWEIFARBIG)
            pipeline.run_all(zwei.name, also_assembly="none")
            r = jobs.slice_project(zwei.name, filament={"grund": "weiss", "schrift": "T1D"})
            assert r["blocked"] == [] and r["tool_changes"] >= 1, r
            assert (r["max_nozzle_temp"], r["max_bed_temp"]) == (215, 55), r
            assert [f["werkzeug"] for f in r["filamente"]] == ["T0", "T3"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

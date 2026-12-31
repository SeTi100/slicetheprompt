"""PETG-Dateien für den Kobra S1 (tools/kobra-s1): python tests/test_kobra_s1_start.py"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ORDNER = Path(__file__).resolve().parents[1] / "tools" / "kobra-s1"
sys.path.insert(0, str(ORDNER))
import druck_start as ds  # noqa: E402


def gcode(material="PETG", y=100):
    schicht = f";LAYER_CHANGE\nG1 Z.2 F600\nG1 X100 Y{y} F12000\nG1 X150 Y{y} E2 F1800\n"
    return ("; estimated printing time (normal mode) = 5m 0s\nG9111 bedTemp=70 extruderTemp=250\nT0\nM83\n" + schicht + schicht.replace("Z.2", "Z.4")
            + "G1 E-2 F3000\nG1 X44 F12000\nG1 Y270; throw_position_y\nM84\n"
            + f"; filament used [mm] = 1000\n; filament_type = {material}\n; layer_height = 0.2\n")


def fertig(text, *mehr):
    with tempfile.TemporaryDirectory() as t:
        ein = Path(t) / "ein.gcode"; ein.write_text(text, encoding="utf-8")
        r = subprocess.run([sys.executable, "-X", "utf8", str(ORDNER / "petg_fertig.py"), str(ein), "probe", "--slot", "1", *mehr],
                           capture_output=True, text=True, encoding="utf-8")
        neu = [p for p in Path(t).glob("probe*")]
        return r, (neu[0].name, neu[0].read_text(encoding="utf-8"), ds.lies(neu[0])) if neu else None


def test_schneller_start():
    r, (name, text, d) = fertig(gcode())
    assert r.returncode == 0 and name == "probe_v5s4_slot1.gcode", r.stderr
    assert not re.search(r"^(G9111|T\d)", text, re.M)
    vor = text[:text.index(";LAYER_CHANGE")]
    assert vor.index("G28 X Y") < vor.index("G28 Z") < vor.index("M109 S250") < vor.index("; Spirale")
    spur = vor[vor.index("M109 S250"):]
    assert re.findall(r"^G1 Z([\d.]+)", spur, re.M) == ["0.450", "0.750", "1.750"]        # zweilagig, unten 0,3 + 0,15 mm wie das Teil
    menge = sum(float(e) for e in re.findall(r"^G1 X.* E([\d.]+)", spur, re.M))
    assert 42 < menge < 48, menge
    assert "G1 Z0.300" in text and "G1 Z0.550" in text        # erste Schicht 0,10 höher, danach 0,15
    assert d["schnell"] and d["bett"] == 70 and d["slot"] == 1
    ds.pruefe_datei(d)
    ds.nachfuellen(text, 20)


def test_langsamer_start_laedt_spule():
    r, (name, text, d) = fertig(gcode(), "--laden")
    assert r.returncode == 0 and name == "probe_v5_slot1.gcode", r.stderr
    assert re.search(r"^G9111 .*extruderTemp=220.*\nT0 ", text, re.M) and not d["schnell"] and d["werkzeuge"] == [0]


def test_abbruch():
    for text in (gcode("PLA"), gcode(y=8), fertig(gcode())[1][1]):       # PLA, kein Platz vorne, schon bearbeitet
        r, neu = fertig(text)
        assert r.returncode and neu is None


def test_warmes_bett_wartet_nicht():
    inhalt, alt = fertig(gcode())[1][1].encode(), ds.hole
    assert inhalt.count(b"\nM190 S70\n") == 1
    try:
        for grad, wartet in ((25, True), (68, True), (69, False), (73, False), (85, True)):
            ds.hole = lambda pfad: {"status": {"heater_bed": {"temperature": grad}}}
            neu = ds.bett_schon_warm(inhalt, 70.0)
            assert (b"\nM190 S70\n" in neu) == wartet and (neu == inhalt) == wartet, grad
    finally:
        ds.hole = alt


def falscher_drucker(misst=True, speichert=True):
    """Ersetzt ds.hole: beantwortet Status, Konsole und G-Code. misst=False bildet den stillen Abbruch nach (0 Zeilen)."""
    import urllib.parse
    neu = [[round(0.01 * (x - y), 6) for x in range(7)] for y in range(7)]
    z = dict(befehle=[], konsole=[], matrix=[[0.0] * 5] * 5)

    def hole(pfad, **kw):
        if pfad.startswith("/server/gcode_store"): return {"gcode_store": list(z["konsole"])}
        if "script=" in pfad:
            g = urllib.parse.unquote(pfad.split("script=", 1)[1]); z["befehle"].append(g)
            if g == "BED_MESH_OUTPUT" and misst:
                z["konsole"].append(dict(time=len(z["konsole"]), message="Probed Z positions:\n" + "\n".join(" ".join(f"{v:.6f}" for v in r) for r in neu)))
            if g == "SAVE_CONFIG" and speichert: z["matrix"] = neu
            return "ok"
        return {"status": {"print_stats": {"state": "standby"}, "extruder": {"temperature": 40, "target": 0},
                           "heater_bed": {"temperature": 70, "target": 70}, "bed_mesh": {"profile_name": "default", "probed_matrix": z["matrix"]}}}
    return z, hole


def test_bett_neu_messen():
    import importlib.util, types
    if not importlib.util.find_spec("tkinter"):                       # ohne Tk (Cloud) reicht ein Platzhalter, reinigen.py lädt es beim Import
        sys.modules["tkinter"] = types.SimpleNamespace(ttk=None)
    import nivellieren
    alt, takt = ds.hole, nivellieren.TAKT
    nivellieren.TAKT = 0
    try:
        z, ds.hole = falscher_drucker()
        assert abs(nivellieren.messen(70, lambda t: None) - 0.12) < 1e-9
        g = z["befehle"]
        mess = next(n for n, x in enumerate(g) if "BED_MESH_CALIBRATE ROUND_PROBE_COUNT=7" in x)
        assert g[mess].startswith("M400\n") and mess < g.index("SAVE_CONFIG") < len(g) - 2 and g[-2] == "G28" and "G1 Z10" in g[-1]
        for fehler, gespeichert in ((dict(misst=False), False), (dict(speichert=False), True)):
            z, ds.hole = falscher_drucker(**fehler)
            try:
                nivellieren.messen(70, lambda t: None); raise AssertionError("hätte abbrechen müssen")
            except ds.Halt as f:
                assert "einschalten" in str(f)
            assert ("SAVE_CONFIG" in z["befehle"]) == gespeichert and z["befehle"][-1] == "M104 S0\nM140 S0"
    finally:
        ds.hole, nivellieren.TAKT = alt, takt


def test_adresse_aus_konfiguration():
    assert re.fullmatch(r"http://[\w.-]+:7125", ds.adresse())


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f(); print("ok", name)

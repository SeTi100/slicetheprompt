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
    assert r.returncode == 0 and name == "probe_v5s2_slot1.gcode", r.stderr
    assert not re.search(r"^(G9111|T\d)", text, re.M)
    vor = text[:text.index(";LAYER_CHANGE")]
    assert vor.index("G28 X Y") < vor.index("G28 Z") < vor.index("M109 S250") < vor.index("; Spirale")
    assert "G1 Z0.350" in text and "G1 Z0.550" in text        # 0,08 + 0,07 mm höher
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


def test_adresse_aus_konfiguration():
    assert re.fullmatch(r"http://[\w.-]+:7125", ds.adresse())


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f(); print("ok", name)

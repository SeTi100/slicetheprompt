"""PETG-Datei für den Kobra S1 druckfertig machen: ein Aufruf, egal welcher Agent. Anleitung: ANLEITUNG.md im selben Ordner.

Aufruf: petg_fertig.py EIN.gcode NAME --slot 1            NAME ohne Endung, ergibt NAME_v5s2_slot1.gcode (schneller Start, Normalfall)
        petg_fertig.py EIN.gcode NAME --slot 1 --laden    ergibt NAME_v5_slot1.gcode (langsamer Start, lädt die Spule selbst)
EIN ist die unbearbeitete Datei aus dem Slicer. Sie bleibt unverändert, vorhandene Dateien werden nie überschrieben.
"""
import argparse, hashlib, re, subprocess, sys, tempfile
from pathlib import Path

HIER = Path(__file__).resolve().parent


def lauf(skript, ein, aus):
    r = subprocess.run([sys.executable, "-X", "utf8", str(HIER / skript), str(ein), str(aus)], capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        sys.exit(f"ABBRUCH in {skript}: {(r.stderr.strip().splitlines() or ['unbekannter Fehler'])[-1]}\nNichts von Hand ändern, sondern dem Nutzer melden.")


p = argparse.ArgumentParser(); p.add_argument("ein", type=Path); p.add_argument("name"); p.add_argument("--slot", type=int, choices=(1, 2, 3, 4), required=True); p.add_argument("--laden", action="store_true")
a = p.parse_args()
text = a.ein.read_text(encoding="utf-8")
material = re.search(r"^; filament_type\s*=\s*([^;\s]+)", text, re.M)
if not material or material[1].upper() != "PETG": sys.exit("ABBRUCH: Das ist keine PETG-Datei. PLA wird nicht nachbearbeitet.")
if "; --- Startlinie: Anfang" in text: sys.exit("ABBRUCH: Diese Datei ist schon bearbeitet. Bitte die unbearbeitete Datei aus dem Slicer nehmen.")
if len(set(re.findall(r"^T\d", text, re.M))) > 1: sys.exit("ABBRUCH: Mehrfarbige Datei, das kann dieses Skript nicht.")
if re.search(r"slot[1-4]|_v5|\.gcode$", a.name, re.I): sys.exit("ABBRUCH: NAME ohne Endung, ohne slot und ohne v5 angeben.")
ziel = a.ein.parent / f"{a.name}_{'v5' if a.laden else 'v5s2'}_slot{a.slot}.gcode"
if ziel.exists(): sys.exit(f"ABBRUCH: {ziel.name} gibt es schon. Jede Fassung braucht einen neuen Namen.")
with tempfile.TemporaryDirectory() as ordner:
    v5, fertig = Path(ordner) / "v5.gcode", Path(ordner) / "fertig.gcode"
    lauf("petg_datei_v5.py", a.ein, v5)
    if a.laden:
        z = re.sub(r"^T\d.*\n", "", v5.read_text(encoding="utf-8"), flags=re.M)
        z = re.sub(r"^(G9111 .*\n)", lambda m: f"{m[1]}T{a.slot - 1} ; Slot {a.slot} laden\n", z, count=1, flags=re.M)
        fertig.write_text(z, encoding="utf-8", newline="\n")
    else: lauf("schnellstart.py", v5, fertig)
    inhalt = fertig.read_bytes()
with open(ziel, "xb") as f: f.write(inhalt)
wert = lambda m: (re.search(m, text, re.M) or [None, "unbekannt"])[1].strip()
meter = wert(r"^; (?:total )?filament used \[mm\]\s*=\s*([\d.]+)")
zeit = wert(r"^; estimated printing time .normal mode.\s*=\s*(.+)")
hoehe = wert(r"^; layer_height\s*=\s*([\d.]+)")
print(f"Datei        {ziel.name}\nKennung      {hashlib.sha256(inhalt).hexdigest()[:4].upper()}\nDruckzeit    {zeit}\n"
      f"Filament     {float(meter) / 1000:.2f} m PETG aus Slot {a.slot}\nSchichthöhe  {hoehe} mm\n"
      + ("Start        langsam (mindestens 6 min), lädt die Spule selbst" if a.laden else f"Start        rund 2 min vorgeheizt. Slot {a.slot} muss schon geladen sein, nur aus dem Druckfenster starten"))
if ";TYPE:Brim" in text: print("WARNUNG      Die Datei enthält einen Haftrand. Der Nutzer will keinen: melden.")

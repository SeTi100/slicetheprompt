"""Bettmessung (7x7) vor dem Druck: messen, speichern und prüfen, ob der Drucker die neuen Werte wirklich übernommen hat.

BED_MESH_CALIBRATE steht nicht auf der Freigabeliste für Druckdateien, darum löst das Druckfenster die Messung vor dem Start aus.
Rinkhals/GoKlipper übergeht PROBE_COUNT bei eckigem Bett; ROUND_PROBE_COUNT wirkt. Das M400 davor verhindert, dass Rinkhals
das Skript durch seine eigene Routine ersetzt. Bricht der Drucker still ab (0 Zeilen), hilft nur ein Neustart (30.12.2026).
"""
import os, re, time
import druck_start as ds
from reinigen import FREI, gcode, wach

PUNKTE, ANTASTEN_AB, BETT_MAX = 7, 70, 85
TAKT = float(os.environ.get("DRUCKSTART_NIVELLIEREN_TAKT", 2))
NEUSTART = "Drucker am Schalter aus- und wieder einschalten, dann nochmals."


def lies():
    s = ds.hole("/printer/objects/query?print_stats&extruder=temperature,target&heater_bed=temperature,target&bed_mesh")["status"]
    if s["print_stats"].get("state") not in FREI:
        raise ds.Halt("Am Drucker läuft inzwischen ein Druck. Ich fasse nichts mehr an.")
    return s


def konsole():
    return ds.hole("/server/gcode_store?count=200")["gcode_store"]


def gemessen():
    """Die eben gemessenen Werte aus BED_MESH_OUTPUT. bed_mesh in Moonraker zeigt bis SAVE_CONFIG noch die alten."""
    vor = {(e["time"], e["message"]) for e in konsole()}
    gcode("BED_MESH_OUTPUT")
    for _ in range(10):
        text = "\n".join(e["message"] for e in konsole() if (e["time"], e["message"]) not in vor)
        if "Probed Z positions" in text:
            zeilen = [re.findall(r"-?\d+\.\d+", z) for z in text.split("Probed Z positions", 1)[1].splitlines()]
            return [[float(v) for v in z] for z in zeilen if len(z) >= 3]
        time.sleep(TAKT / 2)
    return []


def warte(fertig, melden, text, frist):
    ende = time.time() + frist
    while True:
        s = lies()
        if fertig(s): return
        if time.time() > ende: raise ds.Halt(f"Nach {round(frist / 60)} min nicht so weit: {text.format(**s)}. Abgebrochen.")
        melden(text.format(**s)); time.sleep(TAKT)


def messen(bett, melden=print):
    """Heizt das Bett, misst, speichert. Wirft ds.Halt, wenn die neuen Werte nicht sicher übernommen sind. Gibt den Höhenunterschied in mm."""
    if not 0 < bett <= BETT_MAX: raise ds.Halt(f"Betttemperatur {bett} °C ist nicht erlaubt.")
    gut = False
    wach(True)
    try:
        lies()
        gcode(f"M104 S0\nM140 S{bett:g}")
        warte(lambda s: s["heater_bed"]["temperature"] >= bett - 2 and s["extruder"]["temperature"] <= ANTASTEN_AB, melden,
              "Bett {heater_bed[temperature]:.0f} °C, Düse kühlt: {extruder[temperature]:.0f} °C", 900)
        melden("Nullpunkte suchen …"); gcode("G28", 180)
        melden(f"Bett wird an {PUNKTE * PUNKTE} Punkten gemessen, rund 5 min …")
        gcode(f"M400\nBED_MESH_CALIBRATE ROUND_PROBE_COUNT={PUNKTE} ALGORITHM=bicubic", 1800)
        m = gemessen()
        if len(m) != PUNKTE or {len(z) for z in m} != {PUNKTE}:
            raise ds.Halt(f"Der Drucker hat nicht gemessen. {NEUSTART}")
        werte = [v for z in m for v in z]
        if max(map(abs, werte)) > 2: raise ds.Halt("Die Messwerte sind unplausibel. Nichts gespeichert. " + NEUSTART)
        melden("Speichern und prüfen …"); gcode("SAVE_CONFIG")
        for _ in range(15):
            time.sleep(TAKT)
            try: b = lies()["bed_mesh"]
            except OSError: continue
            g = b.get("probed_matrix") or []
            if b.get("profile_name") == "default" and len(g) == PUNKTE and all(
                    len(x) == PUNKTE and all(abs(p - q) < 1e-4 for p, q in zip(x, y)) for x, y in zip(g, m)):
                break
        else: raise ds.Halt("Die neuen Werte sind nicht sicher gespeichert. " + NEUSTART)
        gcode("G28", 180); gcode(f"G90\nG1 Z10 F600\nM140 S{bett:g}")     # Düse weg vom Bett, bevor die Druckdatei X und Y sucht
        gut = True
        return max(werte) - min(werte)
    except ds.Halt: raise
    except Exception as f: raise ds.Halt(f"Messung: keine klare Antwort vom Drucker ({type(f).__name__}). {NEUSTART}")
    finally:
        if not gut:
            try:
                lies(); gcode("M104 S0\nM140 S0", 20)
            except ds.Halt: pass
            except Exception: melden("ACHTUNG: Heizung nicht sicher aus. Bitte am Drucker prüfen.")
        wach(False)

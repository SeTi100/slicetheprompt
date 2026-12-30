"""Bereitet einen PETG-G-Code für den Kobra S1 nach: Düse höher, Startlinie, am Ende abkühlen und kurz abstreifen.

Aufruf: petg_datei_v5.py EIN AUS
Abkühlen über dem Auswurf und dabei zweimal kurz hin und zurück über die Abstreifkante (X72 bis X77, Y273), bei rund
155 und 140 °C. Zwei Züge erst bei 140 °C liessen einen 1,5 cm langen Faden hängen (27.12.2026). Kein Hin und Her an der Rolle (X81 bis X96).
Zeitgesteuert über langsame Fahrten statt G4/M109 (am S1 nicht belegt), damit nichts hängen bleibt.

Startlinie: G9111 spült und streift heiss ab, danach tropft die Düse. Darum zuerst zurückziehen, über den Rand nach vorne
fahren, dort einen Tropfen und eine Linie legen. Der Ball an der Düse bleibt daran hängen statt am Teil.

Start: G9111 lädt, spült und streift bei extruderTemp ab. Bei 250 °C verschmierte das die Düse, darum START_TEMP; die
Drucktemperatur kommt erst vorne am Bettrand, direkt vor der Startlinie.
"""
import re
import sys

HOEHER = 0.08          # mm, nur PETG; Versuch zum Vergleich mit 0,04 (27.12.2026)
ZIEL = 140             # °C, gemessen nach 94 s mit vollem Lüfter
PAUSEN = (5, 1)        # Fahrten zu 15 s (2 mm mit 8 mm/min) vor jedem Abstreifen; gemessen 60 s = 175 °C, 90 s = 143 °C
RUECKZUG = 10          # mm am Druckende gegen Nachlaufen; mit 3 mm liefen 1,5 bis 2,5 cm Faden nach (27.12.2026)
START_TEMP = 220       # °C, unteres Ende des PETG-Profils
ende_alt = "G1 E-2 F3000\n"
anker = "G1 Y270; throw_position_y\n"

zeilen = open(sys.argv[1], encoding="utf-8").readlines()
assert zeilen.count(anker) == 1 and zeilen.count(ende_alt) == 1, "Druckende sieht anders aus als erwartet"
i, j = zeilen.index(anker), zeilen.index(ende_alt)
assert j < i and not any(z.startswith("M84") for z in zeilen[:i]), "Motoren schon aus"

for n in range(j):
    if re.match(r"G[0-3] ", zeilen[n]):
        zeilen[n] = re.sub(r"^([^;]*? Z)(-?\d*\.?\d+)", lambda m: f"{m[1]}{float(m[2]) + HOEHER:.3f}", zeilen[n])

LINIE_X, LINIE_Y, LAENGE = 20, 2, 100               # vorne am Rand, ausserhalb der nutzbaren 240 x 240 mm
BREITE, HOEHE = 0.6, 0.3
E_LINIE = LAENGE * BREITE * HOEHE / (3.14159 * 1.75 ** 2 / 4)     # Bahnvolumen durch Filamentquerschnitt
start = ["; --- Startlinie: Anfang ---\n", "G1 E-1.5 F4800 ; gegen Nachtropfen\n", "G1 Z5 F900\n",
         "G1 Y250 F12000 ; am Rand entlang nach vorne\n", "G1 X0 F12000\n", f"G1 Y{LINIE_Y} F12000\n", f"G1 X{LINIE_X} F12000\n",
         "M400\n", "M109 S@TEMP@ ; erst hier auf Drucktemperatur\n",
         f"G1 Z{HOEHE} F600\n", "G1 E1.5 F1800\n", "G1 E4 F200 ; Tropfen nimmt den Ball auf\n",
         f"G1 X{LINIE_X + LAENGE} E{E_LINIE:.2f} F1200\n", "G1 Z1 F900\n", "; --- Startlinie: Ende ---\n"]
block = ["; --- Duese reinigen: Anfang ---\n", "G90\n", "M400\n", "M140 S0\n", f"M104 S{ZIEL}\n", "M106 S255\n"]
for fahrten in PAUSEN:
    block += [f"G1 X{46 if n % 2 == 0 else 44} F8 ; abkuehlen ohne Beruehrung, 15 s\n" for n in range(fahrten)]
    block += ["G1 Y250 F12000\n", "G1 X81 F8000\n", "G1 Y273 F8000\n", "G1 X72 F8000 ; hin\n", "G1 X83 F8000 ; zurueck\n",
              "G1 Y250 F8000\n", "G1 X44 F12000\n", "G1 Y270 F12000\n", "M400\n"]
block += ["M106 S0\n", "; --- Duese reinigen: Ende ---\n"]
zeilen[j] = f"G1 E-{RUECKZUG} F1800 ; statt 2 mm, bei heisser Duese\n"
zeilen[i + 1:i + 1] = block
k = zeilen.index(";LAYER_CHANGE\n")
assert any(z.startswith("G9111") for z in zeilen[:k]) and "M83" in "".join(zeilen[:k]), "Druckbeginn sieht anders aus als erwartet"
assert not any(re.match(r"G[0-3] ", z) for z in zeilen[:k]), "Schon Fahrten vor der ersten Schicht"
g = next(n for n in range(k) if zeilen[n].startswith("G9111"))
temp = int(re.search(r"extruderTemp=(\d+)", zeilen[g])[1])
assert 230 <= temp <= 260, "Keine PETG-Temperatur"
assert not any(re.match(r"M10[49] ", z) for z in zeilen[:k]), "Düsentemperatur wird schon anders gesetzt"
zeilen[g] = zeilen[g].replace(f"extruderTemp={temp}", f"extruderTemp={START_TEMP}")
zeilen[k:k] = [z.replace("@TEMP@", str(temp)) for z in start]
open(sys.argv[2], "w", encoding="utf-8", newline="\n").writelines(zeilen)

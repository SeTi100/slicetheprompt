"""Ersetzt in einer fertigen PETG-Datei für den Kobra S1 (nach petg_datei_v5.py) Anycubics Startbefehl G9111 durch einen kürzeren Ablauf.

Aufruf: schnellstart.py EIN AUS
G9111 heizt die Düse zum Abstreifen auf 205 °C und wartet dann über eine Minute auf 140 °C. Hier geht sie nur bis 140 °C:
Rest abstreifen, einmal in der Bettmitte antasten (G28 Z), vorne auf Drucktemperatur heizen.
Nur G- und M-Befehle: Andere stehen nicht auf der Freigabeliste der Firmware für Druckdateien (white_lists) und werden darin vermutlich
übergangen, so wie SET_GCODE_OFFSET. Darum fehlen Anycubics Höhenmessung (LEVIQ2_AUTO_ZOFFSET) und das Laden der Bettmessung. Die Höhe
steht fest in der Datei, und druck_start.py setzt vor dem Start den Versatz auf 0 und prüft, ob die Bettmessung geladen ist.
Bedingung: Das Filament ist schon geladen. Es wird weder geladen noch gespült, darum fällt auch der T-Befehl weg.
"""
import math
import re
import sys

ANTASTEN = 140       # °C, gleich wie G9111; darunter ist PETG fest, darüber verfälscht ein Tropfen die Höhe
ZUEGE = 6            # hin und zurück an der Rolle (X81 bis X96, Y273), G9111 macht 14
HOEHER = 0.07        # mm zusätzlich zu v5 (0,08): ergibt 0,15 wie beim schönsten PETG-Druck, dort kamen 0,07 von G9111

# Spirale nach der Startlinie: v5 zieht am Druckende 10 mm zurück, die Linie allein bringt nur rund 13 mm. War etwas ausgelaufen,
# kam vorne kaum Material (30.12.2026). Die Spirale schiebt gut 12 mm mehr nach, danach fliesst es gleichmässig.
MITTE, RADIUS, ABSTAND, HOCH = (128, 7.5), 5.5, 0.6, 0.3

z = open(sys.argv[1], encoding="utf-8").readlines()
g = [n for n, x in enumerate(z) if x.startswith("G9111")]
assert len(g) == 1, "Genau ein G9111 erwartet"
g = g[0]
bett = int(re.search(r"bedTemp=(\d+)", z[g])[1])
assert 40 <= bett <= 85, "Betttemperatur ausserhalb 40 bis 85 °C"
a, b, k = z.index("; --- Startlinie: Anfang ---\n"), z.index("; --- Startlinie: Ende ---\n"), z.index(";LAYER_CHANGE\n")
assert g < a < b < k, "Dateianfang sieht anders aus als erwartet"
assert not any(re.match(r"(G[0-3]|G28|M10[49]|M1[49]0) ", x) for x in z[:a]), "Vor der Startlinie steht schon eine Fahrt oder Heizung"
for n in range(a, len(z)):
    if re.match(r"G[0-3] ", z[n]):
        z[n] = re.sub(r"^([^;]*? Z)(-?\d*\.?\d+)", lambda m: f"{m[1]}{float(m[2]) + HOEHER:.3f}", z[n])
werkzeuge = [n for n, x in enumerate(z) if re.match(r"T\d", x)]
assert all(g < n < a for n in werkzeuge) and len(werkzeuge) <= 1, "Mehrfarbige Datei"

# In der Startlinie: kein Rückzug bei 140 °C (unter 170 °C bricht die Firmware ab), der Ball fällt trotzdem auf den Tropfen
kalt = "G1 E-1.5 F4800 ; gegen Nachtropfen\n"
assert z[a + 1] == kalt, "Startlinie sieht anders aus als erwartet"
temp = int(re.search(r"^M109 S(\d+)", "".join(z[a:b]), re.M)[1])
z[a + 1] = f"M104 S{temp} ; heizt schon auf der Fahrt nach vorne\n"
for n in werkzeuge:
    z[n] = "; T-Befehl entfernt, Filament muss geladen sein\n"

def spirale():
    """Von innen nach aussen, 20 mm/s"""
    (mx, my), aus, e_je_mm = MITTE, [], ABSTAND * HOCH / (math.pi * 1.75 ** 2 / 4)
    n = round(RADIUS / ABSTAND * 36); x0, y0 = mx, my
    for i in range(1, n + 1):
        r, w = RADIUS * i / n, math.radians(10 * i); x, y = mx + r * math.cos(w), my + r * math.sin(w)
        aus.append(f"G1 X{x:.3f} Y{y:.3f} E{math.dist((x0, y0), (x, y)) * e_je_mm:.4f} F1200\n"); x0, y0 = x, y
    return aus


# Platz prüfen: in der ersten Schicht darf nichts bei der Spirale gedruckt werden
x = y = 999.0
zweite = [n for n, t in enumerate(z) if t == ";LAYER_CHANGE\n"][1:2] or [len(z)]
for t in z[k:zweite[0]]:
    if re.match(r"G[1-3] ", t):
        w = {q: float(v) for q, v in re.findall(r"([XYE])(-?\d*\.?\d+)", t.split(";")[0])}
        x0, y0, x, y = x, y, w.get("X", x), w.get("Y", y)
        if w.get("E", 0) > 0 and min(y0, y) < MITTE[1] + RADIUS + 2 and min(x0, x) < MITTE[0] + RADIUS + 2 and max(x0, x) > MITTE[0] - RADIUS - 2:
            sys.exit("Vorne ist kein Platz für die Spirale, das Teil liegt zu nah. Teil auf der Platte nach hinten schieben.")
hoch = f"{HOCH + HOEHER:.3f}"
z[b:b] = ["; Spirale: Druck in der Duese aufbauen\n", f"G1 X{MITTE[0]} Y{MITTE[1]} F12000\n", f"G1 Z{hoch} F900\n", *spirale(), f"G1 Z{1 + HOEHER:.3f} F900\n"]

start = ["; --- Schnellstart: Anfang (statt G9111) ---\n", f"M140 S{bett}\n", f"M104 S{ANTASTEN}\n", "G90\n", "G28 X Y\n",
         "G1 Y250 F12000 ; am linken Rand nach hinten\n", "G1 X81 F8000\n", f"M109 S{ANTASTEN}\n", f"M190 S{bett}\n", "G1 Y273 F8000\n"]
start += ["G1 X96 F8000\n", "G1 X81 F8000\n"] * ZUEGE
start += ["G1 X72 F8000 ; Kante\n", "G1 X77 F8000\n", "G1 X72 F8000\n", "G1 X83 F8000\n", "G1 Y250 F8000\n", "M400\n", "G28 Z\n"]
start += ["; --- Schnellstart: Ende ---\n"]
z[g:g + 1] = start
open(sys.argv[2], "w", encoding="utf-8", newline="\n").writelines(z)

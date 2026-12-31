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
ERSTE = 0.02         # dasselbe nur für die erste Schicht des Teils: Summe 0,10. Höhenprobe 31.12.2026: unten am schönsten bei 0,10,
                     # oben strich die Düse aber durch. Ab Schicht 2 bleibt es bei 0,15, so hat der Überschuss Platz.

# Spirale nach der Startlinie: v5 zieht am Druckende 10 mm zurück, die Linie allein bringt nur rund 13 mm. War etwas ausgelaufen,
# kam vorne kaum Material (30.12.2026). Die Spirale schiebt mehr nach, danach fliesst es gleichmässig.
# Einlagig liessen sich Linie und Spirale nicht abziehen (30.12.2026): zu dünn, und die Linie fuhr 0,08 mm tiefer als das Teil, weil v5
# nur das Teil anhebt. Darum jetzt gleich hoch wie das Teil, breiter und in einem Zug doppelt: Linie, Spirale nach innen, darüber
# Spirale nach aussen und Linie zurück. Alles hängt zusammen, die Spirale ist die Lasche zum Abziehen.
MITTE, RADIUS, ABSTAND, HOCH, BREIT = (128, 7.5), 5.5, 0.6, 0.3, 0.8
V5_HOEHER = 0.08     # wie HOEHER in petg_datei_v5.py

z = open(sys.argv[1], encoding="utf-8").readlines()
g = [n for n, x in enumerate(z) if x.startswith("G9111")]
assert len(g) == 1, "Genau ein G9111 erwartet"
g = g[0]
bett = int(re.search(r"bedTemp=(\d+)", z[g])[1])
assert 40 <= bett <= 85, "Betttemperatur ausserhalb 40 bis 85 °C"
a, b, k = z.index("; --- Startlinie: Anfang ---\n"), z.index("; --- Startlinie: Ende ---\n"), z.index(";LAYER_CHANGE\n")
assert g < a < b < k, "Dateianfang sieht anders aus als erwartet"
assert not any(re.match(r"(G[0-3]|G28|M10[49]|M1[49]0) ", x) for x in z[:a]), "Vor der Startlinie steht schon eine Fahrt oder Heizung"
zweite = [n for n, t in enumerate(z) if t == ";LAYER_CHANGE\n"][1:2] or [len(z)]
for n in range(a, len(z)):
    if re.match(r"G[0-3] ", z[n]):
        plus = ERSTE if k <= n < zweite[0] else HOEHER
        z[n] = re.sub(r"^([^;]*? Z)(-?\d*\.?\d+)", lambda m: f"{m[1]}{float(m[2]) + plus:.3f}", z[n])
werkzeuge = [n for n, x in enumerate(z) if re.match(r"T\d", x)]
assert all(g < n < a for n in werkzeuge) and len(werkzeuge) <= 1, "Mehrfarbige Datei"

# In der Startlinie: kein Rückzug bei 140 °C (unter 170 °C bricht die Firmware ab), der Ball fällt trotzdem auf den Tropfen
kalt = "G1 E-1.5 F4800 ; gegen Nachtropfen\n"
assert z[a + 1] == kalt, "Startlinie sieht anders aus als erwartet"
temp = int(re.search(r"^M109 S(\d+)", "".join(z[a:b]), re.M)[1])
z[a + 1] = f"M104 S{temp} ; heizt schon auf der Fahrt nach vorne\n"
for n in werkzeuge:
    z[n] = "; T-Befehl entfernt, Filament muss geladen sein\n"

def bahn(punkte, breite, tempo):
    """Bahn mit der Düse auf HOCH, erster Punkt = wo die Düse schon steht"""
    e_je_mm = breite * HOCH / (math.pi * 1.75 ** 2 / 4)
    return [f"G1 X{q[0]:.3f} Y{q[1]:.3f} E{math.dist(p, q) * e_je_mm:.4f} F{tempo}\n" for p, q in zip(punkte, punkte[1:])]


# Von der Mitte nach aussen, endet links aussen beim Anschluss der Startlinie
n = round(RADIUS / ABSTAND * 36)
spirale = [(MITTE[0] + RADIUS * i / n * math.cos(w), MITTE[1] + RADIUS * i / n * math.sin(w)) for i in range(n + 1) for w in [math.radians(180 + 10 * (i - n))]]


# Platz prüfen: in der ersten Schicht darf nichts bei der Spirale gedruckt werden
x = y = 999.0
for t in z[k:zweite[0]]:
    if re.match(r"G[1-3] ", t):
        w = {q: float(v) for q, v in re.findall(r"([XYE])(-?\d*\.?\d+)", t.split(";")[0])}
        x0, y0, x, y = x, y, w.get("X", x), w.get("Y", y)
        if w.get("E", 0) > 0 and min(y0, y) < MITTE[1] + RADIUS + 2 and min(x0, x) < MITTE[0] + RADIUS + 2 and max(x0, x) > MITTE[0] - RADIUS - 2:
            sys.exit("Vorne ist kein Platz für die Spirale, das Teil liegt zu nah. Teil auf der Platte nach hinten schieben.")
linie = [n for n in range(a, b) if re.match(r"G1 X\d+ E[\d.]+ F1200\n", z[n])]
assert len(linie) == 1 and z[linie[0] - 1].startswith("G1 E4 ") and z[linie[0] + 1].startswith("G1 Z") and linie[0] + 2 == b, "Startlinie sieht anders aus als erwartet"
y0 = float(re.findall(r"^G1 Y([\d.]+) F", "".join(z[a:b]), re.M)[-1])
x0 = float(re.findall(r"^G1 X([\d.]+) F", "".join(z[a:b]), re.M)[-1])
x1 = float(re.match(r"G1 X(\d+)", z[linie[0]])[1])
unten, boden = [(x0, y0), (x1, y0), spirale[-1]], HOEHER + V5_HOEHER
for n in range(a, linie[0]):
    if z[n].startswith(f"G1 Z{HOCH + HOEHER:.3f} "): z[n] = f"G1 Z{HOCH + boden:.3f} F600 ; gleich hoch wie das Teil\n"
assert sum(x.startswith(f"G1 Z{HOCH + boden:.3f} ") for x in z[a:b]) == 1, "Startlinie sieht anders aus als erwartet"
z[linie[0]:b] = [*bahn(unten, BREIT, 1200), "; Spirale: Druck in der Duese aufbauen, zweilagig zum Abziehen\n", *bahn(spirale[::-1], ABSTAND, 1200),
                 f"G1 Z{2 * HOCH + boden:.3f} F600\n", *bahn(spirale, ABSTAND, 1800), *bahn(unten[::-1], BREIT, 1800), f"G1 Z{2 * HOCH + boden + 1:.3f} F900\n"]

start = ["; --- Schnellstart: Anfang (statt G9111) ---\n", f"M140 S{bett}\n", f"M104 S{ANTASTEN}\n", "G90\n", "G28 X Y\n",
         "G1 Y250 F12000 ; am linken Rand nach hinten\n", "G1 X81 F8000\n", f"M109 S{ANTASTEN}\n", f"M190 S{bett}\n", "G1 Y273 F8000\n"]
start += ["G1 X96 F8000\n", "G1 X81 F8000\n"] * ZUEGE
start += ["G1 X72 F8000 ; Kante\n", "G1 X77 F8000\n", "G1 X72 F8000\n", "G1 X83 F8000\n", "G1 Y250 F8000\n", "M400\n", "G28 Z\n"]
start += ["; --- Schnellstart: Ende ---\n"]
z[g:g + 1] = start
open(sys.argv[2], "w", encoding="utf-8", newline="\n").writelines(z)

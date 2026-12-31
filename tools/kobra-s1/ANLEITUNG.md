# Kobra S1: Druckdateien fertig machen und starten

Verbindlich für **jeden** Agenten (Claude Code, Codex, Antigravity, Cloud). Stand 30.12.2026. Alle Befehle vom Repository-Ordner aus.
Gilt nur für den Anycubic Kobra S1 **mit Rinkhals** (Moonraker auf Port 7125), geprüft mit Firmware 2.7.3.7 und 0,4-mm-Düse.
Ohne Rinkhals gilt der Ablauf in `AGENTS.md`. Nie auf den Creality Hi übertragen.
Der Drucker wird unter `printer.host` aus `config/drucker/kobra-s1/drucker.yaml` angesprochen. Protokoll und Einstellungen liegen lokal in `projects/_druckstart/` (nicht im Git).

## Kurz: was du tun musst

| Fall | Vorgehen |
|---|---|
| **PETG, Spule ist schon geladen** (Normalfall) | `uv run --no-sync python tools/kobra-s1/petg_fertig.py EIN.gcode NAME --slot 1` |
| **PETG, Spule muss erst geladen oder gewechselt werden** | derselbe Befehl mit `--laden` |
| **PLA** | keine Nachbearbeitung. Datei aus dem Slicer als `NAME_slotN.gcode` in `out/` legen |

- `EIN.gcode` ist die **unbearbeitete** Datei aus `uv run slicetheprompt slice <projekt>`. `NAME` ohne Endung, ohne `v5`, ohne `slot`.
- Ergebnis im selben Ordner: `NAME_v5s4_slot1.gcode` (schneller Start) oder `NAME_v5_slot1.gcode` (langsamer Start, lädt selbst).
- Meldet das Skript ABBRUCH: nichts von Hand ändern, keine Prüfung ausbauen, sondern dem Nutzer die Meldung zeigen.
- Nach jedem neuen Slicen neu ausführen, mit neuem Namen.

## Dem Nutzer vor dem Druck nennen
Dateiname, Kennung (erste 4 Zeichen der SHA256, gibt das Skript aus), Druckzeit, Startzeit, Filament in Metern, Material, Schichthöhe, Slot.
Startzeit: schneller Start rund 2 min (vorgeheizt), langsamer Start mindestens 6 min. Nach dem Teil folgen noch rund 2 min Abkühlen und Reinigen.

## Drucken
1. Der Nutzer startet selbst: `Druckfenster.cmd` öffnen, Datei wählen, „Vorheizen“, „Das Bett ist frei“ anhaken, „Drucken“.
2. Ein Agent startet nur, wenn der Nutzer für genau diese Datei „drucken“ **und** „Bett frei“ geschrieben hat:
   `uv run --no-sync python tools/kobra-s1/druck_start.py --datei NAME_v5s4_slot1.gcode --sha ERSTE_8_ZEICHEN --bett-frei`
3. Genau ein Versuch. Bei unklarer Antwort nie wiederholen, sondern am Drucker nachsehen lassen.

## Bett neu messen (abschaltbar, Voreinstellung aus)
Haken „Vorher Bett neu messen“ im Druckfenster oder `druck_start.py … --nivellieren`. Vor dem Start: Bett auf Drucktemperatur,
7 x 7 Punkte messen (`ROUND_PROBE_COUNT=7`, rund 5 min), `SAVE_CONFIG`, dann prüfen, ob der Drucker genau die neuen Werte zeigt.
Nur dann wird gedruckt. Die Düse muss sauber sein, sonst sind die Werte falsch. Misst der Drucker nicht (bricht nach wenigen
Sekunden ab), ihn aus- und wieder einschalten. Die Nivellierung am Display misst nur 5 x 5 und überschreibt das 7 x 7-Mesh.

## Verboten
- Dateien mit schnellem Start (`v5s…`) anders starten: nicht über Mainsail, Fluidd, das Druckerdisplay, `slicetheprompt print` oder `upload_and_print`.
  Nur Druckfenster und `druck_start.py` setzen vorher den Höhenversatz auf 0 und prüfen die Bettmessung. Sonst stimmt die Düsenhöhe nicht.
- Bei PETG den Freigabe-Token aus `slice` benutzen. Er gehört zur unbearbeiteten Datei.
- `G9111` von Hand entfernen oder den Startblock in andere Dateien kopieren.
- `motion_report` abfragen (kann den Drucker abstürzen lassen), `printer.cfg` ändern, `TEMPERATURE_WAIT` in Druckdateien schreiben (friert den Druck ein).

## Wann ist die Spule geladen?
Im Druckfenster steht oben „Slot 1 geladen“. Nach einem Druck bleibt das Filament geladen. **Nach einem Abbruch** zieht der Drucker es meist zurück:
dann `--laden` nehmen oder am Display laden. Das Fenster startet nicht, wenn der falsche oder kein Slot geladen ist.

## Was der schnelle Start macht
Anycubics Befehl `G9111` heizt die Düse auf 205 °C, kühlt sie auf 140 °C ab, tastet, heizt wieder und lädt: rund 6 min. Der Ersatz (`schnellstart.py`):
Bett auf Zieltemperatur und Düse auf 140 °C, X und Y nullen, Rest abstreifen, einmal in der Bettmitte antasten, vorne auf Drucktemperatur heizen,
Startlinie, Spirale, Teil. Gemessen am 30.12.2026: 2 min 8 s bis zum Teil statt rund 6 min.

- **Höhe:** `petg_datei_v5.py` hebt um 0,08 mm an, `schnellstart.py` um weitere 0,07 mm (das machte sonst `G9111`). Summe 0,15 mm, Wert des schönsten PETG-Drucks.
  Beim schnellen Start liegt nur die erste Schicht des Teils 0,05 mm tiefer (Summe 0,10, `ERSTE` in `schnellstart.py`); Startspur und ab Schicht 2 bleiben bei 0,15.
- **Startlinie und Spirale** (Mitte X128 Y7,5, Durchmesser 11 mm): zweilagig in einem Zug und gleich hoch wie das Teil, damit man alles an der Spirale abziehen kann.
  Einlagig (`v5s2`) blieb es auf der Platte kleben. Die Spirale baut Druck in der Düse auf, weil am Druckende 10 mm zurückgezogen werden. Das Teil muss vorne Platz lassen,
  bei X115 bis 141 also hinter Y15 liegen. Sonst bricht das Skript ab: Teil auf der Platte nach hinten schieben und neu slicen.
- **Warmes Bett:** `M190` wartet auch, wenn das Bett zu warm ist (nach dem Vorheizen 72 bis 73 statt 70 °C, kostete rund 1:45 min). Ist das Bett beim Start
  schon warm, ersetzen Druckfenster und `druck_start.py` es beim Hochladen durch `M140`. Die Datei auf dem PC und ihre Kennung bleiben gleich.
- **Nur G- und M-Befehle:** Die Firmware hat eine Freigabeliste für Druckdateien. `SET_GCODE_OFFSET`, `BED_MESH_*` und `LEVIQ2_*` stehen nicht darauf und werden vermutlich übergangen.

## Nach `git pull` auf einem anderen PC
Skripte, Regeln und diese Anleitung kommen mit dem Pull. Der Agent braucht danach einen neuen Chat, damit er `AGENTS.md` neu liest.
Lokal und **nicht** im Git ist Folgendes; der Agent prüft es vor dem ersten Druck auf diesem PC:

1. **Voreinstellung:** In `config/lokal.yaml` muss `standard_drucker: kobra-s1` stehen (im Studio unten links wählbar). Ohne die Datei gilt der Creality Hi.
2. **Slicer:** `uv run --no-sync slicetheprompt setup --drucker kobra-s1` richtet OrcaSlicer ein. Einmal je PC.
3. **Druckfenster:** `tools/kobra-s1/Druckfenster.cmd` braucht `.venv` (sonst einmal `uv sync`). Autostart per Rechtsklick auf das Symbol schaltet nur der Nutzer ein.
4. **Protokoll:** Schon gestartete Dateien und zurückgezogenes Filament merkt sich jeder PC nur für sich (`projects/_druckstart/`). Wurde auf einem anderen PC gedruckt oder die Düse gereinigt, den Nutzer fragen.
5. **Eigene Teile** (`projects/`) kommen nicht mit. Druckdateien von einem anderen PC kopieren oder neu slicen.

Bricht `git pull` ab, weil lokale Änderungen überschrieben würden: nichts verwerfen, kein `reset`, `checkout` oder `stash`, sondern dem Nutzer die genannten Dateien zeigen.

## Dateien
| Datei | Zweck |
|---|---|
| `petg_fertig.py` | der eine Befehl für PETG, ruft die beiden nächsten auf |
| `petg_datei_v5.py` | Startlinie, Höhe, Abkühlen und Reinigen am Ende |
| `schnellstart.py` | ersetzt `G9111` |
| `Druckfenster.cmd`, `druck_fenster.pyw`, `vorheizen.py`, `reinigen.py` | Fenster für den Nutzer |
| `nivellieren.py` | Bett neu messen, speichern, prüfen (vom Fenster und `druck_start.py` aufgerufen) |
| `druck_start.py` | prüft und startet genau einmal |

## Stand der Prüfung
- Am Drucker bewährt: schneller Start `v5s1` und Vorheizen (je ein Druck, PETG, 30.12.2026).
- Gedruckt, aber Startspuren kaum ablösbar: `v5s2` (einlagige Spirale).
- Höhenprobe `v5s3` (31.12.2026): zweilagige Startspur gut lösbar. Unten am schönsten bei Summe 0,10, oben ab 0,20 ohne Düsenspuren.
- Noch nicht gedruckt: die tiefere erste Schicht (`v5s4`). Bis zum ersten guten Druck den Nutzer bitten, beim Start zuzuschauen.
- Noch nicht am Drucker gelaufen: „Vorher Bett neu messen“ aus dem Druckfenster (dieselben Befehle liefen am 30.12.2026 einzeln).
- PLA mit schnellem Start gibt es noch nicht.

## Zurück zum alten Ablauf
`petg_fertig.py` mit `--laden` ergibt den bisherigen Start mit `G9111`.

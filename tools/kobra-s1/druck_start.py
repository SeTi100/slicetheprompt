"""Startet eine fertige Druckdatei auf dem Kobra S1 (Rinkhals, Moonraker). Prüft Drucker und Slot, startet genau einmal.

Doppelklick auf "Druck starten.cmd" oder: druck_start.py [--datei NAME --sha ANFANG --bett-frei]
Mit --bett-frei wird nicht nachgefragt; nur verwenden, wenn der Nutzer "drucken" und "Bett frei" für genau diese Datei geschrieben hat.
"""
import argparse, datetime, hashlib, json, os, re, sys, time, urllib.parse, urllib.request, uuid
from pathlib import Path

HIER = Path(__file__).resolve().parent
REPO = HIER.parents[1]
PROJEKTE = Path(os.environ.get("DRUCKSTART_PROJEKTE", REPO / "projects"))
DATEN = PROJEKTE / "_druckstart"          # Protokoll und Einstellungen, lokal und nicht im Git
PROTOKOLL = DATEN / "protokoll.json"


def adresse():
    """Drucker-IP aus config/drucker/kobra-s1/drucker.yaml (printer.host), Moonraker von Rinkhals auf Port 7125"""
    m = re.search(r"^  host:[ \t]*([\w.-]+)", (REPO / "config/drucker/kobra-s1/drucker.yaml").read_text(encoding="utf-8"), re.M)
    return f"http://{m[1]}:7125" if m else "http://kobra-s1-host-fehlt.invalid"


DRUCKER = os.environ.get("DRUCKSTART_DRUCKER") or adresse()
netz = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Halt(Exception):
    pass


def hole(pfad, daten=None, kopf=None, methode=None, frist=15):
    a = urllib.request.Request(DRUCKER + pfad, data=daten, headers=kopf or {}, method=methode)
    with netz.open(a, timeout=frist) as r:
        return json.load(r)["result"]


def status():
    """Nur mmu und print_stats. Nie motion_report abfragen, das kann den Drucker abstürzen lassen."""
    return hole("/printer/objects/query?mmu&print_stats")["status"]


def lies(pfad):
    text = pfad.read_text(encoding="utf-8", errors="replace")
    def wert(muster):
        m = re.search(muster, text, re.M)
        return m[1].strip() if m else None
    mm = wert(r"^; (?:total )?filament used \[mm\]\s*=\s*([\d.]+)")
    werkzeuge = sorted({int(t) for t in re.findall(r"^T([0-3])\b", text, re.M)})
    im_namen = re.search(r"slot([1-4])", pfad.name, re.I)
    return dict(pfad=pfad, name=pfad.name, s1=bool(re.search(r"^(?:G9111\b|; --- Schnellstart: Anfang)", text, re.M)),
                schnell="; --- Schnellstart: Anfang" in text, bett=float(wert(r"^(?:G9111 bedTemp=|M140 S)(\d+(?:\.\d+)?)") or 0), text=text,
                zeit=wert(r"^; estimated printing time \(normal mode\)\s*=\s*(.+)"), meter=float(mm) / 1000 if mm else None,
                material=(wert(r"^; filament_type\s*=\s*([^;\s]+)") or "unbekannt").upper(),
                schicht=wert(r"^; layer_height\s*=\s*([\d.]+)"), startlinie="Startlinie: Anfang" in text,
                werkzeuge=werkzeuge, slot=int(im_namen[1]) if im_namen else None)


def protokoll():
    try:
        return json.loads(PROTOKOLL.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def merke(eintrag):
    alle = [e for e in protokoll() if e["id"] != eintrag["id"]] + [eintrag]
    DATEN.mkdir(parents=True, exist_ok=True)
    PROTOKOLL.write_text(json.dumps(alle, ensure_ascii=False, indent=1), encoding="utf-8")


def kandidaten():
    weg = {"history", "ueberholt", "slice", "_druckstart"}
    alle = [p for p in PROJEKTE.glob("*/**/*.gcode") if not weg & set(p.relative_to(PROJEKTE).parts[:-1])]
    aus, namen = [], set()
    for p in sorted(alle, key=lambda p: -p.stat().st_mtime):
        if p.name not in namen:
            namen.add(p.name); aus.append(p)
    return aus


def waehle():
    alle = kandidaten()[:9]
    if not alle:
        raise Halt("Keine Druckdatei gefunden.")
    gestartet = {e["datei"]: e["zeit"] for e in protokoll()}
    print("\nNeuste Druckdateien:")
    for i, p in enumerate(alle, 1):
        wann = datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%d.%m. %H:%M")
        print(f"  {i}  {p.name}   ({wann}{', schon gestartet ' + gestartet[p.name] if p.name in gestartet else ''})")
    e = input("\nWelche? Enter = 1, q = abbrechen: ").strip().lower() or "1"
    if not e.isdigit() or not 1 <= int(e) <= len(alle):
        raise Halt("Abgebrochen, nichts gestartet.")
    return alle[int(e) - 1]


def pruefe_datei(d):
    if not d["s1"]:
        raise Halt("Das ist keine Druckdatei für den Kobra S1.")
    if d["material"] == "PETG" and not d["startlinie"]:
        raise Halt("PETG-Datei ohne Startlinie und Düsenreinigung. Sie muss zuerst nachbearbeitet werden.")
    if len(d["werkzeuge"]) > 1:
        raise Halt("Mehrfarbige Datei. Dieser Startknopf kann nur einfarbig.")


def pruefe_drucker(d, ziel):
    try:
        s = status()
    except OSError as f:
        raise Halt(f"Drucker nicht erreichbar ({type(f).__name__}). Eingeschaltet und im gleichen WLAN?")
    zustand = s["print_stats"].get("state")
    if zustand not in ("standby", "complete", "cancelled"):
        raise Halt(f"Der Drucker ist nicht frei (Status: {zustand}).")
    gate = s.get("mmu", {}).get("gate")
    if gate is None or gate < 0:
        if d["werkzeuge"]:
            return 0                 # nichts geladen, die Datei lädt ihren Slot selbst
        raise Halt("Es ist kein Slot geladen, und die Datei lädt ihn nicht selbst.")
    if not d["werkzeuge"] and gate + 1 != ziel:
        raise Halt(f"Geladen ist Slot {gate + 1}, die Datei braucht Slot {ziel}. Sie wechselt die Spule nicht selbst.")
    return gate + 1


def nachfuellen(text, mm):
    """Nach dem Reinigen fehlen vorn mm Filament. Zwei zusätzliche Striche (Y8, Y6) an der Startlinie schieben sie nach, also erst nach dem Antasten."""
    m = re.search(r"; --- Startlinie: Anfang ---.*?^M109 S\d+.*?^G1 E1\.5 F1800[^\n]*\n", text, re.M | re.S)
    if not m or "Startlinie: Ende" in m[0] or not re.search(r"^G1 Y2 F12000\nG1 X20 F12000\n", m[0], re.M) or not re.search(r"^M83\b", text[:m.start()], re.M):
        raise Halt(f"Das Filament ist noch {mm / 10:g} cm zurückgezogen, und diese Datei hat keine passende Startlinie zum Nachschieben. Zuerst bei \"Düse reinigen\" wieder vorschieben.")
    if "vom Reinigen nachfuellen" in text: raise Halt("Diese Datei schiebt schon selbst nach. Bitte die normale Fassung nehmen.")
    erste = re.split(r"^;LAYER_CHANGE", text[m.end():], maxsplit=2, flags=re.M)[1]
    x = y = 999.0
    for z in re.findall(r"^G[1-3] [^;\n]*", erste, re.M):
        w = dict((a, float(b)) for a, b in re.findall(r"([XYE])(-?\d*\.?\d+)", z)); x0, y0, x, y = x, y, w.get("X", x), w.get("Y", y)
        if w.get("E", 0) > 0 and min(y0, y) < 10 and min(x0, x) < 122 and max(x0, x) > 18:
            raise Halt("Vorne ist kein Platz zum Nachschieben, das Teil liegt zu nah an der Startlinie. Zuerst bei \"Düse reinigen\" wieder vorschieben.")
    f = round(min(20, 500 / mm) * 60); e = f"{mm / 2:g}"
    return text[:m.end()] + f"; {mm:g} mm vom Reinigen nachfuellen\nG1 Y8 F12000\nG1 X120 E{e} F{f}\nG1 Y6 F{f}\nG1 X20 E{e} F{f}\nG1 Y2 F12000\n" + text[m.end():]


def bett_schon_warm(inhalt, bett):
    """Schnellstart: M190 wartet auch, bis ein überschwingendes Bett wieder abkühlt. Nach dem Vorheizen auf 70 stand es bei 72 bis 73 °C, das
    kostete rund 1:45 min (30.12.2026). Ist das Bett schon warm, darum nur das Ziel setzen."""
    try: ist = hole("/printer/objects/query?heater_bed=temperature")["status"]["heater_bed"]["temperature"]
    except (OSError, KeyError): return inhalt
    warten = f"\nM190 S{bett:g}\n".encode()
    if not bett - 1 <= ist <= bett + 10 or inhalt.count(warten) != 1: return inhalt
    return inhalt.replace(warten, f"\nM140 S{bett:g} ; Bett ist schon warm, nicht warten\n".encode())


def hochladen(d):
    grenze = uuid.uuid4().hex
    inhalt = d.get("inhalt") or d["pfad"].read_bytes()
    if d.get("schnell"): inhalt = bett_schon_warm(inhalt, d["bett"])
    k = (f'--{grenze}\r\nContent-Disposition: form-data; name="root"\r\n\r\ngcodes\r\n--{grenze}\r\n'
         f'Content-Disposition: form-data; name="file"; filename="{d["name"]}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
    a = urllib.request.Request(DRUCKER + "/server/files/upload", data=k + inhalt + f"\r\n--{grenze}--\r\n".encode(),
                               headers={"Content-Type": f"multipart/form-data; boundary={grenze}"})
    with netz.open(a, timeout=120) as r:
        r.read()
    # Der Drucker ergänzt eigene Kommentarzeilen (MmuAcePatcher), darum die Befehle vergleichen statt der Grösse
    befehle = lambda b: [z.strip() for z in b.splitlines() if z.strip() and not z.lstrip().startswith(b";")]
    with netz.open(DRUCKER + "/server/files/gcodes/" + urllib.parse.quote(d["name"]), timeout=60) as r:
        angekommen = r.read()
    if befehle(angekommen) != befehle(inhalt):
        raise Halt("Die Datei ist nicht vollständig auf dem Drucker angekommen. Nichts gestartet.")


def hoehe_bereit():
    """Nur für Dateien mit Schnellstart: Bettmessung geladen? Höhenversatz vom letzten Druck auf 0, die Höhe steht in der Datei."""
    frage = "/printer/objects/query?bed_mesh=profile_name&gcode_move=homing_origin"
    if hole(frage)["status"]["bed_mesh"].get("profile_name") != "default":
        raise Halt("Die gespeicherte Bettmessung ist nicht geladen. Bitte die normale Fassung der Datei nehmen.")
    hole("/printer/gcode/script?script=" + urllib.parse.quote("SET_GCODE_OFFSET Z=0"), daten=b"", methode="POST")
    if abs(hole(frage)["status"]["gcode_move"]["homing_origin"][2]) > 0.001:
        raise Halt("Der Höhenversatz liess sich nicht auf 0 setzen. Bitte die normale Fassung der Datei nehmen.")


def starte(d, sha):
    """Genau ein Versuch. Bei unklarer Antwort nur nachsehen, nie wiederholen."""
    if d.get("schnell"): hoehe_bereit()
    e = dict(id=uuid.uuid4().hex, datei=d["name"], sha=sha, zeit=datetime.datetime.now().strftime("%d.%m. %H:%M:%S"), ergebnis="Versuch läuft")
    merke(e)
    klar = True
    try:
        hole("/printer/print/start?filename=" + urllib.parse.quote(d["name"]), daten=b"", methode="POST", frist=30)
    except Exception as f:
        klar = False
        print(f"Keine klare Antwort vom Drucker ({type(f).__name__}). Ich starte NICHT nochmals, sondern sehe nur nach.")
    laeuft = False
    for _ in range(10):
        time.sleep(float(os.environ.get("DRUCKSTART_WARTEN", 1.5)))
        try:
            p = status()["print_stats"]
        except Exception:
            continue
        if p.get("state") == "printing" and str(p.get("filename", "")).split("/")[-1] == d["name"]:
            laeuft = True
            break
    e["ergebnis"] = "läuft" if laeuft else "unklar"
    merke(e)
    if laeuft:
        print(f"\nGESTARTET um {e['zeit'][-8:]}: {d['name']}\nBitte die erste Schicht kurz anschauen.")
        return 0
    print("\nUNKLAR, ob der Druck läuft. Bitte am Drucker nachsehen und nicht einfach nochmals starten."
          if klar or not laeuft else "")
    return 2


def main():
    a = argparse.ArgumentParser(); a.add_argument("--datei"); a.add_argument("--sha"); a.add_argument("--bett-frei", action="store_true"); a.add_argument("--nivellieren", action="store_true", help="vorher Bett neu messen"); a = a.parse_args()
    if a.bett_frei and not (a.datei and a.sha and len(a.sha) >= 8):
        raise Halt("--bett-frei nur zusammen mit --datei und mindestens 8 Zeichen --sha.")
    if a.datei:
        treffer = [p for p in kandidaten() if p.name == Path(a.datei).name]
        if not treffer:
            raise Halt(f"Datei nicht gefunden: {a.datei}")
        pfad = treffer[0]
    else:
        pfad = waehle()
    d = lies(pfad); pruefe_datei(d)
    sha = hashlib.sha256(pfad.read_bytes()).hexdigest()
    if a.sha and not sha.startswith(a.sha.lower()):
        raise Halt("Die Prüfsumme stimmt nicht. Das ist nicht die freigegebene Datei.")
    ziel = d["werkzeuge"][0] + 1 if d["werkzeuge"] else d["slot"]
    if ziel is None:
        if a.bett_frei:
            raise Halt("In der Datei steht kein Slot.")
        e = input("In der Datei steht kein Slot. Welcher soll es sein (1 bis 4)? ").strip()
        if e not in "1234" or not e:
            raise Halt("Abgebrochen, nichts gestartet.")
        ziel = int(e)
    geladen = pruefe_drucker(d, ziel)
    meter = f"{d['meter']:.2f} m" if d["meter"] else "unbekannt"
    print(f"\n  Datei         {d['name']}\n  Druckzeit     {d['zeit'] or 'unbekannt'}, dazu rund {7 if d['schnell'] else 10} Minuten Start und Reinigen\n"
          f"  Filament      {meter} {d['material']}\n  Schichthöhe   {d['schicht'] or '?'} mm\n"
          f"  Slot          {ziel} (geladen: {geladen or 'keiner'}){'  Die Datei lädt ihn selbst' if geladen != ziel else ''}\n"
          "  Danach        Filament bleibt geladen (Standby)")
    if not a.bett_frei:
        if input('\nIst das Bett leer? Zum Drucken "bett frei" eintippen: ').strip().lower() != "bett frei":
            raise Halt("Abgebrochen, nichts gestartet.")
    if a.nivellieren:
        sys.modules.setdefault("druck_start", sys.modules[__name__])          # damit nivellieren dasselbe Halt wirft
        import nivellieren
        print(f"\nBettmessung: Unterschied {nivellieren.messen(d['bett']):.2f} mm, gespeichert und geprüft.")
    print("\nLade hoch ...")
    hochladen(d)
    pruefe_drucker(d, ziel)          # kurz vor dem Start nochmals, falls inzwischen etwas läuft
    return starte(d, sha)


if __name__ == "__main__":
    try:
        code = main()
    except Halt as f:
        print(f"\nSTOPP: {f}"); code = 1
    except (KeyboardInterrupt, EOFError):
        print("\nAbgebrochen."); code = 1
    except Exception as f:
        print(f"\nSTOPP, unerwarteter Fehler: {type(f).__name__}: {f}\nVor einem neuen Versuch am Drucker nachsehen, ob er schon läuft."); code = 1
    sys.exit(code)

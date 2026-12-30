"""Vorheizen für den nächsten Druck: Bett auf Drucktemperatur, Düse auf 140 °C (da läuft noch nichts aus). Bewegt nichts.
Der Drucker schaltet die Düse nicht selbst ab, darum schaltet dieses Programm nach der Frist beides aus, wenn kein Druck kam."""
import os, threading, time
import druck_start as ds
from reinigen import FREI, gcode, wach

DUESE, BETT_MAX, MINUTEN = 140, 85, 10
TAKT = float(os.environ.get("DRUCKSTART_VORHEIZEN_TAKT", 3))


class Vorheizen(threading.Thread):
    """melden(stufe, text): stufe = läuft, fertig, fehler. beschaeftigt(): True, solange gerade ein Druckstart läuft"""
    def __init__(self, bett, melden, beschaeftigt=lambda: False, minuten=MINUTEN):
        super().__init__(daemon=True)
        if not 0 < bett <= BETT_MAX: raise ds.Halt(f"Betttemperatur {bett} °C ist nicht erlaubt.")
        self.bett, self.melden, self.beschaeftigt, self.frist = round(bett), melden, beschaeftigt, minuten * 60
        self.schluss = threading.Event(); self.geheizt = False

    def lies(self):
        s = ds.hole("/printer/objects/query?print_stats&extruder=temperature,target&heater_bed=temperature,target")["status"]
        return s["print_stats"].get("state"), s["extruder"], s["heater_bed"]

    def run(self):
        wach(True); ergebnis = None
        try:
            if self.lies()[0] not in FREI: raise ds.Halt("Der Drucker ist nicht frei.")
            self.geheizt = True; gcode(f"M140 S{self.bett}\nM104 S{DUESE}")
            ende, fehler = time.time() + self.frist, 0
            while not self.schluss.is_set():
                try: zustand, d, b = self.lies(); fehler = 0
                except OSError:
                    fehler += 1
                    if fehler >= 5: raise
                    self.schluss.wait(TAKT); continue
                if zustand not in FREI:
                    self.geheizt = False; ergebnis = ("fertig", ""); break          # der Druck hat übernommen, nichts mehr anfassen
                if time.time() > ende and not self.beschaeftigt(): ergebnis = ("fertig", "Kein Druck gestartet, Heizung wieder aus."); break
                rest = max(0, ende - time.time())
                bereit = b["temperature"] >= self.bett - 2 and d["temperature"] >= DUESE - 5
                self.melden("läuft", f"{'Vorgeheizt' if bereit else 'Heizt vor'}: Bett {b['temperature']:.0f} von {self.bett} °C, Düse {d['temperature']:.0f} von {DUESE} °C.\nSchaltet in {int(rest // 60)}:{int(rest % 60):02d} min von selbst ab.")
                self.schluss.wait(TAKT)
            ergebnis = ergebnis or ("fertig", "Heizung wieder aus.")
        except ds.Halt as f: ergebnis = ("fehler", str(f))
        except Exception as f: ergebnis = ("fehler", f"Vorheizen: keine klare Antwort vom Drucker ({type(f).__name__}).")
        if not self.aus(): ergebnis = ("fehler", "ACHTUNG: Die Heizung konnte nicht ausgeschaltet werden. Bitte am Drucker ausschalten!")
        wach(False); self.melden(*ergebnis)

    def aus(self):
        """True: nichts zu tun oder sicher aus"""
        if not self.geheizt: return True
        for _ in range(5):
            try:
                zustand, d, b = self.lies()
                if zustand not in FREI: return True          # inzwischen druckt er
                if not d.get("target") and not b.get("target"): return True
                gcode("M104 S0\nM140 S0", 20)
            except Exception: pass
            time.sleep(min(TAKT, 1))
        return False

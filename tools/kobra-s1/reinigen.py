"""Düse von Hand reinigen: Kopf nach vorne, heizen, Filament zurückziehen, warten, bis der Nutzer fertig ist.
Der Drucker hat keine eigene Abschaltung (kein idle_timeout, 29.12.2026), darum schaltet dieses Programm die Düse nach einer Frist aus."""
import json, os, sys, threading, time, urllib.parse
from pathlib import Path
import tkinter as tk
import druck_start as ds

EINST = ds.DATEN / "einstellungen.json"
TEMP = {"PLA": 200, "PETG": 230, "ABS": 245, "ASA": 245, "TPU": 215}
TMIN, TMAX, CMAX, MMAX = 170, 260, 5.0, 15          # unter 170 °C bewegt die Firmware kein Filament
VORNE, Z_FREI = (125, 15), 100                      # nicht nach X261, dort ist das Messer
TAKT = float(os.environ.get("DRUCKSTART_REINIGEN_TAKT", 1))
FREI = ("standby", "complete", "cancelled")


def einstellungen():
    try: return json.loads(EINST.read_text(encoding="utf-8"))
    except (OSError, ValueError): return {}


def merke(material, **werte):
    e = einstellungen(); e.setdefault("reinigen", {})[material] = werte
    EINST.write_text(json.dumps(e, ensure_ascii=False, indent=1), encoding="utf-8")


def zurueck():
    """Wie weit das Filament seit dem letzten Druck zurückgezogen ist: mm, slot, sicher"""
    z = einstellungen().get("zurueck") or {}
    return float(z.get("mm", 0)), z.get("slot"), z.get("sicher", True)


def setze_zurueck(mm, slot=None, sicher=True):
    e = einstellungen(); e["zurueck"] = dict(mm=round(mm, 1), slot=slot, sicher=sicher)
    neu = EINST.with_suffix(".neu"); neu.write_text(json.dumps(e, ensure_ascii=False, indent=1), encoding="utf-8"); os.replace(neu, EINST)


def gcode(text, frist=60):
    ds.hole("/printer/gcode/script?script=" + urllib.parse.quote(text), daten=b"", methode="POST", frist=frist)


def wach(an):
    """Der PC darf nicht einschlafen, solange die Düse heiss ist"""
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if an else 0x80000000)


def geladen():
    m = ds.status().get("mmu", {}); g = m.get("gate"); liste = m.get("gate_material") or []
    if g is None or g < 0: return None, "unbekannt"
    return g + 1, str(liste[g] if g < len(liste) else "").upper() or "unbekannt"


class Ablauf(threading.Thread):
    """melden(stufe, text): stufe = läuft, bereit, fertig, fehler"""
    def __init__(self, temp, cm, minuten, vor, melden, slot=None):
        super().__init__(daemon=True)
        self.temp, self.mm, self.frist, self.vor, self.melden = temp, round(cm * 10, 1), minuten * 60, vor, melden
        self.schluss, self.abbruch = threading.Event(), threading.Event()
        self.geheizt = False; self.slot = slot

    def lies(self):
        s = ds.hole("/printer/objects/query?print_stats&extruder=temperature,target&toolhead=homed_axes")["status"]
        if s["print_stats"].get("state") not in FREI:
            self.geheizt = False                     # es druckt jemand: Heizung und Filament nicht mehr anfassen
            raise ds.Halt("Am Drucker läuft inzwischen ein Druck. Ich fasse nichts mehr an.")
        return s["extruder"]["temperature"], s["extruder"].get("target", 0), s["toolhead"].get("homed_axes", "")

    def halt(self):
        if self.abbruch.is_set(): raise ds.Halt("Abgebrochen.")

    def warte(self, fertig, text, frist):
        ende = time.time() + frist
        while True:
            self.halt(); t = self.lies()[0]
            if fertig(t): return
            if time.time() > ende: raise ds.Halt(f"Die Düse steht nach {round(frist / 60)} min bei {t:.0f} °C. Abgebrochen.")
            self.melden("läuft", text.format(t=t)); time.sleep(TAKT)

    def run(self):
        wach(True); ergebnis = None
        try:
            self.lies()
            self.warte(lambda t: t < 150, "Düse ist noch heiss ({t:.0f} °C). Ich warte auf 150 °C, bevor sie das Bett antastet.", 420)
            self.melden("läuft", "Der Drucker sucht seine Nullpunkte …"); self.halt(); gcode("G28", 180)
            if not set("xyz") <= set(self.lies()[2]): raise ds.Halt("Der Drucker hat seine Nullpunkte nicht gefunden.")
            self.melden("läuft", "Bett fährt nach unten, Kopf nach vorne …"); self.halt()
            gcode(f"G90\nG1 Z{Z_FREI} F600\nG1 X{VORNE[0]} Y{VORNE[1]} F6000\nM400", 60)
            self.halt(); self.geheizt = True; gcode(f"M104 S{self.temp}")
            self.warte(lambda t: t >= self.temp - 3, f"Düse heizt: {{t:.0f}} von {self.temp} °C", 300)
            schon = zurueck()[0]; mehr = round(self.mm - schon, 1)       # die Eingabe gilt insgesamt, darum nie doppelt
            if mehr > 0:
                self.melden("läuft", f"Filament wird {mehr / 10:g} cm zurückgezogen …"); self.halt()
                setze_zurueck(self.mm, self.slot, False); gcode(f"M83\nG1 E-{mehr:g} F300\nM400", 60); setze_zurueck(self.mm, self.slot)
            ende = time.time() + self.frist
            while not self.schluss.is_set() and not self.abbruch.is_set() and time.time() < ende:
                t = self.lies()[0]; rest = max(0, ende - time.time())
                self.melden("bereit", f"Jetzt reinigen. Vorsicht, die Düse ist {t:.0f} °C heiss.\nSchaltet in {int(rest // 60)}:{int(rest % 60):02d} min von selbst ab.")
                self.schluss.wait(TAKT)
            zeit = not self.schluss.is_set() and not self.abbruch.is_set()
            ist = zurueck()[0]
            if ist and self.vor:
                self.lies(); self.melden("läuft", "Filament wird wieder vorgeschoben …"); setze_zurueck(ist, self.slot, False)
                gcode(f"M83\nG1 E{ist:g} F300\nM400", 60); setze_zurueck(0)
            ergebnis = ("fertig", "Zeit abgelaufen, die Düse kühlt ab." if zeit else "Fertig, die Düse kühlt ab.")
        except ds.Halt as f: ergebnis = ("fehler", str(f))
        except Exception as f: ergebnis = ("fehler", f"Keine klare Antwort vom Drucker ({type(f).__name__}).")
        aus = self.aus()
        if aus is False: ergebnis = ("fehler", ergebnis[1] + "\nACHTUNG: Die Düse konnte nicht ausgeschaltet werden. Bitte sofort am Drucker ausschalten!")
        else:
            mm, _, sicher = zurueck()
            if mm: ergebnis = (ergebnis[0], ergebnis[1] + (f"\nDas Filament ist {mm / 10:g} cm zurückgezogen. Der nächste Druck aus diesem Fenster schiebt es an der Startlinie nach." if sicher
                                                         else "\nUnklar, wie weit das Filament zurückgezogen ist. Bitte bei \"Jetzt schon zurückgezogen\" prüfen."))
        wach(False); self.melden(*ergebnis)

    def aus(self):
        """None: nichts zu tun, True: Heizung sicher aus, False: nicht bestätigt"""
        if not self.geheizt: return None
        for _ in range(5):
            try:
                self.lies(); gcode("M104 S0", 20)
                if not self.lies()[1]: gcode("M84", 20); return True
            except ds.Halt: return None
            except Exception: pass
            time.sleep(TAKT)
        try: return not self.lies()[1]
        except Exception: return False


class Dialog:
    """melden läuft über die Warteschlange q des Hauptfensters: ("reinigen", stufe, text)"""
    def __init__(self, haupt, farben, schrift, f):
        self.h = haupt; G, F, L, T, M, B, GR, RO, GE = self.farben = farben; p = lambda n: round(n * f); self.ablauf = None
        w = self.w = tk.Toplevel(haupt.r, bg=G); w.title("Düse reinigen"); w.resizable(False, False); w.transient(haupt.r)
        w.protocol("WM_DELETE_WINDOW", self.zu)
        try: slot, mat = geladen()
        except Exception: slot, mat = None, "unbekannt"
        self.mat, self.slot = mat, slot; schon = zurueck()[0] / 10; alt = einstellungen().get("reinigen", {}).get(mat, {})
        k = tk.Frame(w, bg=G); k.pack(padx=p(18), pady=p(16), fill="both")
        tk.Label(k, text=f"Slot {slot} geladen, {mat}" if slot else "Kein Filament geladen", bg=G, fg=T, font=(schrift, 12, "bold"), anchor="w").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, p(8)))
        self.felder = {}
        for i, (name, text, wert, von, bis, schritt, einheit) in enumerate((
                ("temp", "Temperatur", alt.get("temp", TEMP.get(mat, 210)), TMIN, TMAX, 5, "°C"),
                ("schon", "Jetzt schon zurückgezogen", schon if slot else 0, 0, CMAX if slot else 0, .5, "cm"),
                ("cm", "Zurückziehen, insgesamt", alt.get("cm", 2.0) if slot else 0, 0, CMAX if slot else 0, .5, "cm"),
                ("minuten", "Von selbst abschalten nach", alt.get("minuten", 5), 1, MMAX, 1, "min")), 1):
            v = tk.StringVar(w, f"{wert:g}"); tk.Label(k, text=text, bg=G, fg=T, font=(schrift, 10), anchor="w").grid(row=i, column=0, sticky="w", pady=p(4), padx=(0, p(14)))
            s = tk.Spinbox(k, from_=von, to=bis, increment=schritt, textvariable=v, width=6, format="%.1f" if name in ("cm", "schon") else "%.0f", font=(schrift, 11), bg=F, fg=T, buttonbackground=L, insertbackground=T,
                           disabledbackground=F, disabledforeground=M, relief="flat", justify="right"); s.grid(row=i, column=1)
            tk.Label(k, text=einheit, bg=G, fg=M, font=(schrift, 10)).grid(row=i, column=2, sticky="w", padx=p(6)); self.felder[name] = (v, s, von, bis, text)
        self.vor = tk.BooleanVar(w, alt.get("vor", False)); self.frei = tk.BooleanVar(w, False); hk = dict(bg=G, fg=T, activebackground=G, activeforeground=T, selectcolor=F, font=(schrift, 10), anchor="w", bd=0, highlightthickness=0)
        self.c1 = tk.Checkbutton(k, text="Danach wieder gleich weit vorschieben", variable=self.vor, **hk); self.c1.grid(row=5, column=0, columnspan=3, sticky="w", pady=(p(8), p(2)))
        self.c2 = tk.Checkbutton(k, text="Das Bett ist frei (die Düse tastet es an)", variable=self.frei, command=self.stand, **hk); self.c2.grid(row=6, column=0, columnspan=3, sticky="w", pady=p(2))
        kn = dict(bd=0, relief="flat", highlightthickness=0, disabledforeground=M, pady=p(7), font=(schrift, 11, "bold"))
        self.k1 = tk.Button(k, text="Nach vorne fahren und heizen", command=self.start, **kn); self.k1.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(p(10), p(6)))
        self.k2 = tk.Button(k, text="Schliessen", command=self.zu, bg=L, fg=T, activebackground=L, activeforeground=T, **kn); self.k2.grid(row=8, column=0, columnspan=3, sticky="ew")
        self.m = tk.Label(k, text="", bg=G, fg=M, font=(schrift, 10), anchor="nw", justify="left", height=5, wraplength=p(340)); self.m.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(p(10), 0))
        self.stufe = "aus"; self.stand(); w.update_idletasks()
        w.geometry(f"+{haupt.r.winfo_x() + p(60)}+{haupt.r.winfo_y() + p(60)}"); w.lift(); w.focus_force()

    laeuft = property(lambda self: self.ablauf is not None)

    def stand(self):
        G, F, L, T, M, B, GR, RO, GE = self.farben; lauf = self.laeuft
        for v, s, *_ in self.felder.values(): s.config(state="disabled" if lauf else "normal")
        for c in (self.c1, self.c2): c.config(state="disabled" if lauf else "normal")
        if self.stufe == "bereit": self.k1.config(text="Manuelle Reinigung fertig", state="normal", bg=GR, fg="white", activebackground=GR, activeforeground="white", command=self.fertig)
        else:
            an = not lauf and self.frei.get()
            self.k1.config(text="Bitte warten …" if lauf else "Nach vorne fahren und heizen", state="normal" if an else "disabled", bg=B if an else L, fg="white" if an else M, activebackground=B, activeforeground="white", command=self.start)
        self.k2.config(text="Abbrechen und ausschalten" if lauf else "Schliessen")

    def start(self):
        RO = self.farben[7]; w = {}
        if self.laeuft or not self.frei.get(): return
        for name, (v, s, von, bis, text) in self.felder.items():
            try: x = float(v.get().replace(",", "."))
            except ValueError: x = None
            if x is None or not von <= x <= bis: self.m.config(text=f"{text}: bitte eine Zahl von {von:g} bis {bis:g}.", fg=RO); return
            w[name] = x
        st = self.h.stand
        if self.h.arbeitet or not st or st.get("state") not in FREI: self.m.config(text="Der Drucker ist nicht frei oder nicht erreichbar.", fg=RO); return
        schon = w.pop("schon") * 10
        try:
            if schon != zurueck()[0] or not zurueck()[2]: setze_zurueck(schon, self.slot)
        except OSError as f: self.m.config(text=f"Einstellungen lassen sich nicht speichern ({type(f).__name__}).", fg=RO); return
        if self.mat != "unbekannt":
            try: merke(self.mat, vor=self.vor.get(), **w)
            except OSError: pass
        self.frei.set(False); self.h.arbeitet = True; self.h.knopf_stand()
        self.ablauf = Ablauf(round(w["temp"]), w["cm"], w["minuten"], self.vor.get(), lambda *a: self.h.q.put(("reinigen", *a)), self.slot); self.stufe = "läuft"; self.stand(); self.ablauf.start()

    def fertig(self):
        self.stufe = "läuft"; self.ablauf.schluss.set(); self.stand()

    def meldung(self, stufe, text):
        G, F, L, T, M, B, GR, RO, GE = self.farben
        if stufe == "bereit" and (self.ablauf.schluss.is_set() or self.ablauf.abbruch.is_set()): return
        neu = stufe != self.stufe; self.stufe = stufe; self.m.config(text=text, fg={"läuft": M, "bereit": GE, "fertig": GR, "fehler": RO}[stufe])
        if stufe in ("fertig", "fehler"): self.ablauf = None; self.felder["schon"][0].set(f"{zurueck()[0] / 10:g}"); self.h.arbeitet = False; self.h.knopf_stand()
        if neu:
            self.stand()
            if stufe in ("bereit", "fehler"): self.w.deiconify(); self.w.lift()

    def zu(self):
        if self.laeuft:
            self.ablauf.abbruch.set(); self.ablauf.schluss.set(); self.stufe = "läuft"; self.stand(); self.m.config(text="Wird abgebrochen, die Düse wird ausgeschaltet …"); return
        self.w.destroy(); self.h.dialog = None

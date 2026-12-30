"""Fenster "Druck starten" für den Kobra S1 mit Symbol neben der Uhr. Prüfen und Starten macht druck_start.py.
Schliessen versteckt nur das Fenster, beenden über Rechtsklick auf das Symbol."""
import datetime, hashlib, json, os, queue, socket, subprocess, sys, threading, time, traceback
from pathlib import Path

HIER = Path(__file__).resolve().parent
sys.path.insert(0, str(HIER))
import druck_start as ds
import nivellieren, reinigen, vorheizen
import tkinter as tk
from tkinter import ttk

WIN = sys.platform == "win32"
TOR = int(os.environ.get("DRUCKSTART_TOR", 47653))
G, F, L, T, M, B, GR, RO, GE = "#1b1f24", "#252b32", "#323a43", "#eef2f5", "#9aa7b3", "#3b8ee0", "#3fb27f", "#e0645c", "#e0a33e"
SCHRIFT = "Segoe UI" if WIN else "Inter"
AUTO = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart(setzen=None):
    if not WIN:
        return False
    import winreg as r
    with r.OpenKey(r.HKEY_CURRENT_USER, AUTO, 0, r.KEY_READ | r.KEY_WRITE) as s:
        if setzen is True:
            r.SetValueEx(s, "KobraS1DruckStarten", 0, r.REG_SZ, f'"{Path(sys.executable).with_name("pythonw.exe")}" "{Path(__file__).resolve()}" --versteckt')
        elif setzen is False:
            try: r.DeleteValue(s, "KobraS1DruckStarten")
            except FileNotFoundError: pass
        try: r.QueryValueEx(s, "KobraS1DruckStarten"); return True
        except FileNotFoundError: return False


def minuten(text):
    import re
    if not text: return None
    e = {"d": 1440, "h": 60, "m": 1, "s": 1 / 60}
    return sum(int(z) * e[x] for z, x in re.findall(r"(\d+)\s*([dhms])", text))


def dauer(m):
    if m is None: return "Zeit unbekannt"
    m = max(1, round(m)); return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


class Fenster:
    def __init__(self, versteckt):
        self.q, self.dateien, self.wahl, self.stand, self.arbeitet, self.speicher = queue.Queue(), [], None, None, False, {}
        self.lief, self.meldung_bis, self.liest, self.merk = None, 0, False, None
        r = self.r = tk.Tk(); r.withdraw(); r.title("Druck starten"); r.configure(bg=G)
        self.f = f = max(1.0, r.winfo_fpixels("1i") / 96); p = lambda n: round(n * f)
        r.geometry(f"{p(560)}x{p(640)}"); r.minsize(p(480), p(560))
        if WIN: r.iconbitmap(default=str(HIER / "symbol-frei.ico"))
        st = ttk.Style(r); st.theme_use("clam")
        st.configure("L.Treeview", background=F, fieldbackground=F, foreground=T, borderwidth=0, rowheight=p(44), font=(SCHRIFT, 10))
        st.layout("L.Treeview", [("Treeview.treearea", {"sticky": "nswe"})]); st.map("L.Treeview", background=[("selected", "#2f4a66")], foreground=[("selected", T)])
        st.configure("Vertical.TScrollbar", background=L, troughcolor=F, bordercolor=F, arrowcolor=M, lightcolor=L, darkcolor=L)
        kopf = tk.Frame(r, bg=F); kopf.pack(fill="x", padx=p(16), pady=(p(16), p(10)))
        self.punkt = tk.Canvas(kopf, width=p(14), height=p(14), bg=F, highlightthickness=0); self.punkt.pack(side="left", padx=(p(14), p(10)), pady=p(14))
        self.kreis = self.punkt.create_oval(1, 1, p(13), p(13), fill=M, outline="")
        tx = tk.Frame(kopf, bg=F); tx.pack(side="left", fill="x", expand=True, pady=p(9))
        self.t1 = tk.Label(tx, text="Kobra S1", bg=F, fg=T, font=(SCHRIFT, 12, "bold"), anchor="w"); self.t1.pack(fill="x")
        self.t2 = tk.Label(tx, text="Verbinde …", bg=F, fg=M, font=(SCHRIFT, 10), anchor="w", justify="left", wraplength=p(230)); self.t2.pack(fill="x")
        self.dialog = self.heizt = None
        self.putz = tk.Button(kopf, text="Düse reinigen", command=self.reinige, font=(SCHRIFT, 10), bd=0, relief="flat", highlightthickness=0, bg=L, fg=T, activebackground="#3d4753", activeforeground=T, disabledforeground=M, padx=p(12), pady=p(6))
        self.putz.pack(side="right", padx=p(12), before=tx)
        self.warm = tk.Button(kopf, text="Vorheizen", command=self.heize, font=(SCHRIFT, 10), bd=0, relief="flat", highlightthickness=0, bg=L, fg=T, activebackground="#3d4753", activeforeground=T, disabledforeground=M, padx=p(12), pady=p(6))
        self.warm.pack(side="right", before=tx)
        unten = tk.Frame(r, bg=G); unten.pack(side="bottom", fill="x", padx=p(16), pady=(p(8), p(14)))
        tk.Label(r, text="Druckdateien, neuste zuerst", bg=G, fg=M, font=(SCHRIFT, 9), anchor="w").pack(fill="x", padx=p(18))
        mitte = tk.Frame(r, bg=F); mitte.pack(fill="both", expand=True, padx=p(16), pady=(p(4), 0))
        self.liste = ttk.Treeview(mitte, show="tree", selectmode="browse", style="L.Treeview"); sb = ttk.Scrollbar(mitte, command=self.liste.yview)
        self.liste.configure(yscrollcommand=sb.set); sb.pack(side="right", fill="y"); self.liste.pack(fill="both", expand=True); self.liste.column("#0", width=p(500))
        self.liste.tag_configure("alt", foreground=M); self.liste.bind("<<TreeviewSelect>>", self.gewaehlt)
        self.d = tk.Label(unten, bg=G, fg=T, font=(SCHRIFT, 10), anchor="nw", justify="left", height=5, wraplength=p(520)); self.d.pack(fill="x")
        self.frei = tk.BooleanVar(r); self.haken = tk.Checkbutton(unten, text="Das Bett ist frei", variable=self.frei, command=self.knopf_stand, bg=G, fg=T, activebackground=G,
            activeforeground=T, selectcolor=F, font=(SCHRIFT, 11), anchor="w", bd=0, highlightthickness=0); self.haken.pack(fill="x", pady=(p(4), 0))
        self.neu_messen = tk.BooleanVar(r); self.messhaken = tk.Checkbutton(unten, text="Vorher Bett neu messen (rund 7 min, Düse muss sauber sein)", variable=self.neu_messen,
            bg=G, fg=T, activebackground=G, activeforeground=T, selectcolor=F, font=(SCHRIFT, 10), anchor="w", bd=0, highlightthickness=0); self.messhaken.pack(fill="x", pady=(0, p(6)))
        self.knopf = tk.Button(unten, text="Drucken", command=self.drucken, font=(SCHRIFT, 13, "bold"), bd=0, highlightthickness=0, relief="flat", bg=L, fg=M, disabledforeground=M,
            activebackground="#54a0ea", activeforeground="white", pady=p(8)); self.knopf.pack(fill="x")
        self.m = tk.Label(unten, bg=G, fg=M, font=(SCHRIFT, 10), anchor="nw", justify="left", height=2, wraplength=p(520)); self.m.pack(fill="x", pady=(p(8), 0))
        r.protocol("WM_DELETE_WINDOW", self.verstecke); r.bind("<Escape>", lambda e: self.verstecke())
        self.symbol = None
        if WIN:
            from taskleiste import Symbol
            self.symbol = Symbol({n: HIER / f"symbol-{n}.ico" for n in ("aus", "frei", "druckt")}, self.q.put, self.menue)
            self.symbol.start(); self.symbol.bereit.wait(5)
            if not self.symbol.ok: self.notiz("Symbol neben der Uhr ging nicht: " + self.symbol.fehler, RO); versteckt = False
        self.lade(); threading.Thread(target=self.beobachte, daemon=True).start()
        if not versteckt or not self.symbol: self.zeige()
        r.after(100, self.takt); r.after(20000, self.auffrischen)

    # Fenster
    def zeige(self):
        r = self.r
        if not getattr(self, "platziert", False):
            r.update_idletasks(); b, h = round(560 * self.f), round(640 * self.f)
            r.geometry(f"{b}x{h}+{r.winfo_screenwidth() - b - round(24 * self.f)}+{max(0, r.winfo_screenheight() - h - round(100 * self.f))}"); self.platziert = True
        self.lade(); r.deiconify(); r.lift(); r.attributes("-topmost", True); r.after(200, lambda: r.attributes("-topmost", False)); r.focus_force()

    def verstecke(self):
        if self.symbol and self.symbol.ok: self.r.withdraw()
        else: self.beenden()

    def beenden(self):
        if self.arbeitet:
            putzt = self.dialog and self.dialog.laeuft
            self.zeige(); self.notiz("Zuerst die Reinigung beenden, die Düse ist noch heiss." if putzt else "Ein Start läuft gerade, bitte noch kurz warten.", GE); return
        if self.heizt: self.zeige(); self.heizt.schluss.set(); self.notiz("Die Heizung wird noch ausgeschaltet, danach nochmals beenden.", GE); return
        if self.symbol: self.symbol.ende()
        self.r.destroy()

    def menue(self):
        try: a = autostart()
        except OSError: a = False
        return [("auf", "Druck starten öffnen", False), ("auto", "Mit Windows starten", a), None, ("ende", "Beenden", False)]

    # Dateien
    def auffrischen(self):
        if not self.arbeitet: self.lade()
        self.r.after(20000, self.auffrischen)

    def lade(self):
        try: neu = ds.kandidaten()[:25]
        except OSError: neu = []
        stand = [(p, p.stat().st_mtime) for p in neu]
        gestartet = {e["sha"]: e["zeit"][:12] for e in ds.protokoll()}; namen = {e["datei"] for e in ds.protokoll()}      # der Inhalt zählt, nicht der Name
        fehlt = [x for x in stand if x not in self.speicher]
        if fehlt and not self.liest:                    # grosse Dateien brauchen Sekunden, darum in eigenem Prozess lesen
            self.liest = True; threading.Thread(target=self.lies_dateien, args=(fehlt,), daemon=True).start()
        jetzt = (stand, gestartet, len(fehlt), self.liest)
        if jetzt == getattr(self, "letzter", None): return
        self.letzter = jetzt; alt = self.wahl["name"] if self.wahl else self.merk; self.dateien = []
        self.liste.delete(*self.liste.get_children())
        for p, zeit in stand:
            if (p, zeit) not in self.speicher: continue
            if not self.speicher[p, zeit]["s1"]: continue          # nur Dateien für den Kobra S1
            d = dict(self.speicher[p, zeit], mtime=zeit); d["gestartet"] = gestartet.get(d["sha"]); d["neu"] = p.name in namen and not d["gestartet"]; i = len(self.dateien); self.dateien.append(d)
            wann = datetime.datetime.fromtimestamp(zeit).strftime("%d.%m. %H:%M")
            zusatz = f"schon gestartet {d['gestartet']}" if d["gestartet"] else dauer(minuten(d["zeit"])) if d["zeit"] else ""
            if d["neu"]: zusatz += "   neue Fassung, Name schon benutzt"
            self.liste.insert("", "end", iid=str(i), text=f" {p.stem}\n {wann}   {d['sha'][:4].upper()}   {zusatz}", tags=("alt",) if d["gestartet"] else ())
        # Wird die gewählte Datei gerade neu gelesen, keine andere wählen, sondern auf sie warten
        ziel = next((i for i, d in enumerate(self.dateien) if d["name"] == alt), None if self.liest and alt else 0) if self.dateien else None
        self.merk = alt if ziel is None else None
        if ziel is not None: self.liste.selection_set(str(ziel)); self.liste.see(str(ziel))
        else: self.wahl = None; self.frei.set(False); self.d.config(text="Dateien werden gelesen …" if self.liest else "Keine Druckdatei gefunden."); self.knopf_stand()

    def lies_dateien(self, fehlt):
        # Ein Thread allein reicht nicht: die Suche in grossen Dateien hält das ganze Fenster an
        try:
            with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--lies", *(str(p) for p, _ in fehlt)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=0x08000000 if WIN else 0) as lauf:
                for zeile in lauf.stdout:
                    i, d = json.loads(zeile); d["pfad"] = fehlt[i][0]
                    self.q.put(("gelesen", fehlt[i], d))
        except (OSError, ValueError): pass
        self.q.put(("gelesen", None, None))

    def gewaehlt(self, _=None):
        s = self.liste.selection()
        if not s: return
        d = self.dateien[int(s[0])]
        if not self.wahl or d["name"] != self.wahl["name"] or d["sha"] != self.wahl["sha"]: self.frei.set(False)
        self.merk = None
        self.wahl = d
        z = d["ziel"] = d["werkzeuge"][0] + 1 if d["werkzeuge"] else d["slot"]
        meter = f"{d['meter']:.2f} m" if d["meter"] else "Meter unbekannt"
        self.d.config(text=f"{d['name']}\n{dauer(minuten(d['zeit']))} Druck, dazu rund {7 if d['schnell'] else 10} min Start und Reinigen\n{meter} {d['material']} aus Slot {z or '?'}, Schichthöhe {d['schicht'] or '?'} mm\nDanach bleibt das Filament geladen (Standby)\nKennung {d['sha'][:4].upper()}, gespeichert {datetime.datetime.fromtimestamp(d['mtime']).strftime('%d.%m. um %H:%M')}")
        self.knopf_stand()

    def reinige(self):
        if self.dialog: self.dialog.w.deiconify(); self.dialog.w.lift(); return
        if self.heizt: self.notiz("Zuerst das Vorheizen ausschalten.", GE); return
        if not self.arbeitet: self.dialog = reinigen.Dialog(self, (G, F, L, T, M, B, GR, RO, GE), SCHRIFT, self.f)

    def heize(self):
        """Bett und Düse für die gewählte Datei vorwärmen, oder wieder ausschalten"""
        if self.heizt: self.heizt.schluss.set(); self.warm.config(state="disabled"); return
        if self.warm_grund(): return
        try: self.heizt = vorheizen.Vorheizen(self.wahl["bett"], lambda *a: self.q.put(("vorheizen", *a)), lambda: self.arbeitet)
        except ds.Halt as f: self.notiz(str(f), RO); return
        self.heizt.start(); self.knopf_stand()

    def warm_grund(self):
        s = self.stand
        return self.arbeitet or (self.dialog and self.dialog.laeuft) or not self.wahl or not self.wahl.get("bett") or not s or s.get("state") not in reinigen.FREI

    def grund(self):
        """Warum gerade nicht gedruckt werden kann, sonst None"""
        d = self.wahl
        if self.dialog and self.dialog.laeuft: return "Die Düse wird gerade gereinigt."
        if self.arbeitet: return "Start läuft …"
        if not reinigen.zurueck()[2]: return "Unklar, wie weit das Filament zurückgezogen ist. Bitte \"Düse reinigen\" öffnen und prüfen."
        if not d: return "Keine Datei gewählt."
        try: ds.pruefe_datei(dict(d))
        except ds.Halt as f: return str(f)
        if not d["ziel"]: return "Im Dateinamen steht kein Slot (z. B. slot1)."
        s = self.stand
        if not s or "fehler" in s: return "Der Drucker ist nicht erreichbar."
        if s["state"] not in ("standby", "complete", "cancelled"): return "Der Drucker ist nicht frei."
        if not d["werkzeuge"] and s["slot"] is None: return "Es ist kein Slot geladen, und die Datei lädt ihn nicht selbst."
        if not d["werkzeuge"] and s["slot"] != d["ziel"]: return f"Geladen ist Slot {s['slot']}, die Datei braucht Slot {d['ziel']}."
        return None

    def knopf_stand(self):
        g = self.grund(); an = not g and self.frei.get(); schon = self.wahl and self.wahl["gestartet"]
        self.knopf.config(state="normal" if an else "disabled", bg=(GE if schon else B) if an else L, fg="white" if an else M, text="Wird gestartet …" if self.arbeitet and not (self.dialog and self.dialog.laeuft) else "Nochmals drucken" if schon else "Drucken")
        self.haken.config(state="disabled" if self.arbeitet else "normal"); self.messhaken.config(state="disabled" if self.arbeitet else "normal")
        aus = self.heizt.schluss.is_set() or self.arbeitet if self.heizt else self.warm_grund()
        self.warm.config(text="Heizung aus" if self.heizt else "Vorheizen", state="disabled" if aus else "normal")
        if time.time() > self.meldung_bis:
            mm = reinigen.zurueck()[0]
            hinweis = "" if an else "Zum Drucken zuerst bestätigen, dass das Bett frei ist."
            if schon and not g: hinweis = f"Achtung: Genau diese Datei wurde schon gestartet ({schon}).\n{hinweis}"
            if mm and not g: hinweis = f"Filament ist {mm / 10:g} cm zurückgezogen, wird an der Startlinie nachgeschoben.\n{hinweis}"
            self.m.config(text=g or hinweis, fg=GE if g or schon else M)

    def notiz(self, text, farbe, sekunden=60):
        self.meldung_bis = time.time() + sekunden; self.m.config(text=text, fg=farbe)

    # Drucken: genau ein Versuch je Klick, danach muss "Bett ist frei" neu bestätigt werden
    def drucken(self):
        if self.grund() or not self.frei.get(): return
        if self.neu_messen.get() and self.heizt: self.notiz("Zuerst das Vorheizen ausschalten.", GE); return
        self.arbeitet = True; self.frei.set(False); self.notiz("Prüfe und lade hoch …", M, 2400); self.knopf_stand()
        threading.Thread(target=self.starte, args=(dict(self.wahl, nivellieren=self.neu_messen.get()),), daemon=True).start()
        self.neu_messen.set(False)

    def starte(self, d):
        try:
            if d["pfad"].stat().st_mtime != d["mtime"]: raise ds.Halt("Die Datei hat sich gerade geändert. Bitte neu auswählen.")
            sha = hashlib.sha256(d["pfad"].read_bytes()).hexdigest()
            if sha != d["sha"]: raise ds.Halt("Die Kennung stimmt nicht mehr. Bitte neu auswählen.")
            mm, slot, _ = reinigen.zurueck(); geladen = ds.pruefe_drucker(d, d["ziel"])
            if d.get("nivellieren"): nivellieren.messen(d["bett"], lambda text: self.q.put(("messen", text)))
            if mm and geladen: d["inhalt"] = ds.nachfuellen(d["pfad"].read_bytes().decode("utf-8"), mm).encode("utf-8")
            ds.hochladen(d); ds.pruefe_drucker(d, d["ziel"])
            ok = ds.starte(d, sha) == 0
            if mm: reinigen.setze_zurueck(0 if ok else mm, slot, ok)
            erg = (f"Gestartet: {d['name']}\nBitte die erste Schicht kurz anschauen.", GR) if ok else ("Unklar, ob der Druck läuft. Bitte am Drucker nachsehen und nicht einfach nochmals starten.", RO)
        except ds.Halt as f: erg = (f"Nicht gestartet: {f}", RO)
        except Exception as f: erg = (f"Fehler ({type(f).__name__}). Bitte am Drucker nachsehen, ob er schon läuft.", RO)
        self.q.put(("fertig", erg))

    # Drucker alle 5 Sekunden lesen, nur mmu und print_stats
    def beobachte(self):
        while True:
            try:
                s = ds.status(); p, g = s["print_stats"], s.get("mmu", {}).get("gate")
                n = dict(state=p.get("state"), datei=str(p.get("filename") or "").split("/")[-1], seit=p.get("total_duration"), slot=g + 1 if g is not None and g >= 0 else None, entladen=g is not None and g < 0)
            except Exception as f: n = dict(fehler=type(f).__name__)
            self.q.put(("stand", n)); time.sleep(float(os.environ.get("DRUCKSTART_TAKT", 5)))

    def neuer_stand(self, n):
        self.stand = n
        if "fehler" not in n and not self.arbeitet:      # Druck von anderswo oder Filament entladen: der Rückzug zählt nicht mehr
            mm, slot, _ = reinigen.zurueck()
            if mm and (n["state"] == "printing" or n["entladen"] or (slot and n["slot"] and slot != n["slot"])): reinigen.setze_zurueck(0)
        if "fehler" in n: bild, farbe, a, b = "aus", M, "Drucker nicht erreichbar", "Ausgeschaltet oder nicht im gleichen WLAN"
        else:
            slot = f"Slot {n['slot']} geladen" if n["slot"] else "Kein Slot geladen"; name = Path(n["datei"]).stem
            if n["state"] in ("printing", "paused"):
                bild, farbe, a = "druckt", B if n["state"] == "printing" else GE, "Druckt" if n["state"] == "printing" else "Pausiert"
                b = f"{name}, {slot}"; d = next((x for x in self.dateien if x["name"] == n["datei"]), None)
                if n["seit"]: b += f"\nläuft seit {dauer(n['seit'] / 60)}"
                if d and d["zeit"] and n["seit"] and n["state"] == "printing":
                    rest = minuten(d["zeit"]) + (7 if d["schnell"] else 10) - n["seit"] / 60
                    if rest > 0: b += f", fertig etwa um {(datetime.datetime.now() + datetime.timedelta(minutes=rest)).strftime('%H:%M')}"
            elif n["state"] in ("standby", "complete", "cancelled"):
                bild, farbe, a, b = "frei", GR, "Bereit", slot + {"complete": f"\nZuletzt fertig: {name}", "cancelled": f"\nZuletzt abgebrochen: {name}"}.get(n["state"], "")
            else: bild, farbe, a, b = "aus", RO, "Störung am Drucker", f"Status: {n['state']}"
            info = None
            if self.lief and n["state"] not in ("printing", "paused"):
                info = ({"complete": "Druck fertig", "cancelled": "Druck abgebrochen"}.get(n["state"], "Druck gestoppt"), self.lief)
            self.lief = name if n["state"] in ("printing", "paused") else None
            if self.symbol: self.symbol.zeige(bild, f"Kobra S1: {a}\n{b}", info)
        if "fehler" in n and self.symbol: self.symbol.zeige(bild, "Kobra S1: " + a)
        self.punkt.itemconfig(self.kreis, fill=farbe); self.t1.config(text=f"Kobra S1: {a}"); self.t2.config(text=b); self.knopf_stand()

    def takt(self):
        try:
            while True:
                n = self.q.get_nowait()
                if n == "klick": self.verstecke() if self.r.state() == "normal" and self.r.focus_displayof() else self.zeige()
                elif n == "auf": self.zeige()
                elif n == "auto":
                    try: autostart(not autostart())
                    except OSError as f: self.zeige(); self.notiz(f"Autostart ging nicht ({type(f).__name__}).", RO)
                elif n == "ende": self.beenden(); return
                elif n[0] == "reinigen":
                    if self.dialog: self.dialog.meldung(*n[1:])
                elif n[0] == "vorheizen":
                    if n[1] != "läuft": self.heizt = None
                    fremd = time.time() < self.meldung_bis and self.m.cget("text") != getattr(self, "warm_text", None)      # andere Meldungen stehen lassen
                    if n[2] and not self.arbeitet and (n[1] == "fehler" or not fremd):
                        self.warm_text = n[2]; self.notiz(n[2], {"läuft": GE, "fertig": M, "fehler": RO}[n[1]], 600 if n[1] == "fehler" else 8)
                    self.knopf_stand()
                elif n[0] == "messen": self.notiz(n[1], GE, 2400)
                elif n[0] == "stand": self.neuer_stand(n[1])
                elif n[0] == "gelesen":
                    if n[1]: self.speicher[n[1]] = n[2]
                    else: self.liest = False
                    if not self.arbeitet: self.lade()
                elif n[0] == "fertig":
                    self.arbeitet = False; self.lade(); self.notiz(*n[1]); self.knopf_stand()
        except queue.Empty: pass
        except tk.TclError: return
        self.r.after(100, self.takt)


def lies_ausgabe(pfade):
    """Hilfsprozess: eine JSON-Zeile je Datei, beendet sich danach selbst"""
    for i, p in enumerate(pfade):
        try: d = ds.lies(Path(p)); d.pop("text"); d["pfad"] = p; d["sha"] = hashlib.sha256(Path(p).read_bytes()).hexdigest()
        except OSError: continue
        print(json.dumps([i, d]), flush=True)


def main():
    if "--lies" in sys.argv: return lies_ausgabe(sys.argv[sys.argv.index("--lies") + 1:])
    versteckt = "--versteckt" in sys.argv
    tor = socket.socket()
    try: tor.bind(("127.0.0.1", TOR))
    except OSError:                                     # läuft schon: nur das Fenster zeigen
        if not versteckt:
            try: socket.create_connection(("127.0.0.1", TOR), 2).close()
            except OSError: pass
        return
    tor.listen()
    if WIN:
        import ctypes
        try: ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception: pass
        try: ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SliceThePrompt.DruckStarten")
        except Exception: pass
    f = Fenster(versteckt)
    def horche():
        while True:
            tor.accept()[0].close(); f.q.put("auf")
    threading.Thread(target=horche, daemon=True).start()
    if "--test" in sys.argv: return f
    f.r.mainloop()


if __name__ == "__main__":
    try: main()
    except Exception:
        ds.DATEN.mkdir(parents=True, exist_ok=True); (ds.DATEN / "fehler.txt").write_text(traceback.format_exc(), encoding="utf-8"); raise

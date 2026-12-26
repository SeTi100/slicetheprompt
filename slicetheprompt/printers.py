"""Status und Spulen des gewählten Druckers: Hi über Moonraker, Kobra S1 über den LAN-Modus."""

from __future__ import annotations

from .anycubic import KobraLan
from . import spulen
from .config import STANDARD_DRUCKER, default_printer, list_printers, load_config, printer_id
from .moonraker import Moonraker


def status(drucker: str | None = None) -> dict:
    name = printer_id(drucker or default_printer())
    return Moonraker().status() if name == STANDARD_DRUCKER else KobraLan(drucker=name).status()


def control(action: str, drucker: str | None = None) -> dict:
    """Laufenden Druck steuern: pause | resume | cancel."""
    name = printer_id(drucker or default_printer())
    if name == STANDARD_DRUCKER:
        getattr(Moonraker(), action)()
    else:
        KobraLan(drucker=name).steuern(action)
    return {"ok": True, "action": action, "drucker": name}


def spools(drucker: str | None = None) -> dict:
    name = printer_id(drucker or default_printer())
    st = Moonraker().cfs() if name == STANDARD_DRUCKER else KobraLan(drucker=name).ace()
    spulen.ergaenzen(name, st["slots"])
    return st


def uebersicht(drucker: str | None = None) -> dict:
    """Status und Spulen zusammen, für die Anzeige im Studio (rein lesend)."""
    name = printer_id(drucker or default_printer())
    if name == STANDARD_DRUCKER:
        m = Moonraker(timeout=1.5)
        st, sp = m.status(), m.cfs()
    else:
        st, sp = KobraLan(drucker=name).uebersicht()
    spulen.ergaenzen(name, sp["slots"])
    return {"status": st, "spulen": sp}


def details(drucker: str | None = None) -> dict:
    """Zusatzwerte: beim Hi alles aus Moonraker, beim Kobra S1 was der LAN-Modus hergibt."""
    name = printer_id(drucker or default_printer())
    if name == STANDARD_DRUCKER:
        return Moonraker(timeout=2.0).details()
    return kobra_details(uebersicht(name))


def kobra_details(u: dict) -> dict:
    st, sp = u["status"], u["spulen"]
    sensoren = []
    if st.get("chamber_c") is not None:
        sensoren.append({"name": "Kammer", "c": st["chamber_c"], "target": None})
    if sp.get("box_temp_c") is not None:
        sensoren.append({"name": "ACE", "c": sp["box_temp_c"], "target": None, "humidity_pct": sp.get("humidity_pct")})
    return {"sensors": sensoren, "firmware": st.get("firmware"), "file": st.get("file")}


def printer_names() -> dict[str, str]:
    """{Kennung: Anzeigename} aller eingerichteten Drucker."""
    return {n: load_config(n)["printer"].get("name") or n for n in list_printers()}

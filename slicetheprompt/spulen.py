"""Restfilament selbst mitrechnen, wo der Drucker keinen brauchbaren Wert meldet (ACE ohne RFID-Spule).

Der Nutzer wiegt die Spule einmal und trägt die Gramm Filament im Studio ein; beim Druckstart zieht slicetheprompt
den Verbrauch aus dem G-Code ab. Der Eintrag gilt nur, solange Material und Farbe des Platzes gleich bleiben.
Gespeichert wird lokal in config/spulen.yaml (nicht im Git).
"""

from __future__ import annotations

import datetime as dt
import threading

from .config import CONFIG_DIR, _read_yaml, write_yaml

SPULEN_YAML = CONFIG_DIR / "spulen.yaml"
_LOCK = threading.Lock()


def _speichern(daten: dict) -> None:
    write_yaml(SPULEN_YAML, daten, "Restfilament je Drucker und Platz in Gramm (vom Studio geschrieben, nur lokal)")


def _gleich(eintrag: dict, spule: dict) -> bool:
    return all((eintrag.get(k) or "").upper() == (spule.get(k) or "").upper() for k in ("type", "color"))


def ergaenzen(drucker: str, slots: list[dict]) -> list[dict]:
    """`remain_g` in die geladenen Plätze eintragen, für die ein passender Wert erfasst ist."""
    erfasst = _read_yaml(SPULEN_YAML).get(drucker) or {}
    for s in slots:
        e = erfasst.get(s["slot"])
        if s.get("loaded") and e and _gleich(e, s):
            s["remain_g"], s["remain_stand"] = e["gramm"], e.get("stand")
    return slots


def setzen(drucker: str, spule: dict, gramm: float | None) -> None:
    """Restmenge der Spule auf einem Platz festhalten; None löscht den Eintrag."""
    if gramm is not None and not 0 <= gramm <= 10000:
        raise ValueError("Restmenge muss zwischen 0 und 10000 g liegen")
    with _LOCK:
        daten = _read_yaml(SPULEN_YAML)
        plaetze = daten.setdefault(drucker, {})
        if gramm is None:
            plaetze.pop(spule["slot"], None)
        else:
            plaetze[spule["slot"]] = {"type": spule.get("type"), "color": spule.get("color"),
                                      "gramm": round(gramm), "stand": f"{dt.datetime.now():%Y-%m-%d %H:%M}"}
        _speichern(daten)


def abziehen(drucker: str, slots: list[dict], info: dict) -> None:
    """Verbrauch eines gestarteten Drucks abbuchen. slots: {slot, tool, type, color}, info: slicer.gcode_info()."""
    je_werkzeug = info.get("filament_g_per_tool")
    plaetze = {s["slot"]: s for s in slots if s.get("slot")}
    with _LOCK:
        daten = _read_yaml(SPULEN_YAML)
        geaendert = False
        for slot, s in plaetze.items():
            if je_werkzeug:
                g = je_werkzeug[s["tool"]] if s["tool"] < len(je_werkzeug) else 0
            else:
                g = (info.get("filament_g") or 0) if len(plaetze) == 1 else 0
            e = (daten.get(drucker) or {}).get(slot)
            if g and e and _gleich(e, s):
                e["gramm"] = max(0, round(e["gramm"] - g))
                geaendert = True
        if geaendert:
            _speichern(daten)

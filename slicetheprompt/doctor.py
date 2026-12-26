"""Zustandsprüfung: Drucker, CFS, Slicer, Python – für den Chat (MCP-Werkzeug doctor) und die CLI."""

from __future__ import annotations

import platform
import sys

from .config import ROOT, STANDARD_DRUCKER, default_printer, list_printers, load_config


def run_doctor(fix: bool = True) -> dict:
    from .slicer import _slicer_ok
    out: dict = {"ok": True, "root": str(ROOT), "python": sys.version.split()[0],
                 "system": f"{platform.system()} {platform.release()}"}
    drucker = default_printer()
    cfg = load_config(drucker)
    p = cfg.get("printer", {})
    out["printer"] = {"host": p.get("host"), "model": p.get("name")}
    if drucker == STANDARD_DRUCKER:
        out["printer"]["port"] = p.get("port", 7125)

    # Drucker
    try:
        if drucker == STANDARD_DRUCKER:
            from .moonraker import Moonraker
            m = Moonraker()
            info = m.info()
            st = m.status()
            cfs = m.cfs()
            out["printer"].update({"moonraker": info.get("api_version_string"), "klipper": info.get("klippy_state")})
        else:
            from .printers import uebersicht
            u = uebersicht(drucker)
            st, cfs = u["status"], u["spulen"]
            out["printer"]["firmware"] = st.get("firmware")
        out["printer"].update({
            "reachable": True, "state": st.get("state"),
            "cfs": [f"{s['slot']}=T{s['tool']} {s['type']} {s['color_name']} "
                    + (f"{s['remain_pct']} %" if s["remain_pct"] is not None else "Rest unbekannt")
                    for s in cfs.get("slots", []) if s["loaded"]] or "kein CFS / leer",
        })
    except Exception as exc:
        out["ok"] = False
        out["printer"].update({"reachable": False, "error": str(exc),
                               "hint": ("IP in config/printer.yaml prüfen; " if drucker == STANDARD_DRUCKER else
                                        f"LAN-Modus an? IP in config/drucker/{drucker}/drucker.yaml prüfen; ") + "Drucker eingeschaltet und im selben Netz?"})

    # Slicer (richtet sich bei Bedarf selbst ein)
    try:
        from .slicer import slicer_cfg
        s = slicer_cfg(auto=fix, drucker=drucker)
        if not _slicer_ok(s):
            raise RuntimeError("nicht eingerichtet")
        out["slicer"] = {"ok": True, "exe": s.get("exe"), "machine": s.get("machine"),
                         "process": s.get("process"), "filament": s.get("filament"),
                         "catalog": len(s.get("catalog") or {})}
    except Exception as exc:
        out["ok"] = False
        out["slicer"] = {"ok": False, "error": str(exc),
                         "hint": f"OrcaSlicer installieren, dann 'uv run slicetheprompt setup --drucker {drucker}'"
                         if drucker != STANDARD_DRUCKER else
                         "Creality Print installieren ('winget install -e --id Creality.CrealityPrint' "
                                 "oder setup.ps1) bzw. Pfad mit 'uv run slicetheprompt setup --exe …' angeben"}

    # Weitere Drucker: nur Auskunft, ohne Einfluss auf `ok` (eingerichtet wird beim ersten Slicen)
    for name in list_printers():
        if name == drucker:
            continue
        s = load_config(name)["slicer"]
        out.setdefault("weitere_drucker", {})[name] = (
            {"slicer": "eingerichtet", "exe": s.get("exe")} if s and _slicer_ok(s) else
            {"slicer": "noch nicht eingerichtet", "hint": f"uv run slicetheprompt setup --drucker {name}"})

    # CAD
    try:
        import build123d  # noqa: F401
        out["cad"] = {"ok": True, "build123d": getattr(build123d, "__version__", "?")}
    except Exception as exc:
        out["ok"] = False
        out["cad"] = {"ok": False, "error": str(exc), "hint": "uv sync ausführen"}
    return out

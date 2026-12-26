"""Konfiguration: config/printer.yaml (von Hand), config/calibration.yaml und config/slicer.yaml (generiert).

Diese drei Dateien gehören zum Standarddrucker (Creality Hi). Weitere Drucker liegen unter
config/drucker/<name>/ (drucker.yaml, kalibrierung.yaml); welcher gilt, steht je Projekt in
spec.yaml → drucker. Welcher Drucker auf diesem Rechner voreingestellt ist, steht in config/lokal.yaml
(nicht im Git, vom Studio geschrieben); ohne diese Datei ist es der Creality Hi.
"""

from __future__ import annotations

import copy
from pathlib import Path
import threading
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "config"
PROJECTS_DIR = ROOT / "projects"
STATE_DIR = ROOT / ".slicetheprompt"

PRINTER_YAML = CONFIG_DIR / "printer.yaml"
CALIBRATION_YAML = CONFIG_DIR / "calibration.yaml"
SLICER_YAML = CONFIG_DIR / "slicer.yaml"
DRUCKER_DIR = CONFIG_DIR / "drucker"
STANDARD_DRUCKER = "hi"                 # gehört zu printer.yaml; Voreinstellung ohne config/lokal.yaml
LOKAL_YAML = CONFIG_DIR / "lokal.yaml"

_YAML_CACHE_LOCK = threading.Lock()
_YAML_CACHE: dict[str, tuple[int, int, dict]] = {}


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        st = path.stat()
        key = str(path.resolve())
        with _YAML_CACHE_LOCK:
            hit = _YAML_CACHE.get(key)
            if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                return copy.deepcopy(hit[2])
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        with _YAML_CACHE_LOCK:
            if len(_YAML_CACHE) > 128:
                _YAML_CACHE.clear()
            _YAML_CACHE[key] = (st.st_mtime_ns, st.st_size, copy.deepcopy(data))
        return data
    except OSError:
        return {}


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def list_printers() -> list[str]:
    """Namen aller eingerichteten Drucker, Standarddrucker zuerst."""
    return [STANDARD_DRUCKER, *sorted(p.parent.name for p in DRUCKER_DIR.glob("*/drucker.yaml"))]


def default_printer() -> str:
    """Voreingestellter Drucker dieses Rechners (config/lokal.yaml → standard_drucker), sonst der Hi."""
    try:
        name = _read_yaml(LOKAL_YAML).get("standard_drucker")
    except (yaml.YAMLError, AttributeError):
        name = None
    return name if name in list_printers() else STANDARD_DRUCKER


def set_default_printer(drucker: str) -> str:
    name = printer_id(drucker)
    write_yaml(LOKAL_YAML, {**_read_yaml(LOKAL_YAML), "standard_drucker": name},
               "Einstellungen nur für diesen Rechner (nicht im Git)")
    return name


def printer_id(drucker: str | None) -> str:
    """Druckername prüfen; leer = Standarddrucker."""
    name = str(drucker or STANDARD_DRUCKER).strip().lower()
    if name not in list_printers():
        raise ValueError(f"Unbekannter Drucker '{drucker}'. Erlaubt: {', '.join(list_printers())}")
    return name


def calibration_yaml(drucker: str | None = None) -> Path:
    name = printer_id(drucker)
    return CALIBRATION_YAML if name == STANDARD_DRUCKER else DRUCKER_DIR / name / "kalibrierung.yaml"


def slicer_yaml(drucker: str | None = None) -> Path:
    name = printer_id(drucker)
    return SLICER_YAML if name == STANDARD_DRUCKER else CONFIG_DIR / "slicer" / name / "slicer.yaml"


def load_config(drucker: str | None = None) -> dict[str, Any]:
    """printer.yaml, überlagert von der Kalibrierung; slicer.yaml unter 'slicer'.
    Bei einem weiteren Drucker zusätzlich überlagert von config/drucker/<name>/drucker.yaml."""
    name = printer_id(drucker)
    cfg = _read_yaml(PRINTER_YAML)
    if name != STANDARD_DRUCKER:
        over = _read_yaml(DRUCKER_DIR / name / "drucker.yaml")
        for k in ("printer", "limits"):        # nie Adresse, Bauraum oder Grenzen des anderen Druckers erben
            cfg.pop(k, None)
        cfg = _deep_merge(cfg, over)
    cal = _read_yaml(calibration_yaml(name))
    if cal.get("materials"):
        cfg = _deep_merge(cfg, {"materials": cal["materials"]})
    cfg["slicer"] = _read_yaml(slicer_yaml(name))
    cfg["drucker"] = name
    return cfg


def project_printer(d: Path) -> str:
    """Drucker eines Projekts aus spec.yaml → drucker (leer oder keine spec.yaml = Standarddrucker)."""
    return printer_id(_read_yaml(d / "spec.yaml").get("drucker"))


def material_cfg(cfg: dict, material: str | None) -> dict:
    mat = (material or cfg.get("default_material", "pla")).lower()
    mats = cfg.get("materials", {})
    if mat not in mats:
        raise ValueError(f"Unbekanntes Material '{mat}'. Erlaubt: {', '.join(mats)}")
    return {"name": mat, **mats[mat]}


def write_yaml(path: Path, data: dict, header: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        if header:
            for line in header.strip().splitlines():
                f.write(f"# {line}\n")
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
    with _YAML_CACHE_LOCK:
        _YAML_CACHE.pop(str(path.resolve()), None)


def project_dir(name_or_path: str) -> Path:
    """Projektname (Ordner unter projects/) oder Pfad."""
    p = Path(name_or_path)
    if p.is_absolute() and p.exists():
        return p
    cand = PROJECTS_DIR / name_or_path
    if cand.exists():
        return cand
    # Teilübereinstimmung, z. B. ohne Datumspräfix
    matches = sorted(d for d in PROJECTS_DIR.glob(f"*{name_or_path}*") if d.is_dir())
    if len(matches) == 1:
        return matches[0]
    # exakter Name ohne Datumspräfix gewinnt (z. B. 'box' vor 'box-schablone')
    exact = [m for m in matches if m.name[11:] == name_or_path or m.name == name_or_path]
    if len(exact) == 1:
        return exact[0]
    if len(matches) > 1:
        raise FileNotFoundError(
            f"Projekt '{name_or_path}' ist mehrdeutig: {', '.join(m.name for m in matches)}"
        )
    raise FileNotFoundError(f"Projekt '{name_or_path}' nicht gefunden unter {PROJECTS_DIR}")

"""Gepackte Profile von OrcaSlicer ab 2.5 (resources/profiles/<Hersteller>.opc) lesen.

OrcaSlicer 2.5 liefert die Hersteller-Profile nicht mehr als JSON, sondern als Binärdatei „ZCRO“ (Version 2):
  Kopf (24 Byte), Hersteller, Version, Schlüsselliste, Typ je Schlüssel, Liste der Aufzählungswerte, Profile.
Ein Profil: Name, Pfad („process/….json“), Anzahl Werte, dann je Wert Schlüssel-Nr. (u16) + Wert nach Typ,
danach Elternprofil, eingebundene Profile, Beschreibung, instantiation, setting_id, filament_id, alte Namen.
Gespeichert ist nur, was im Profil selbst steht; geerbte Werte (z. B. `filament_type` bei PETG) holt `preset`
aus den Elternprofilen.
"""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path

MAGIC, VERSION = b"ZCRO", 2
VECTOR = 0x4000
FLOAT, INT, STRING, PERCENT, FLOAT_OR_PERCENT, POINT, POINT3, BOOL, ENUM = range(1, 10)
KINDS = ("machine", "process", "filament")


def _num(v: float) -> str:
    if math.isnan(v):          # im Filamentprofil: „vom Drucker übernehmen“
        return "nil"
    return f"{v:.10g}"


class OpcFile:
    def __init__(self, path: str | Path):
        self.b = Path(path).read_bytes()
        magic, version = struct.unpack_from("<4sI", self.b, 0)
        if magic != MAGIC or version != VERSION:
            raise ValueError(f"{path}: unbekanntes Profilformat {magic!r} Version {version}")
        self.vendor, o = self._str(24)
        self.version, o = self._str(o)
        n, o = self._unpack("<Q", o)
        self.keys = []
        for _ in range(n):
            k, o = self._str(o)
            self.keys.append(k)
        nt, o = self._unpack("<Q", o)
        if nt != n:
            raise ValueError(f"{path}: {n} Schlüssel, aber {nt} Typen")
        self.types = struct.unpack_from(f"<{n}H", self.b, o)
        o += 2 * n
        ne, o = self._unpack("<Q", o)
        self.enums = []
        for _ in range(ne):
            e, o = self._str(o)
            self.enums.append(e)

    def _unpack(self, fmt: str, o: int):
        return struct.unpack_from(fmt, self.b, o)[0], o + struct.calcsize(fmt)

    def _str(self, o: int) -> tuple[str, int]:
        n, o = self._unpack("<Q", o)
        if n > len(self.b) - o:
            raise ValueError(f"Ungültige Textlänge {n} bei Byte {o - 8}")
        return self.b[o:o + n].decode("utf-8"), o + n

    def _value(self, typ: int, o: int):
        if typ == VECTOR | ENUM:       # Anzahl u32, dann Nummern; Nummer 0 = ohne Namen, Rohwert (i32) folgt
            n, o = self._unpack("<I", o)
            out = []
            for _ in range(n):
                i, o = self._unpack("<H", o)
                if i:
                    out.append(self.enums[i])
                    continue
                v, o = self._unpack("<i", o)
                out.append("nil" if v == 0x7FFFFFFF else str(v))
            return out, o
        if typ & VECTOR:
            n, o = self._unpack("<Q", o)
            if n > 100_000:
                raise ValueError(f"Ungültige Listenlänge {n} bei Byte {o - 8}")
            out = []
            for _ in range(n):
                v, o = self._value(typ & ~VECTOR, o)
                # OrcaSlicer schreibt Punkte in Listen als „0x250“, einzelne als „0,250“
                out.append(v.replace(",", "x") if typ & ~VECTOR in (POINT, POINT3) else v)
            return out, o
        if typ in (FLOAT, PERCENT):
            v, o = self._unpack("<d", o)
            return _num(v) + ("%" if typ == PERCENT and not math.isnan(v) else ""), o
        if typ == INT:
            v, o = self._unpack("<i", o)
            return "nil" if v == 0x7FFFFFFF else str(v), o
        if typ == STRING:
            return self._str(o)
        if typ == FLOAT_OR_PERCENT:
            v, o = self._unpack("<d", o)
            pct, o = self._unpack("<B", o)
            return _num(v) + ("%" if pct else ""), o
        if typ in (POINT, POINT3):
            k = 2 if typ == POINT else 3
            return ",".join(_num(v) for v in struct.unpack_from(f"<{k}d", self.b, o)), o + 8 * k
        if typ == BOOL:
            v, o = self._unpack("<B", o)
            if v == 0xFF:
                return "nil", o
            if v > 1:
                raise ValueError(f"Ungültiger Ja/Nein-Wert {v} bei Byte {o - 1}")
            return str(v), o
        if typ == ENUM:
            _, o = self._unpack("<i", o)
            i, o = self._unpack("<H", o)
            return self.enums[i], o
        raise ValueError(f"Unbekannter Werttyp {typ:#x} bei Byte {o}")

    def names(self, kind: str) -> list[str]:
        """Alle Profilnamen einer Art (machine | process | filament)."""
        out, pat, i = [], f"{kind}/".encode(), 0
        while (i := self.b.find(pat, i)) >= 0:
            try:
                p, _ = self._str(i - 8)
                if p.endswith(".json"):
                    out.append(Path(p).stem)
            except (ValueError, UnicodeDecodeError, struct.error):
                pass
            i += 1
        return sorted(set(out))

    def preset(self, kind: str, name: str, _depth: int = 0) -> dict:
        """Ein Profil samt geerbter Werte als dict im JSON-Profilformat von OrcaSlicer (Text bzw. Textlisten)."""
        if _depth > 20:
            raise ValueError(f"Profilkette zu tief bei '{name}'")
        own, inherits, includes, filament_id = self._entry(kind, name)
        out: dict = {}
        for parent in [*([inherits] if inherits else []), *includes]:
            out.update(self.preset(kind, parent, _depth + 1))
        out.pop("filament_id", None)
        out.update(own)
        out.update({"type": kind, "name": name, "from": "system", "inherits": "", "instantiation": "true"})
        if filament_id:
            out["filament_id"] = filament_id
        return out

    def _entry(self, kind: str, name: str) -> tuple[dict, str, list[str], str]:
        """Eigene Werte, Elternprofil, eingebundene Profile und filament_id eines Eintrags."""
        if kind not in KINDS:
            raise ValueError(f"Unbekannte Profilart '{kind}'")
        raw = name.encode()
        head = struct.pack("<Q", len(raw)) + raw
        i = -1
        while (i := self.b.find(head, i + 1)) >= 0:
            try:
                path, o = self._str(i + len(head))
            except (ValueError, UnicodeDecodeError):
                continue
            if path.startswith(f"{kind}/") and path.endswith(".json"):
                break
        else:
            raise KeyError(f"Profil '{name}' ({kind}) nicht gefunden")
        n, o = self._unpack("<I", o)
        out = {}
        for _ in range(n):
            k, o = self._unpack("<H", o)
            out[self.keys[k]], o = self._value(self.types[k], o)
        inherits, o = self._str(o)
        k, o = self._unpack("<Q", o)
        if k > 1000:
            raise ValueError(f"Ungültige Listenlänge {k} bei Byte {o - 8}")
        includes = []
        for _ in range(k):
            inc, o = self._str(o)
            includes.append(inc)
        for _ in range(3):                      # description, instantiation, setting_id
            _, o = self._str(o)
        filament_id, o = self._str(o)
        return out, inherits, includes, filament_id

    def dump(self, kind: str, name: str, path: str | Path) -> str:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.preset(kind, name), indent=2, ensure_ascii=False), encoding="utf-8")
        return str(path)

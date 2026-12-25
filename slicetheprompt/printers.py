"""Status und Spulen des gewählten Druckers: Hi über Moonraker, Kobra S1 über den LAN-Modus."""

from __future__ import annotations

from .anycubic import KobraLan
from .config import STANDARD_DRUCKER, printer_id
from .moonraker import Moonraker


def status(drucker: str | None = None) -> dict:
    name = printer_id(drucker)
    return Moonraker().status() if name == STANDARD_DRUCKER else KobraLan(drucker=name).status()


def spools(drucker: str | None = None) -> dict:
    name = printer_id(drucker)
    return Moonraker().cfs() if name == STANDARD_DRUCKER else KobraLan(drucker=name).ace()

"""Anycubic Kobra S1 im LAN-Modus mit Original-Firmware: Status und Spulen lesen, Datei senden, Druck starten.

Ablauf: GET http://<IP>:18910/info → signierter POST an /ctrl liefert (AES-verschlüsselt) die Zugangsdaten
für den MQTT-Broker im Drucker (TLS, Port 9883). Dort werden Abfragen gestellt und Berichte empfangen.

status() und ace() stellen nur Abfragen. Auf den Drucker wirken allein hochladen(), starten() und steuern().
Hochladen und Starten werden nie wiederholt: Ein zweiter Startbefehl während eines Auftrags bringt den Drucker
durcheinander. Zugangsdaten bleiben im Speicher und erscheinen in keiner Ausgabe und keiner Fehlermeldung.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import secrets
import socket
import ssl
import struct
import time
import urllib.parse
import uuid
from pathlib import Path

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .cfs import color_name
from .config import load_config
from .moonraker import PrinterError, PrinterOffline

INFO_PORT, MQTT_PORT = 18910, 9883
_BASIS = "anycubic/anycubicCloud/v1"
# Berichtsart → Aktion; reine Abfragen ohne Wirkung auf den Drucker
_ABFRAGEN = {"info": "query", "multiColorBox": "getInfo", "extfilbox": "reportInfo", "peripherie": "query"}
_BEFEHLE = {"pause": "pause", "resume": "resume", "cancel": "stop"}
_NAME = re.compile(r"[A-Za-z0-9_()+-][A-Za-z0-9 ._()+-]{0,92}\.gcode")
_UPLOAD_FEHLER = {19007: "Dateiname oder Dateityp nicht erlaubt", 19008: "Datei liess sich nicht speichern",
                  19009: "Datei liess sich nicht speichern", 19010: "zu wenig Speicherplatz"}
_START_FEHLER = {10101: "ein Auftrag ist noch aktiv", 10110: "Startbefehl nicht verstanden",
                 10115: "Datei nicht lesbar"}
_MAX_PAKET = 4_000_000


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def _text(s: str) -> bytes:
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def _paket(kopf: int, inhalt: bytes) -> bytes:
    n, laenge = len(inhalt), bytearray()
    while True:
        n, rest = divmod(n, 128)
        laenge.append(rest | (0x80 if n else 0))
        if not n:
            return bytes([kopf]) + bytes(laenge) + inhalt


class _Mqtt:
    """Das Nötigste von MQTT 3.1.1 (QoS 0) über TLS."""

    def __init__(self, host: str, port: int, user: str, password: str, timeout: float):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE       # der Drucker hat ein selbst signiertes Zertifikat
        self.sock = ctx.wrap_socket(socket.create_connection((host, port), timeout=timeout))
        try:
            self.sock.sendall(_paket(0x10, _text("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", 60)
                                     + _text(f"slicetheprompt_{secrets.token_hex(4)}") + _text(user) + _text(password)))
            kopf, inhalt = self._lesen()
            if kopf != 0x20 or len(inhalt) < 2 or inhalt[1] != 0:
                raise PrinterError("Drucker lehnt die Anmeldung ab. Ist der LAN-Modus noch eingeschaltet?")
        except BaseException:
            self.sock.close()
            raise

    def _genau(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            teil = self.sock.recv(n - len(out))
            if not teil:
                raise PrinterOffline("Drucker hat die Verbindung geschlossen")
            out += teil
        return out

    def _lesen(self) -> tuple[int, bytes]:
        kopf = self._genau(1)[0]
        n = 0
        for i in range(4):
            b = self._genau(1)[0]
            n |= (b & 127) << (7 * i)
            if not b & 128:
                break
        else:
            raise PrinterError("Unlesbare Antwort vom Drucker")
        if n > _MAX_PAKET:
            raise PrinterError("Antwort des Druckers ist zu gross")
        return kopf, self._genau(n)

    def abonnieren(self, thema: str) -> None:
        self.sock.sendall(_paket(0x82, struct.pack("!H", 1) + _text(thema) + b"\0"))

    def senden(self, thema: str, nachricht: dict) -> None:
        self.sock.sendall(_paket(0x30, _text(thema) + json.dumps(nachricht, separators=(",", ":")).encode()))

    def berichte(self, bis: float):
        """(Thema, Nachricht) bis zum Zeitpunkt `bis` (time.monotonic)."""
        while (rest := bis - time.monotonic()) > 0:
            self.sock.settimeout(rest)
            try:
                kopf, inhalt = self._lesen()
            except TimeoutError:
                return
            if kopf & 0xF0 != 0x30 or len(inhalt) < 2:
                continue
            n = struct.unpack_from("!H", inhalt)[0]
            o = 2 + n + (2 if kopf & 0x06 else 0)
            try:
                nachricht = json.loads(inhalt[o:])
            except ValueError:
                continue
            if isinstance(nachricht, dict):
                yield inhalt[2:2 + n].decode("utf-8", "replace"), nachricht

    def schliessen(self) -> None:
        try:
            self.sock.sendall(b"\xe0\0")
        except OSError:
            pass
        self.sock.close()


class KobraLan:
    def __init__(self, host: str | None = None, drucker: str = "kobra-s1", timeout: float = 6.0):
        self.host = host or load_config(drucker)["printer"].get("host") or ""
        if not self.host:
            raise PrinterError(f"Keine IP eingetragen: config/drucker/{drucker}/drucker.yaml → printer.host")
        self.timeout = timeout

    # ---- Anmeldung
    def _http(self, method: str, url: str, **kw) -> dict:
        try:
            r = requests.request(method, url, allow_redirects=False, **{"timeout": self.timeout, **kw})
        except requests.RequestException as exc:       # Meldung ohne URL: darin stecken Signatur und Kennung
            raise PrinterOffline(f"Drucker unter {self.host} nicht erreichbar ({type(exc).__name__}). Eingeschaltet, "
                                 "LAN-Modus an, IP richtig?") from None
        if not r.ok:
            raise PrinterError(f"Drucker antwortet mit HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise PrinterError("Unlesbare Antwort vom Drucker")
        return data

    def _zugang(self) -> dict:
        info = self._http("GET", f"http://{self.host}:{INFO_PORT}/info")
        token, ctrl = info.get("token"), info.get("ctrlInfoUrl")
        if not token or not ctrl:
            raise PrinterError("Drucker gibt keinen LAN-Zugang frei. LAN-Modus am Drucker einschalten.")
        if urllib.parse.urlsplit(ctrl).hostname != self.host:
            raise PrinterError("Drucker verweist für die Anmeldung auf eine andere Adresse. Abgebrochen.")
        ts, nonce = str(int(time.time() * 1000)), secrets.token_hex(3)
        antwort = self._http("POST", ctrl, params={
            "ts": ts, "nonce": nonce, "sign": _md5(_md5(token[:16]) + ts + nonce), "did": secrets.token_hex(16).upper()})
        if antwort.get("code") != 200:
            raise PrinterError(f"Anmeldung abgelehnt (Code {antwort.get('code')})")
        try:
            d = Cipher(algorithms.AES(token[16:32].encode()), modes.CBC(antwort["data"]["token"].encode())).decryptor()
            roh = d.update(base64.b64decode(antwort["data"]["info"])) + d.finalize()
            zugang = json.loads(roh[:-roh[-1]])
            return {"user": zugang["username"], "password": zugang["password"], "device": zugang["deviceId"],
                    "model": str(zugang.get("modeId") or zugang["modelId"]),
                    "port": urllib.parse.urlsplit(zugang.get("broker") or "").port or MQTT_PORT}
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise PrinterError("Zugangsdaten des Druckers nicht lesbar (andere Firmware?)") from None

    @contextlib.contextmanager
    def _sitzung(self):
        """Angemeldete Verbindung: liefert (senden(art, aktion, data), berichte(sekunden) → (art, Nachricht))."""
        z = self._zugang()
        try:
            m = _Mqtt(self.host, z["port"], z["user"], z["password"], self.timeout)
            try:
                m.abonnieren(f"{_BASIS}/printer/+/{z['model']}/{z['device']}/#")

                def senden(art: str, aktion: str, data) -> None:
                    m.senden(f"{_BASIS}/web/printer/{z['model']}/{z['device']}/{art}",
                             {"type": art, "action": aktion, "timestamp": int(time.time() * 1000),
                              "msgid": str(uuid.uuid4()), "data": data})

                def berichte(sekunden: float):
                    for thema, n in m.berichte(time.monotonic() + sekunden):
                        teile = thema.split("/")
                        if len(teile) > 1 and teile[-1] == "report":
                            yield teile[-2], n

                yield senden, berichte
            finally:
                m.schliessen()
        except OSError as exc:
            raise PrinterOffline(f"Verbindung zum Drucker unter {self.host} abgebrochen ({type(exc).__name__})") from None

    # ---- Abfragen
    def abfragen(self, *arten: str, warten: float = 5.0, pflicht: tuple[str, ...] | None = None) -> dict[str, dict]:
        """Berichte der genannten Arten ({Art: data}). Arten ohne Antwort fehlen im Ergebnis.
        pflicht: sind diese da, wird nicht länger auf die übrigen gewartet."""
        for a in arten:
            if a not in _ABFRAGEN:
                raise ValueError(f"Unbekannte Abfrage '{a}'")
        out: dict[str, dict] = {}
        with self._sitzung() as (senden, berichte):
            for a in arten:
                senden(a, _ABFRAGEN[a], None)
            for art, n in berichte(warten):
                if art in arten and isinstance(n.get("data"), dict):
                    out[art] = n["data"]
                if set(pflicht or arten) <= set(out):
                    break
        return out

    def status(self) -> dict:
        info = self.abfragen("info").get("info")
        if info is None:
            raise PrinterError("Drucker hat nicht auf die Statusabfrage geantwortet")
        return parse_info(info)

    def uebersicht(self) -> tuple[dict, dict]:
        """(status, ace) mit nur einer Anmeldung. Die externe Spule meldet nicht jede Firmware: nicht darauf warten."""
        r = self.abfragen("extfilbox", "info", "multiColorBox", pflicht=("info", "multiColorBox"))
        if "info" not in r:
            raise PrinterError("Drucker hat nicht auf die Statusabfrage geantwortet")
        return parse_info(r["info"]), parse_ace(r.get("multiColorBox"), r.get("extfilbox"))

    def ace(self) -> dict:
        r = self.abfragen("multiColorBox", "extfilbox")
        return parse_ace(r.get("multiColorBox"), r.get("extfilbox"))


    # ---- Drucken
    def _frei(self) -> None:
        st = self.status()
        if st["busy"]:
            raise PrinterError(f"Drucker ist beschäftigt ({st['state']}). Laden und Vorheizen zählen dazu.")

    def hochladen(self, pfad: str | Path, name: str) -> str:
        """G-Code in den Speicher des Druckers legen, ohne zu drucken. Liefert den gespeicherten Namen."""
        if not _NAME.fullmatch(name):
            raise ValueError(f"Dateiname '{name}' nimmt der Drucker nicht an")
        ziel = self._http("GET", f"http://{self.host}:{INFO_PORT}/info").get("fileUploadurl")
        if not ziel or urllib.parse.urlsplit(ziel).hostname != self.host:
            raise PrinterError("Drucker nennt keine eigene Adresse zum Hochladen. LAN-Modus an?")
        inhalt = Path(pfad).read_bytes()
        antwort = self._http("POST", ziel, timeout=600, headers={"X-File-Length": str(len(inhalt))},
                             files={"filename": (None, name), "gcode": (name, inhalt, "application/octet-stream")})
        code = antwort.get("code", 200)
        if code not in (0, 200):
            raise PrinterError(f"Drucker nimmt die Datei nicht an: {_UPLOAD_FEHLER.get(code, 'abgelehnt')} (Code {code})")
        daten = antwort.get("data")
        gespeichert = daten.get("gcode") if isinstance(daten, dict) else None
        return gespeichert if isinstance(gespeichert, str) and _NAME.fullmatch(gespeichert) else name

    def starten(self, name: str, ace: list[dict] | None = None, warten: float = 60.0) -> dict:
        """Gespeicherte Datei EINMAL starten. ace: [{tool, color, type}] je Filament; None = externe Spule.

        Jeder Start fährt die Düse zum Antasten aufs Bett: Es muss leer sein."""
        self._frei()
        plaetze = []
        for s in ace or []:
            farbe = [int((s.get("color") or "#FFFFFF")[i:i + 2], 16) for i in (1, 3, 5)]
            plaetze.append({"paint_index": s["tool"], "ams_index": s["tool"], "paint_color": farbe, "ams_color": farbe,
                            "material_type": s["type"]})
        daten = {"taskid": "-1", "filename": name, "filepath": "/", "filetype": 1, "file_key": "", "file_name": "",
                 "project_type": 1, "task_settings": {"ai_detect": 0, "camera_timelapse": 0},
                 "ams_settings": {"use_ams": bool(plaetze), "ams_box_mapping": plaetze}}
        try:
            with self._sitzung() as (senden, berichte):
                senden("print", "start", daten)
                for art, n in berichte(warten):
                    if art != "print" or n.get("action") != "start":
                        continue
                    code, zustand = n.get("code"), n.get("state")
                    if zustand == "failed" or code not in (None, 0, 200):
                        raise PrinterError(f"Drucker startet nicht: {_START_FEHLER.get(code, 'abgelehnt')} (Code {code})")
                    if zustand not in ("init", "downloading", "checking"):
                        return {"state": zustand}
        except PrinterOffline as exc:
            raise PrinterError(f"{exc}. Unklar, ob der Druck startet: am Drucker nachsehen, nicht erneut starten.") from None
        raise PrinterError("Drucker hat den Start nicht bestätigt. Er kann trotzdem noch beginnen: am Drucker nachsehen, "
                           "nicht erneut starten.")

    def steuern(self, aktion: str) -> None:
        """Laufenden Druck anhalten, fortsetzen oder abbrechen: pause | resume | cancel."""
        befehl = _BEFEHLE[aktion]
        auftrag = (self.abfragen("info").get("info") or {}).get("project") or {}
        if not auftrag:
            raise PrinterError("Es läuft kein Druck")
        nummer = str(auftrag.get("task_id", auftrag.get("taskid", "-1")))
        with self._sitzung() as (senden, berichte):
            senden("print", befehl, {"taskid": nummer})
            for art, n in berichte(10):
                if art == "print" and n.get("action") == befehl:
                    if n.get("state") == "failed":
                        raise PrinterError(f"Drucker lehnt '{aktion}' ab (Code {n.get('code')})")
                    return
        raise PrinterError(f"Drucker hat '{aktion}' nicht bestätigt: am Drucker nachsehen")


# ---------------------------------------------------------------- Berichte auswerten

def parse_info(d: dict) -> dict:
    """info-Bericht → dieselben Felder wie Moonraker.status()."""
    t = d.get("temp") or {}
    laeuft = d.get("project") or {}
    p = laeuft or d.get("last_project") or {}
    zustand = laeuft.get("state") if d.get("state") == "busy" else None
    return {
        "printer": d.get("printerName") or d.get("model"), "model": d.get("model"), "firmware": d.get("version"),
        "state": zustand or d.get("state"),                 # free | busy | preheating | printing | paused | …
        "busy": d.get("state") != "free",
        "file": p.get("filename"), "progress_pct": p.get("progress"),
        "layer": p.get("curr_layer"), "layers_total": p.get("total_layers"),
        "remaining_min": p.get("remain_time") if laeuft else None,
        "nozzle_c": t.get("curr_nozzle_temp"), "nozzle_target_c": t.get("target_nozzle_temp"),
        "bed_c": t.get("curr_hotbed_temp"), "bed_target_c": t.get("target_hotbed_temp"),
        "chamber_c": t.get("curr_chamber_temp"),
    }


def _farbe(rgb) -> str | None:
    if isinstance(rgb, (list, tuple)) and len(rgb) >= 3 and all(isinstance(v, (int, float)) for v in rgb[:3]):
        return "#" + "".join(f"{min(255, max(0, int(v))):02X}" for v in rgb[:3])
    return None


def _typ(name: str) -> str:
    """Handelsname → Materialtyp des Slicers: 'PLA+', 'PLA Silk' → 'PLA'. Faserverstärkte bleiben eigene Typen."""
    m = re.match(r"(PLA|PETG|ABS|ASA|TPU)(?![A-Za-z])", name.strip(), re.I)
    return m.group(1).upper() if m and not re.search(r"(?<![A-Za-z])(CF|GF)(?![A-Za-z])", name, re.I) else name.strip()


def _spule(s: dict) -> dict:
    typ, farbe = s.get("type") or None, _farbe(s.get("color"))
    return {"loaded": bool(typ), "type": _typ(typ) if typ else None, "product": typ, "color": farbe if typ else None,
            "color_name": color_name(farbe[1:]) if typ and farbe else None, "code": s.get("sku") or None}


def parse_ace(box: dict | None, extern: dict | None = None) -> dict:
    """multiColorBox- und extfilbox-Bericht → Plätze wie bei cfs.parse_box, dazu die externe Spule."""
    boxen = (box or {}).get("multi_color_box") or []
    slots = []
    for nr, b in enumerate(boxen[:1]):                      # eingerichtet ist ein ACE (T1A–T1D)
        for s in b.get("slots") or []:
            i = s.get("index")
            if not isinstance(i, int) or not 0 <= i < 4:
                continue
            slots.append({"slot": f"T{nr + 1}{'ABCD'[i]}", "tool": i, **_spule(s),
                          # Ohne RFID-Kennung kennt das ACE die Restmenge nicht und meldet 0
                          "remain_pct": (s.get("consumables_percent") or (0 if s.get("sku") else None))
                          if s.get("type") and s.get("consumables_percent") is not None else None})
    slots.sort(key=lambda s: s["tool"])
    ext = _spule(extern) if extern and extern.get("type") and extern.get("loaded", 1) else None
    erste = boxen[0] if boxen else {}
    return {"connected": bool(boxen), "slots": slots, "external": {"slot": "EXT", **ext} if ext else None,
            "map_identity": True, "loaded_slot": erste.get("loaded_slot"), "box_temp_c": erste.get("temp"),
            "humidity_pct": erste.get("humidity") or (erste.get("drying_status") or {}).get("humidity")}

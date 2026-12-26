"""Kobra S1 im LAN-Modus lesen, gegen einen nachgebauten Drucker: python tests/test_anycubic.py"""
import base64
import datetime as dt
import hashlib
import json
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402
from slicetheprompt import anycubic, config, jobs  # noqa: E402
from slicetheprompt.moonraker import PrinterError, PrinterOffline  # noqa: E402

TOKEN, IV = "0123456789abcdefFEDCBA9876543210", "abcdefghijklmnop"
GEHEIM = "streng-geheim"
INFO = {"printerName": "Kobra S1", "model": "Anycubic Kobra S1", "version": "2.7.0", "state": "busy",
        "temp": {"curr_nozzle_temp": 214, "target_nozzle_temp": 215, "curr_hotbed_temp": 55, "target_hotbed_temp": 55},
        "project": {"state": "printing", "filename": "a.gcode", "progress": 42, "curr_layer": 7, "total_layers": 20,
                    "remain_time": 12}}
BOX = {"multi_color_box": [{"id": 0, "loaded_slot": 1, "temp": 30, "humidity": 24, "slots": [
    {"index": 1, "type": "PLA+", "color": [0, 0, 0], "consumables_percent": 80, "sku": "X"},
    {"index": 0, "type": "PLA", "color": [255, 255, 255], "consumables_percent": 50, "sku": ""},
    {"index": 2, "type": "", "color": [0, 0, 0]}, {"index": 3, "type": "PETG", "color": [200, 0, 0]}]}]}
EXT = {"type": "PLA", "color": [255, 255, 255], "loaded": 1}


class FakePrinter:
    """HTTP-Anmeldung und TLS-MQTT auf 127.0.0.1; beantwortet nur, was in `antworten` steht."""

    def __init__(self, antworten, ctrl_host="127.0.0.1", code=200, upload=None):
        self.gesendet, self.dateien, self.anmeldungen, fake = [], [], 0, self
        zugang = {"username": "u", "password": GEHEIM, "deviceId": "DEV", "modelId": "20025"}

        class H(BaseHTTPRequestHandler):
            def _json(self, d):
                b = json.dumps(d).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                basis = f"http://{ctrl_host}:{fake.http.server_port}"
                self._json({"token": TOKEN, "ctrlInfoUrl": f"{basis}/ctrl",
                            "fileUploadurl": f"{basis}/gcode_upload?s={GEHEIM}"})

            def do_POST(self):
                if self.path == f"/gcode_upload?s={GEHEIM}":
                    fake.dateien.append((self.headers["X-File-Length"],
                                         self.rfile.read(int(self.headers["Content-Length"]))))
                    return self._json(upload or {"code": 200, "message": "success"})
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
                if q["sign"] != md5(md5(TOKEN[:16]) + q["ts"] + q["nonce"]) or code != 200:
                    return self._json({"code": 403})
                roh = json.dumps({**zugang, "broker": f"mqtts://127.0.0.1:{fake.port}"}).encode()
                pad = 16 - len(roh) % 16
                e = Cipher(algorithms.AES(TOKEN[16:].encode()), modes.CBC(IV.encode())).encryptor()
                self._json({"code": 200, "data": {"token": IV, "info": base64.b64encode(
                    e.update(roh + bytes([pad]) * pad) + e.finalize()).decode()}})

            def log_message(self, *a):
                pass

        self.antworten = antworten
        self.http = HTTPServer(("127.0.0.1", 0), H)
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.ctx = self._tls()

    @staticmethod
    def _tls():
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "fake")])
        jetzt = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(jetzt - dt.timedelta(1)).not_valid_after(jetzt + dt.timedelta(1))
                .sign(key, hashes.SHA256()))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with tempfile.TemporaryDirectory() as td:
            pem = Path(td) / "c.pem"
            pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption())
                            + cert.public_bytes(serialization.Encoding.PEM))
            ctx.load_cert_chain(pem)
        return ctx

    def _broker(self):
        while True:                    # eine Verbindung nach der anderen
            try:
                s = self.ctx.wrap_socket(self.srv.accept()[0], server_side=True)
            except OSError:
                return
            self._bedienen(s)

    def _bedienen(self, s):
        self.anmeldungen += 1
        f = s.makefile("rb")

        def lesen():
            kopf, n, i = f.read(1), 0, 0
            if not kopf:
                return 0xE0, b""
            while True:
                b = f.read(1)[0]
                n |= (b & 127) << (7 * i)
                i += 1
                if not b & 128:
                    return kopf[0], f.read(n)

        kopf, inhalt = lesen()
        s.sendall(b"\x20\x02\x00" + (b"\0" if GEHEIM.encode() in inhalt else b"\5"))
        lesen()
        s.sendall(b"\x90\x03\0\1\0")
        while True:
            kopf, inhalt = lesen()
            if kopf & 0xF0 != 0x30:
                break
            n = struct.unpack_from("!H", inhalt)[0]
            thema, msg = inhalt[2:2 + n].decode(), json.loads(inhalt[2 + n:])
            self.gesendet.append((thema, msg["type"], msg["action"], msg["data"]))
            basis = f"anycubic/anycubicCloud/v1/printer/public/20025/DEV/{msg['type']}"
            for t, d in ((f"{basis}/response", {"msgid": "x"}),
                         *((f"{basis}/report", b) for b in self._berichte(msg))):
                s.sendall(anycubic._paket(0x30, anycubic._text(t) + json.dumps(d).encode()))
        s.close()

    def _berichte(self, msg):
        if msg["type"] == "print":     # Befehle: Liste fertiger Berichte
            return self.antworten.get("print", [])
        return [{"type": msg["type"], "data": self.antworten.get(msg["type"])}]

    def __enter__(self):
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        threading.Thread(target=self._broker, daemon=True).start()
        self.p = patch.object(anycubic, "INFO_PORT", self.http.server_port)
        self.p.start()
        return anycubic.KobraLan("127.0.0.1", timeout=3), self

    def __exit__(self, *a):
        self.p.stop()
        self.http.shutdown()
        self.http.server_close()
        self.srv.close()


def _raises(exc, fn, *a):
    try:
        fn(*a)
    except exc as e:
        assert GEHEIM not in str(e) and TOKEN not in str(e) and "sign=" not in str(e)
        return str(e)
    raise AssertionError(f"{exc.__name__} erwartet")


def test_status():
    with FakePrinter({"info": INFO}) as (k, f):
        st = k.status()
    assert (st["state"], st["busy"], st["progress_pct"], st["remaining_min"]) == ("printing", True, 42, 12)
    assert (st["nozzle_c"], st["bed_target_c"], st["firmware"]) == (214, 55, "2.7.0")
    assert f.gesendet == [("anycubic/anycubicCloud/v1/web/printer/20025/DEV/info", "info", "query", None)]
    assert anycubic.parse_info({"state": "free", "last_project": {"filename": "alt", "progress": 100}})["state"] == "free"


def test_ace_and_external():
    with FakePrinter({"multiColorBox": BOX, "extfilbox": EXT}) as (k, f):
        a = k.ace()
    assert [(s["slot"], s["type"], s["color_name"], s["remain_pct"]) for s in a["slots"]] == [
        ("T1A", "PLA", "weiss", 50), ("T1B", "PLA", "schwarz", 80), ("T1C", None, None, None), ("T1D", "PETG", "rot", None)]
    assert a["external"]["color"] == "#FFFFFF" and a["humidity_pct"] == 24
    assert {x[2] for x in f.gesendet} == {"getInfo", "reportInfo"}          # nur Abfragen
    leer = anycubic.parse_ace(None, {"type": "", "color": [], "loaded": 0})
    assert not leer["connected"] and leer["external"] is None and leer["slots"] == []
    assert anycubic._typ("PLA-CF") == "PLA-CF" and anycubic._typ("PLA Silk") == "PLA"


def test_uebersicht():
    """Status und Spulen mit einer Anmeldung; auf die nie gemeldete externe Spule wird nicht gewartet."""
    with FakePrinter({"info": INFO, "multiColorBox": BOX, "extfilbox": None}) as (k, f):
        t = time.monotonic()
        st, a = k.uebersicht()
        assert time.monotonic() - t < 4
    assert st["layer"] == 7 and a["slots"][1]["remain_pct"] == 80
    assert f.anmeldungen == 1


def test_rest_unbekannt():
    """Ohne RFID-Kennung meldet das ACE 0 %: das heisst unbekannt, nicht leer."""
    def rest(**s):
        return anycubic.parse_ace({"multi_color_box": [{"slots": [{"index": 0, "type": "PLA", "color": [1, 2, 3], **s}]}]}
                                  )["slots"][0]["remain_pct"]
    assert rest(consumables_percent=0, sku="") is None and rest(consumables_percent=0, sku="AHPLBK") == 0
    assert rest(consumables_percent=50, sku="") == 50 and rest() is None


def test_errors():
    _raises(ValueError, anycubic.KobraLan("127.0.0.1").abfragen, "print")   # Befehle sind nicht möglich
    with FakePrinter({}, code=403) as (k, _):
        assert "403" in _raises(PrinterError, k.status)
    with FakePrinter({}, ctrl_host="example.com") as (k, _):
        assert "andere Adresse" in _raises(PrinterError, k.status)
    with patch.object(anycubic, "INFO_PORT", 9):
        assert "nicht erreichbar" in _raises(PrinterOffline, anycubic.KobraLan("127.0.0.1", timeout=1).status)


FREI = {"state": "free", "project": None}
GCODE = """G9111 bedTemp=55 extruderTemp=215
M117
G1 X10 Y10 E1
; filament_type = PLA
; printer_settings_id = Anycubic Kobra S1 0.4 nozzle
"""


def _bericht(state, code=200, action="start"):
    return {"type": "print", "action": action, "state": state, "code": code, "data": {"taskid": "-1"}}


def _befehle(f):
    return [x for x in f.gesendet if x[1] == "print"]


def test_upload():
    with tempfile.TemporaryDirectory() as td:
        g = Path(td) / "a.gcode"
        g.write_text(GCODE, encoding="utf-8", newline="\n")
        with FakePrinter({}) as (k, f):
            assert k.hochladen(g, "stp_a.gcode") == "stp_a.gcode"
            for name in ("../a.gcode", "a b;.gcode", "ü.gcode", "a.3mf", ".gcode"):
                _raises(ValueError, k.hochladen, g, name)
        (laenge, koerper), = f.dateien
        assert int(laenge) == g.stat().st_size and g.read_bytes() in koerper and f.gesendet == []
        assert b'name="gcode"; filename="stp_a.gcode"' in koerper and b'name="filename"\r\n\r\nstp_a.gcode' in koerper
        with FakePrinter({}, upload={"code": 19010}) as (k, f):
            assert "Speicherplatz" in _raises(PrinterError, k.hochladen, g, "a.gcode")
        assert len(f.dateien) == 1                                          # keine Wiederholung
        with FakePrinter({}, ctrl_host="example.com") as (k, f):
            assert "eigene Adresse" in _raises(PrinterError, k.hochladen, g, "a.gcode")


def test_start_and_control():
    with FakePrinter({"info": FREI, "print": [_bericht("checking"), _bericht("preheating")]}) as (k, f):
        assert k.starten("a.gcode") == {"state": "preheating"}
    (_, _, aktion, d), = _befehle(f)
    assert aktion == "start" and d["filename"] == "a.gcode" and d["ams_settings"] == {"use_ams": False, "ams_box_mapping": []}
    with FakePrinter({"info": FREI, "print": [_bericht("preheating")]}) as (k, f):
        k.starten("a.gcode", [{"tool": 2, "color": "#FF0010", "type": "PETG"}])
    assert _befehle(f)[0][3]["ams_settings"] == {"use_ams": True, "ams_box_mapping": [
        {"paint_index": 2, "ams_index": 2, "paint_color": [255, 0, 16], "ams_color": [255, 0, 16], "material_type": "PETG"}]}
    with FakePrinter({"info": INFO}) as (k, f):
        assert "beschäftigt" in _raises(PrinterError, k.starten, "a.gcode")
    assert _befehle(f) == []
    with FakePrinter({"info": FREI, "print": [_bericht("failed", 10115)]}) as (k, f):
        assert "10115" in _raises(PrinterError, k.starten, "a.gcode")
    with FakePrinter({"info": FREI}) as (k, f):
        assert "nicht erneut" in _raises(PrinterError, k.starten, "a.gcode", None, 0.5)
    assert len(_befehle(f)) == 1
    lauf = {"info": {**INFO, "project": {**INFO["project"], "task_id": -1}}, "print": [_bericht("stopping", action="stop")]}
    with FakePrinter(lauf) as (k, f):
        k.steuern("cancel")
    assert [x[2:] for x in _befehle(f)] == [("stop", {"taskid": "-1"})]
    with FakePrinter({"info": FREI}) as (k, f):
        assert "kein Druck" in _raises(PrinterError, k.steuern, "pause")


def test_release_and_print():
    with tempfile.TemporaryDirectory() as td:
        g = Path(td) / "matrix.gcode"
        g.write_text(GCODE, encoding="utf-8")
        with patch.object(jobs, "APPROVALS", Path(td) / "approvals.json"), patch.object(jobs, "STATE_DIR", Path(td)):
            def drucker(antworten):
                f = FakePrinter(antworten)
                k, _ = f.__enter__()
                p = patch.object(jobs, "KobraLan", lambda **_: k)
                p.start()
                return f, lambda: (p.stop(), f.__exit__())

            f, zu = drucker({"info": FREI, "extfilbox": None, "print": [_bericht("preheating")]})
            with patch.object(anycubic.KobraLan.abfragen, "__kwdefaults__", {"warten": 0.5, "pflicht": None}):
                try:
                    assert "keine Spule" in _raises(LookupError, jobs.release_gcode, str(g), "kobra-s1")
                    assert jobs.release_gcode(str(g), "kobra-s1", material="petg")["approval_token"] is None
                    token = jobs.release_gcode(str(g), "kobra-s1", material="pla")["approval_token"]
                    assert _befehle(f) == [] and f.dateien == []            # Freigabe allein bewirkt nichts
                    r = jobs.print_gcode(token)
                    assert r["started"] and r["remote_file"].endswith("_matrix.gcode") and len(f.dateien) == 1
                    assert "schon verwendet" in _raises(PermissionError, jobs.print_gcode, token)
                    assert len(_befehle(f)) == 1
                    mehr = Path(td) / "m117.gcode"
                    mehr.write_text(GCODE + "M117\n", encoding="utf-8")
                    assert "M117" in str(jobs.release_gcode(str(mehr), "kobra-s1", material="pla")["blocked"])
                finally:
                    zu()

            f, zu = drucker({"info": FREI, "extfilbox": EXT})
            token = jobs.release_gcode(str(g), "kobra-s1")["approval_token"]
            f.antworten["extfilbox"] = {**EXT, "type": "PETG"}
            try:
                assert "jetzt PETG" in _raises(PermissionError, jobs.print_gcode, token)
                f.antworten.update(info=INFO)
                assert "beschäftigt" in _raises(PrinterError, jobs.print_gcode, token)
                assert f.dateien == [] and _befehle(f) == []
            finally:
                zu()


def test_plan():
    cfg = config.load_config("kobra-s1")
    voll = anycubic.parse_ace(BOX, EXT)
    nur_ext = anycubic.parse_ace(None, EXT)

    def plan(want, state, material="pla"):
        p, _ = jobs._plan_kobra(list(want), want, dict.fromkeys(want), material, cfg, {}, {"pla": "P", "petg": "G"}, state)
        return {x["body"]: (x["slot"], x["tool"], x["profile"]) for x in p}

    assert plan({"a": "weiss", "b": "schwarz"}, voll) == {"a": ("T1A", 0, "P"), "b": ("T1B", 1, "P")}
    assert plan({"a": "T1D"}, voll) == {"a": ("T1D", 3, "G")}
    assert plan({"a": "EXT"}, voll) == {"a": ("EXT", 0, "P")}
    assert plan({"a": None}, nur_ext) == {"a": ("EXT", 0, "P")}
    assert plan({"a": "EXT"}, anycubic.parse_ace(None, None)) == {"a": ("EXT", 0, "P")}   # Firmware meldet sie nicht
    assert "eine Farbe" in _raises(LookupError, plan, {"a": "weiss", "b": "rot"}, nur_ext)
    assert "gewünscht ist PETG" in _raises(LookupError, plan, {"a": None}, nur_ext, "petg")
    assert plan({"a": "weiss"}, {"slots": [], "error": "offline"}) == {"a": ("T1A", 0, "P")}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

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

    def __init__(self, antworten, ctrl_host="127.0.0.1", code=200):
        self.gesendet, fake = [], self
        zugang = {"username": "u", "password": GEHEIM, "deviceId": "DEV", "modelId": "20025"}

        class H(BaseHTTPRequestHandler):
            def _json(self, d):
                b = json.dumps(d).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                self._json({"token": TOKEN, "ctrlInfoUrl": f"http://{ctrl_host}:{fake.http.server_port}/ctrl"})

            def do_POST(self):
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
        try:
            s = self.ctx.wrap_socket(self.srv.accept()[0], server_side=True)
        except OSError:
            return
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
                         (f"{basis}/report", {"type": msg["type"], "data": self.antworten.get(msg["type"])})):
                s.sendall(anycubic._paket(0x30, anycubic._text(t) + json.dumps(d).encode()))
        s.close()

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


def test_errors():
    _raises(ValueError, anycubic.KobraLan("127.0.0.1").abfragen, "print")   # Befehle sind nicht möglich
    with FakePrinter({}, code=403) as (k, _):
        assert "403" in _raises(PrinterError, k.status)
    with FakePrinter({}, ctrl_host="example.com") as (k, _):
        assert "andere Adresse" in _raises(PrinterError, k.status)
    with patch.object(anycubic, "INFO_PORT", 9):
        assert "nicht erreichbar" in _raises(PrinterOffline, anycubic.KobraLan("127.0.0.1", timeout=1).status)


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
    assert "eine Farbe" in _raises(LookupError, plan, {"a": "weiss", "b": "rot"}, nur_ext)
    assert "gewünscht ist PETG" in _raises(LookupError, plan, {"a": None}, nur_ext, "petg")
    assert plan({"a": "weiss"}, {"slots": [], "error": "offline"}) == {"a": ("T1A", 0, "P")}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

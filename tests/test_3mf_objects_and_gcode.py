"""Tests für getrennte 3MF-Objekte (Einstellungen & Farben), 'Nach Objekt drucken'
und den Studio-G-Code-Parser/-Endpunkt (inkl. G2/G3 und > 30 MB)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slicetheprompt import gcode_preview as gp, import3mf, jobs, mesh_edit, plate_layout, slicer, threemf, ui_server
from slicetheprompt.stlio import write_stl


def _box_tris(x0: float, y0: float, z0: float, dx: float, dy: float, dz: float) -> np.ndarray:
    """Einfacher wasserdichter Quader als Dreiecksarray (12, 3, 3)."""
    p = np.array([
        [x0, y0, z0], [x0 + dx, y0, z0], [x0 + dx, y0 + dy, z0], [x0, y0 + dy, z0],
        [x0, y0, z0 + dz], [x0 + dx, y0, z0 + dz], [x0 + dx, y0 + dy, z0 + dz], [x0, y0 + dy, z0 + dz],
    ], dtype=np.float64)
    idx = [
        (0, 2, 1), (0, 3, 2),  # unten
        (4, 5, 6), (4, 6, 7),  # oben
        (0, 1, 5), (0, 5, 4),  # vorne
        (2, 3, 7), (2, 7, 6),  # hinten
        (1, 2, 6), (1, 6, 5),  # rechts
        (3, 0, 4), (3, 4, 7),  # links
    ]
    return p[np.array(idx)]


class MultiObject3MFAndByObjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_multiobject_3mf_roundtrip_preserves_objects_settings_and_colors(self):
        # 4 getrennte Objekte wie ein Silicagel-Container (2 Rahmen + 2 Gitter mit eigenen Overrides)
        objects = [
            {
                "name": "rahmen_links",
                "extruder": 1,
                "settings": {"wall_loops": "3"},
                "parts": [{"name": "rahmen_links", "tris": _box_tris(50, 100, 0, 30, 50, 3), "extruder": 1}],
            },
            {
                "name": "gitter_links",
                "extruder": 1,
                "settings": {
                    "top_shell_layers": "0",
                    "bottom_shell_layers": "0",
                    "wall_loops": "0",
                    "sparse_infill_density": "55%",
                },
                "parts": [{"name": "gitter_links", "tris": _box_tris(52, 102, 0, 26, 46, 5), "extruder": 1}],
            },
            {
                "name": "rahmen_rechts",
                "extruder": 2,
                "settings": {},
                "parts": [{"name": "rahmen_rechts", "tris": _box_tris(140, 100, 0, 30, 50, 3), "extruder": 2}],
            },
            {
                "name": "gitter_rechts",
                "extruder": 2,
                "settings": {
                    "top_shell_layers": "0",
                    "bottom_shell_layers": "0",
                    "wall_loops": "0",
                    "sparse_infill_density": "55%",
                },
                "parts": [{"name": "gitter_rechts", "tris": _box_tris(142, 102, 0, 26, 46, 5), "extruder": 2}],
            },
        ]
        f3 = threemf.write_multiobject_3mf(self.root / "container.3mf", objects)
        # project_settings mit Filamentfarben + sparse_infill_pattern ergänzen
        with zipfile.ZipFile(f3, "a") as z:
            z.writestr(
                "Metadata/project_settings.config",
                json.dumps({
                    "filament_colour": ["#FFFFFF", "#FF3300"],
                    "sparse_infill_pattern": "triangles",
                    "print_sequence": "by layer",
                }),
            )

        # 1. threemf.read_objects prüft XML-Struktur
        objs_out = threemf.read_objects(f3)
        self.assertEqual(len(objs_out), 4)
        self.assertEqual([o["name"] for o in objs_out], ["rahmen_links", "gitter_links", "rahmen_rechts", "gitter_rechts"])
        self.assertEqual(objs_out[1]["settings"]["top_shell_layers"], "0")
        self.assertEqual(objs_out[1]["settings"]["sparse_infill_density"], "55%")
        self.assertEqual(objs_out[2]["extruder"], 2)
        self.assertNotEqual(objs_out[0]["transform"], objs_out[2]["transform"])

        # 2. import3mf.read_3mf liest alle 4 Körper, Einstellungen, Extruder, Farben & project_settings
        parsed = import3mf.read_3mf(f3)
        self.assertEqual(len(parsed["bodies"]), 4)
        self.assertEqual(parsed["project_settings"]["sparse_infill_pattern"], "triangles")
        by_name = {b["name"]: b for b in parsed["bodies"]}
        self.assertEqual(by_name["gitter_links"]["settings"]["top_shell_layers"], "0")
        self.assertEqual(by_name["gitter_links"]["settings"]["wall_loops"], "0")
        self.assertEqual(by_name["gitter_links"]["settings"]["sparse_infill_density"], "55%")
        self.assertEqual(by_name["rahmen_links"]["extruder"], 1)
        self.assertEqual(by_name["rahmen_links"]["color"], "#FFFFFF")
        self.assertEqual(by_name["rahmen_rechts"]["extruder"], 2)
        self.assertEqual(by_name["rahmen_rechts"]["color"], "#FF3300")
        # Welt-Positionen nach Zentrierung + Transform bleiben exakt erhalten
        pts_r = by_name["rahmen_rechts"]["tris"].reshape(-1, 3)
        self.assertAlmostEqual(float(pts_r[:, 0].min()), 140.0, places=3)
        self.assertAlmostEqual(float(pts_r[:, 0].max()), 170.0, places=3)

    def test_real_silicagel_3mf_if_present(self):
        real_3mf = Path(r"c:\Users\timkl\Downloads\silicagel-container-both-side-parts.3mf")
        if not real_3mf.is_file():
            self.skipTest("Lokale Beispiel-3MF nicht vorhanden")
        data = import3mf.read_3mf(real_3mf)
        self.assertEqual(len(data["bodies"]), 4)
        self.assertEqual(data["project_settings"].get("sparse_infill_pattern"), "triangles")
        mesh_bodies = [b for b in data["bodies"] if b["settings"].get("top_shell_layers") == "0"]
        self.assertEqual(len(mesh_bodies), 2)
        for b in mesh_bodies:
            self.assertEqual(b["settings"].get("bottom_shell_layers"), "0")
            self.assertEqual(b["settings"].get("wall_loops"), "0")
            self.assertEqual(b["settings"].get("sparse_infill_density"), "55%")

    def test_print_sequence_normalization_and_overrides(self):
        self.assertEqual(slicer.normalize_print_sequence(None), "by layer")
        self.assertEqual(slicer.normalize_print_sequence("schicht"), "by layer")
        self.assertEqual(slicer.normalize_print_sequence("objekt"), "by object")
        self.assertEqual(slicer.normalize_print_sequence("nach objekt"), "by object")
        self.assertEqual(slicer.normalize_print_sequence("by_object"), "by object")
        self.assertEqual(slicer.normalize_print_sequence(True), "by object")
        with self.assertRaises(ValueError):
            slicer.normalize_print_sequence("querbeet")

        proc_file = self.root / "proc.json"
        proc_file.write_text(json.dumps({"name": "std", "print_sequence": "by layer", "sparse_infill_pattern": "grid"}), encoding="utf-8")
        ov_path = slicer._write_process_override(str(proc_file), {"print_sequence": "by object", "sparse_infill_pattern": "triangles"}, self.root)
        ov = json.loads(Path(ov_path).read_text(encoding="utf-8"))
        self.assertEqual(ov["print_sequence"], "by object")
        self.assertEqual(ov["sparse_infill_pattern"], "triangles")

    def test_cad_disjoint_vs_overlapping_grouping_and_mesh_split(self):
        # Zwei getrennte Quader → 2 getrennte Objekte
        t1 = _box_tris(20, 20, 0, 20, 20, 10)
        t2 = _box_tris(120, 20, 0, 20, 20, 10)
        objs = jobs._group_cad_bodies_into_objects([("links", t1, 1, {}), ("rechts", t2, 2, {"wall_loops": "4"})], "paar")
        self.assertEqual(len(objs), 2)
        self.assertEqual(objs[1]["parts"][0]["extruder"], 2)
        self.assertEqual(objs[1]["parts"][0]["settings"]["wall_loops"], "4")

        # Grundplatte + bündige Einlage → 1 gemeinsames Objekt mit 2 Teilen
        base = _box_tris(50, 50, 0, 40, 40, 4)
        inlay = _box_tris(60, 60, 3.4, 20, 20, 0.6)
        objs_merged = jobs._group_cad_bodies_into_objects([("grund", base, 1, {}), ("schrift", inlay, 2, {})], "schild")
        self.assertEqual(len(objs_merged), 1)
        self.assertEqual(len(objs_merged[0]["parts"]), 2)

        # Einfarbiges STL mit 2 getrennten Volumenkörpern zerlegen
        combined = np.concatenate([t1, t2], axis=0)
        split = jobs._split_connected_meshes(combined)
        self.assertEqual(len(split), 2)
        self.assertEqual(len(split[0]) + len(split[1]), len(combined))

    def test_slice_project_import_preserves_objects_and_by_object(self):
        proj = self.root / "2027-01-02-silicagel-3mf"
        proj.mkdir()
        objects = [
            {
                "name": "teil_a",
                "extruder": 1,
                "settings": {},
                "parts": [{"name": "teil_a", "tris": _box_tris(40, 80, 0, 25, 25, 5), "extruder": 1}],
            },
            {
                "name": "teil_b_gitter",
                "extruder": 2,
                "settings": {"top_shell_layers": "0", "bottom_shell_layers": "0", "sparse_infill_density": "55%"},
                "parts": [{"name": "teil_b_gitter", "tris": _box_tris(140, 80, 0, 25, 25, 5), "extruder": 2}],
            },
        ]
        f3 = threemf.write_multiobject_3mf(proj / "test.3mf", objects)
        with zipfile.ZipFile(f3, "a") as z:
            z.writestr("Metadata/project_settings.config", json.dumps({
                "filament_colour": ["#111111", "#EEEEEE"],
                "sparse_infill_pattern": "triangles",
            }))

        captured = {}

        def fake_slice_model(model, fil_files, quality, filament_ids=None, outdir=None, timeout=900, drucker=None, process_overrides=None):
            captured["model"] = Path(model)
            captured["objects"] = threemf.read_objects(model)
            captured["process_overrides"] = dict(process_overrides or {})
            captured["fil_files"] = list(fil_files)
            gcode = Path(outdir) / "plate_1.gcode"
            gcode.write_text(
                "; estimated printing time (normal mode) = 5m 10s\n"
                "; total filament used [g] = 4.2\n"
                "; filament_type = PLA;PLA\n"
                "M104 S210\nM140 S60\nT0\nG1 X50 Y50 E1\nT1\nG1 X150 Y80 E2\n",
                encoding="utf-8",
            )
            return {"gcode": str(gcode), "dropped_options": []}

        fake_cfs = {
            "connected": True,
            "map_identity": True,
            "slots": [
                {"slot": "T1A", "tool": 0, "loaded": True, "type": "PLA", "color": "#111111", "color_name": "schwarz", "code": "01001", "remain_pct": 80},
                {"slot": "T1B", "tool": 1, "loaded": True, "type": "PLA", "color": "#EEEEEE", "color_name": "weiss", "code": "01002", "remain_pct": 75},
            ],
        }

        with (
            patch.object(jobs, "project_dir", return_value=proj),
            patch.object(mesh_edit, "project_dir", return_value=proj),
            patch.object(jobs, "project_printer", return_value="hi"),
            patch.object(mesh_edit, "project_printer", return_value="hi"),
            patch.object(jobs.Moonraker, "cfs", return_value=fake_cfs),
            patch.object(jobs, "filament_file", side_effect=lambda p, c, w, d: str(self.root / f"{p or 'pla'}.json")),
            patch.object(slicer, "slicer_cfg", return_value={"catalog": {}, "filament": {"pla": "PLA"}}),
            patch.object(jobs, "slice_model", side_effect=fake_slice_model),
            patch.object(jobs, "_freigeben", return_value="abc123"),
        ):
            res = jobs.slice_project(proj.name, material="pla", quality="standard", print_sequence="objekt")

        self.assertEqual(res["print_sequence"], "by object")
        self.assertRegex(Path(res["gcode"]).name, r"_\d{2}-\d{2}(-\d{2})?(_\d+)?\.gcode$")
        self.assertEqual(len(res["objekte"]), 2)
        self.assertEqual(captured["model"].suffix.lower(), ".3mf")
        self.assertEqual(len(captured["objects"]), 2)
        self.assertEqual(captured["objects"][0]["extruder"], 1)
        self.assertEqual(captured["objects"][1]["extruder"], 2)
        self.assertEqual(captured["objects"][1]["settings"]["top_shell_layers"], "0")
        self.assertEqual(captured["objects"][1]["settings"]["sparse_infill_density"], "55%")
        self.assertEqual(captured["process_overrides"]["print_sequence"], "by object")
        self.assertEqual(captured["process_overrides"]["sparse_infill_pattern"], "triangles")


class GcodePreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _decode(self, blob: bytes):
        magic, ver, jlen, seg_count = struct.unpack("<4sIII", blob[:16])
        self.assertEqual(magic, b"STPG")
        self.assertEqual(ver, 1)
        self.assertEqual(jlen % 4, 0)
        meta = json.loads(blob[32 : 32 + jlen].decode("utf-8"))
        pos_off = 32 + jlen
        pos = np.frombuffer(blob, dtype="<f4", count=seg_count * 6, offset=pos_off).reshape(seg_count, 2, 3)
        typ_off = pos_off + seg_count * 24
        types = np.frombuffer(blob, dtype=np.uint8, count=seg_count * 2, offset=typ_off)
        tol_off = typ_off + seg_count * 2
        tools = np.frombuffer(blob, dtype=np.uint8, count=seg_count * 2, offset=tol_off)
        lay_off = tol_off + seg_count * 2
        layers = np.frombuffer(blob, dtype="<u2", count=seg_count * 2, offset=lay_off)
        self.assertEqual(lay_off + seg_count * 4, len(blob))
        return meta, pos, types, tools, layers

    def test_arcs_types_tools_and_by_object_layers(self):
        gcode = self.root / "sample.gcode"
        gcode.write_text(
            "; filament_colour = #FF0000;#00AAFF\n"
            "; estimated printing time (normal mode) = 12m 30s\n"
            "; total filament used [g] = 8.5\n"
            "G21\nG90\nM83\n"
            "T0\n"
            "EXCLUDE_OBJECT_START NAME=obj_A\n"
            ";LAYER_CHANGE\n;Z:0.2\n"
            ";TYPE:Outer wall\n"
            "G0 X10 Y0 Z0.2\n"
            "G3 X0 Y10 I-10 J0 E1.2\n"          # 90° CCW Bogen Radius 10 um (0,0)
            "G2 X10 Y0 R10 E1.2\n"             # 90° CW Bogen zurück mit R=10
            ";TYPE:Sparse infill\n"
            "G1 X20 Y20 E0.8\n"
            ";LAYER_CHANGE\n;Z:0.4\n"
            "G0 X10 Y0 Z0.4\n"
            "G1 X20 Y0 E0.5\n"
            "EXCLUDE_OBJECT_END NAME=obj_A\n"
            "T1\n"
            "EXCLUDE_OBJECT_START NAME=obj_B\n"
            ";LAYER_CHANGE\n;Z:0.2\n"          # Z springt zurück → Nach Objekt drucken!
            ";TYPE:Top surface\n"
            "G0 X100 Y100 Z0.2\n"
            "G2 X100 Y100 I5 J0 Z0.3 E2.0\n"   # Helikaler Vollkreis
            "EXCLUDE_OBJECT_END NAME=obj_B\n",
            encoding="utf-8",
        )
        blob = gp.parse_gcode_to_binary(gcode)
        meta, pos, types, tools, layers = self._decode(blob)

        self.assertEqual(meta["arc_count"], 3)
        self.assertEqual(meta["print_sequence"], "by object")
        self.assertEqual(len(meta["layers"]), 3)
        self.assertEqual(meta["layers"][0]["object"], "obj_A")
        self.assertEqual(meta["layers"][2]["object"], "obj_B")
        self.assertAlmostEqual(meta["layers"][2]["z"], 0.2, places=3)
        # Bogen-Punkte des ersten G3 (Radius 10 um 0,0) müssen auf Kreis r = 10 liegen
        lay0_end = meta["layers"][0]["seg_end"]
        arc_mask = (types[0::2][:lay0_end] == 0)
        arc_pts = pos[:lay0_end][arc_mask].reshape(-1, 3)
        radii = np.hypot(arc_pts[:, 0], arc_pts[:, 1])
        self.assertTrue(np.allclose(radii, 10.0, atol=0.15))
        # Werkzeuge T0 & T1 vorhanden mit Header-Farben
        tool_map = {t["tool"]: t for t in meta["tools"]}
        self.assertEqual(tool_map[0]["color"], "#FF0000")
        self.assertEqual(tool_map[1]["color"], "#00AAFF")
        # Helikaler Vollkreis erreicht Z = 0.3
        self.assertAlmostEqual(meta["bbox"][1][2], 0.4, places=3)
        self.assertGreater(meta["extrude_seg_count"], 20)

    def test_large_gcode_over_30mb_with_arcs(self):
        big = self.root / "over_30mb.gcode"
        # Erzeuge eine > 31 MB G-Code-Datei mit gemischten G1 & G2/G3-Bahnen
        layer_lines = [";LAYER_CHANGE\n;Z:{z:.2f}\n;TYPE:Outer wall\nG0 X20 Y20 Z{z:.2f}\n"]
        body_block = []
        for i in range(180):
            y = 20.0 + (i % 90) * 1.0
            body_block.append(f"G1 X180.000 Y{y:.3f} E0.8000\n")
            if i % 6 == 0:
                body_block.append(f"G2 X182.000 Y{y+2:.3f} I0.000 J2.000 E0.1500\n")
            body_block.append(f"G1 X20.000 Y{y+0.5:.3f} E0.8000\n")
        one_layer = "".join(body_block)
        target_bytes = 31 * 1024 * 1024
        n_layers = max(2, target_bytes // len(one_layer) + 1)
        with open(big, "w", encoding="utf-8") as fh:
            fh.write("G21\nG90\nM83\n")
            for idx in range(n_layers):
                z = 0.2 * (idx + 1)
                fh.write(f";LAYER_CHANGE\n;Z:{z:.2f}\n;TYPE:Outer wall\nG0 X20 Y20 Z{z:.2f}\n")
                fh.write(one_layer)

        self.assertGreater(big.stat().st_size, 30 * 1024 * 1024)
        blob = gp.parse_gcode_to_binary(big)
        meta, _, _, _, _ = self._decode(blob)
        self.assertEqual(len(meta["layers"]), n_layers)
        self.assertGreater(meta["arc_count"], 1000)
        self.assertGreater(meta["seg_count"], 500000)

    def test_http_gcode_endpoint_caching_and_security(self):
        proj = self.root / "2027-01-02-test-gcode"
        out = proj / "out"
        out.mkdir(parents=True)
        (proj / "model.py").write_text("from build123d import *\npart = Box(10, 10, 10)\n", encoding="utf-8")
        (out / "test_pla_standard.gcode").write_text(
            "G21\nG90\nM83\n;LAYER_CHANGE\n;Z:0.2\n;TYPE:Outer wall\nG0 X10 Y10 Z0.2\nG1 X30 Y10 E1.0\n",
            encoding="utf-8",
        )

        # Direkter Cache-Test
        b1, p1 = gp.get_preview_binary(proj)
        self.assertEqual(p1.name, "test_pla_standard.gcode")
        cache_files = list((out / gp.CACHE_SUBDIR).glob("*.stpgc"))
        self.assertEqual(len(cache_files), 1)
        b2, _ = gp.get_preview_binary(proj)
        self.assertEqual(b1, b2)

        # State-Payload listet G-Codes
        state = ui_server.build_project_state(proj)
        self.assertEqual(len(state["gcodes"]), 1)
        self.assertEqual(state["gcodes"][0]["name"], "test_pla_standard.gcode")

        # HTTP-Endpunkt (ohne System-Proxy)
        server = ui_server.StudioServer(("127.0.0.1", 0), projects_dir=self.root)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            url = f"http://127.0.0.1:{port}/api/projects/{urllib.parse.quote(proj.name)}/gcode"
            with opener.open(url) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read()
                self.assertEqual(body[:4], b"STPG")
            # Path traversal muss abgelehnt werden
            bad_url = f"http://127.0.0.1:{port}/api/projects/{urllib.parse.quote(proj.name)}/gcode?file=../model.py"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(bad_url)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            server.stop_event.set()
            server.shutdown()
            server.server_close()


class PlateLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_transform_math_and_clearance_checks(self):
        # Rechteck 40x10x5 bei (100..140, 100..110, 0..5), Mitte (120, 105)
        tris = _box_tris(100, 100, 0, 40, 10, 5)
        moved = plate_layout.apply_transform_to_tris(tris, (120.0, 105.0), dx=20.0, dy=-10.0, rot_z_deg=90.0)
        pts = moved.reshape(-1, 3)
        # Nach 90° Rotation wird aus 40x10 -> 10x40, neues Zentrum (140, 95)
        self.assertAlmostEqual(float(pts[:, 0].max() - pts[:, 0].min()), 10.0, places=3)
        self.assertAlmostEqual(float(pts[:, 1].max() - pts[:, 1].min()), 40.0, places=3)
        self.assertAlmostEqual(float(0.5 * (pts[:, 0].min() + pts[:, 0].max())), 140.0, places=3)
        self.assertAlmostEqual(float(0.5 * (pts[:, 1].min() + pts[:, 1].max())), 95.0, places=3)

        # Freigängigkeitsprüfung: Abstand 15 mm → bei by_layer OK, bei by_object (min 32 mm) Warnung
        objs = [
            {"key": "a", "name": "A", "base_bbox": [[60, 100, 0], [80, 120, 5]], "base_center_xy": [70, 110], "transform": {"dx": 0, "dy": 0, "rot_z": 0}},
            {"key": "b", "name": "B", "base_bbox": [[95, 100, 0], [115, 120, 5]], "base_center_xy": [105, 110], "transform": {"dx": 0, "dy": 0, "rot_z": 0}},
        ]
        cl_layer = plate_layout.check_plate_clearance(objs, {"x": 260, "y": 260}, [250, 250], by_object=False, clearance_radius_mm=32.0)
        self.assertTrue(cl_layer["ok"])
        cl_obj = plate_layout.check_plate_clearance(objs, {"x": 260, "y": 260}, [250, 250], by_object=True, clearance_radius_mm=32.0)
        self.assertFalse(cl_obj["ok"])
        self.assertEqual(len(cl_obj["clearance_issues"]), 1)

        # Ausserhalb des Betts
        objs[1]["transform"]["dx"] = 180.0
        cl_oob = plate_layout.check_plate_clearance(objs, {"x": 260, "y": 260}, [250, 250], by_object=False)
        self.assertIn("b", cl_oob["out_of_bounds"])

    def test_saved_plate_layout_applied_during_slice_and_http_api(self):
        proj = self.root / "2027-01-02-plate-import-3mf"
        proj.mkdir()
        objects = [
            {
                "name": "links",
                "extruder": 1,
                "settings": {},
                "parts": [{"name": "links", "tris": _box_tris(60, 100, 0, 30, 10, 5), "extruder": 1}],
            },
            {
                "name": "rechts",
                "extruder": 1,
                "settings": {"top_shell_layers": "0"},
                "parts": [{"name": "rechts", "tris": _box_tris(120, 100, 0, 30, 10, 5), "extruder": 1}],
            },
        ]
        threemf.write_multiobject_3mf(proj / "pair.3mf", objects)

        # 1. HTTP-API: state, POST /plate, DELETE /plate, Origin-Check, POST /slice
        server = ui_server.StudioServer(("127.0.0.1", 0), projects_dir=self.root)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}/api/projects/{urllib.parse.quote(proj.name)}"
        try:
            with opener.open(base + "/state") as resp:
                st = json.load(resp)
            self.assertTrue(st["plate"]["supported"])
            self.assertEqual(len(st["plate"]["objects"]), 2)
            key_r = st["plate"]["objects"][1]["key"]
            base_cx_r, base_cy_r = st["plate"]["objects"][1]["base_center_xy"]

            # Layout speichern: rechtes Objekt um dx=+25, dy=-15, rot_z=90 + by object
            layout_req = urllib.request.Request(
                base + "/plate",
                json.dumps({
                    "print_sequence": "by object",
                    "quality": "fein",
                    "objects": {key_r: {"dx": 25.0, "dy": -15.0, "rot_z": 90.0}},
                }).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            with opener.open(layout_req) as resp:
                self.assertEqual(resp.status, 200)
                saved = json.load(resp)
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["layout"]["print_sequence"], "by object")

            # Fremde Origin muss 403 geben
            bad_req = urllib.request.Request(
                base + "/plate",
                b"{}",
                {"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(bad_req)
            self.assertEqual(ctx.exception.code, 403)

            # 2. Slice über HTTP (mit gemocktem Slicer): muss verschobene + um 90° gedrehte 3MF erhalten!
            captured = {}

            def fake_slice_model(model, fil_files, quality, filament_ids=None, outdir=None, timeout=900, drucker=None, process_overrides=None):
                captured["model_data"] = import3mf.read_3mf(Path(model))
                captured["quality"] = quality
                captured["overrides"] = dict(process_overrides or {})
                gcode = Path(outdir) / "plate_1.gcode"
                gcode.write_text(
                    "; estimated printing time (normal mode) = 4m 0s\n"
                    "; total filament used [g] = 3.1\n"
                    "; filament_type = PLA\n"
                    "M104 S210\nM140 S60\nT0\nG1 X50 Y50 E1\n",
                    encoding="utf-8",
                )
                return {"gcode": str(gcode), "dropped_options": []}

            with (
                patch.object(jobs, "project_dir", return_value=proj),
                patch.object(mesh_edit, "project_dir", return_value=proj),
                patch.object(jobs, "project_printer", return_value="hi"),
                patch.object(mesh_edit, "project_printer", return_value="hi"),
                patch.object(jobs.Moonraker, "cfs", return_value={"connected": False, "slots": []}),
                patch.object(jobs, "filament_file", side_effect=lambda p, c, w, d: str(self.root / "pla.json")),
                patch.object(slicer, "slicer_cfg", return_value={"catalog": {}, "filament": {"pla": "PLA"}}),
                patch.object(jobs, "slice_model", side_effect=fake_slice_model),
                patch.object(jobs, "_freigeben", return_value="tok123"),
            ):
                slice_req = urllib.request.Request(
                    base + "/slice",
                    json.dumps({"print_sequence": "by object"}).encode("utf-8"),
                    {"Content-Type": "application/json"},
                )
                with opener.open(slice_req) as resp:
                    self.assertEqual(resp.status, 200)
                    sres = json.load(resp)
                self.assertTrue(sres["ok"])
                self.assertEqual(sres["slice"]["print_sequence"], "by object")
                self.assertEqual(captured["quality"], "fein")
                self.assertEqual(captured["overrides"]["print_sequence"], "by object")

                # Rechtes Objekt muss 90° gedreht (10x30 statt 30x10) und um (+25, -15) verschoben sein
                b_right = captured["model_data"]["bodies"][1]
                pts = b_right["tris"].reshape(-1, 3)
                self.assertAlmostEqual(float(pts[:, 0].max() - pts[:, 0].min()), 10.0, places=2)
                self.assertAlmostEqual(float(pts[:, 1].max() - pts[:, 1].min()), 30.0, places=2)
                self.assertAlmostEqual(float(0.5 * (pts[:, 0].min() + pts[:, 0].max())), base_cx_r + 25.0, places=2)
                self.assertAlmostEqual(float(0.5 * (pts[:, 1].min() + pts[:, 1].max())), base_cy_r - 15.0, places=2)
                self.assertEqual(b_right["settings"]["top_shell_layers"], "0")

            # DELETE /plate setzt Layout zurück
            del_req = urllib.request.Request(base + "/plate", method="DELETE")
            with opener.open(del_req) as resp:
                self.assertEqual(resp.status, 200)
            self.assertFalse(plate_layout.layout_path(proj).exists())
        finally:
            server.stop_event.set()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Leser für OrcaSlicer-Profile (.opc): python tests/test_orca_opc.py"""
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from slicetheprompt.orca_opc import OpcFile  # noqa: E402


def s(t):
    return struct.pack("<Q", len(t.encode())) + t.encode()


def tail(inherits):
    """Rest eines Eintrags: inherits, includes, description, instantiation, setting_id, filament_id, renamed_from."""
    return s(inherits) + struct.pack("<Q", 0) + s("") + s("true") + s("id") + s("") + struct.pack("<Q", 0)


def test_synthetic():
    keys = [("layer_height", 1), ("nozzle_diameter", 0x4001), ("ironing_type", 9), ("wall_loops", 2),
            ("width", 5), ("area", 0x4006), ("flag", 8), ("gcode", 3), ("density", 4),
            ("z_hop_types", 0x4009), ("wipe", 0x4008), ("retract", 0x4001), ("temp", 0x4002), ("mesh_min", 6)]
    b = b"ZCRO" + struct.pack("<IQQ", 2, 0, 0) + s("Test") + s("1.0") + struct.pack("<Q", len(keys))
    b += b"".join(s(k) for k, _ in keys) + struct.pack("<Q", len(keys)) + b"".join(struct.pack("<H", t) for _, t in keys)
    b += struct.pack("<Q", 2) + s("") + s("no ironing")
    vals = [struct.pack("<d", 0.2), struct.pack("<Qd", 1, 0.4), struct.pack("<iH", 0, 1), struct.pack("<i", 2),
            struct.pack("<dB", 105, 1), struct.pack("<Q4d", 2, 0, 0, 250, 0), b"\x01", s("G28"), struct.pack("<d", 15),
            struct.pack("<IHHi", 2, 1, 0, 0x7FFFFFFF), struct.pack("<QB", 1, 255), struct.pack("<Qd", 1, float("nan")),
            struct.pack("<Qi", 1, 0x7FFFFFFF), struct.pack("<2d", 0, 250)]
    b += s("P") + s("process/P.json") + struct.pack("<I", len(vals))
    b += b"".join(struct.pack("<H", i) + v for i, v in enumerate(vals))
    b += tail("")
    # Kind erbt alles von P und ändert nur layer_height
    b += s("Kind") + s("process/Kind.json") + struct.pack("<IHd", 1, 0, 0.28) + tail("P")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "t.opc"
        p.write_bytes(b)
        f = OpcFile(p)
        assert f.names("process") == ["Kind", "P"]
        got = f.preset("process", "P")
        kind = f.preset("process", "Kind")
    want = {"layer_height": "0.2", "nozzle_diameter": ["0.4"], "ironing_type": "no ironing", "wall_loops": "2",
            "width": "105%", "area": ["0x0", "250x0"], "flag": "1", "gcode": "G28", "density": "15%",
            "z_hop_types": ["no ironing", "nil"], "wipe": ["nil"], "retract": ["nil"], "temp": ["nil"], "mesh_min": "0,250"}
    assert {k: got[k] for k in want} == want, got
    assert {k: kind[k] for k in want} == {**want, "layer_height": "0.28"}, kind
    assert kind["name"] == "Kind" and kind["inherits"] == ""


if __name__ == "__main__":
    test_synthetic()
    print("ok test_synthetic")

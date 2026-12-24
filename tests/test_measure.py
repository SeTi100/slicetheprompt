"""Tests der Mess-Bausteine (lib/measure.py) an echten Körpern mit bekannten Massen.
python -m pytest tests  (oder direkt ausführen)."""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from build123d import (Align, Axis, Box, BuildPart, Compound, Cylinder, Mode, Plane, Polygon, Pos, Rot,  # noqa: E402
                       extrude, fillet, mirror)

from lib import parts  # noqa: E402
from lib.gears import gear_face, zahnmasse  # noqa: E402
from lib.measure import find_holes, gaps_along, section_size  # noqa: E402
from slicetheprompt.libref import lib_reference  # noqa: E402

C = (Align.CENTER, Align.CENTER, Align.MIN)


def nah(ist, soll, tol=1e-3):
    ist, soll = (tuple(v) if isinstance(v, (tuple, list)) else (v,) for v in (ist, soll))
    assert len(ist) == len(soll) and all(abs(a - b) <= tol for a, b in zip(ist, soll)), f"{ist} statt {soll}"


def wirft(fn):
    try:
        fn()
    except ValueError:
        return
    raise AssertionError("ValueError erwartet")


# ---------------------------------------------------------------- gaps_along

def test_gaps_pocket_and_open_ends():
    dose = Box(60, 40, 20, align=C) - Pos(5, 0, 3) * Box(40, 30, 20, align=C)
    (g,) = gaps_along(dose, (0, 0, 10), "X")
    nah(g, (-15, 25))
    (g,) = gaps_along(dose, (0, 0, 10), "y")
    nah(g, (-15, 15))
    assert gaps_along(dose, (0, 0, 10), "Z") == []          # oben offen: kein Material auf beiden Seiten
    assert gaps_along(dose, (0, 0, 1), "X") == []           # voller Boden
    assert gaps_along(dose, (0, 0, 50), "X") == []          # daneben


def test_gaps_start_point_does_not_matter():
    kamm = Box(50, 10, 10, align=C)
    for x in (-15, 0, 15):
        kamm -= Pos(x, 0, 2) * Box(3, 12, 10, align=C)
    soll = [(-16.5, -13.5), (-1.5, 1.5), (13.5, 16.5)]
    for x in (-100, 0, 7, 300):                             # Start aussen, im Spalt, im Material
        g = gaps_along(kamm, (x, 0, 6), Axis.X)
        assert len(g) == 3
        for a, b in zip(g, soll):
            nah(a, b)


def test_gaps_between_bodies_bore_and_diagonal():
    zwei = Compound(children=[Box(10, 10, 10, align=C), Pos(10.4, 0, 0) * Box(10, 10, 10, align=C)])
    (g,) = gaps_along(zwei, (0, 0, 5), "X")
    nah(g, (5, 5.4))
    rohr = Cylinder(10, 20, align=C) - Cylinder(6, 20, align=C)
    (g,) = gaps_along(rohr, (0, 0, 10), (1, 1, 0))
    nah(g, (-6, 6))
    (g,) = gaps_along(rohr, (0, 3, 10), "X")                # neben der Mitte: Sehne
    nah(g[1] - g[0], 2 * math.sqrt(36 - 9))
    (g,) = gaps_along(Rot(0, 0, 30) * zwei, (0, 0, 5), (math.cos(math.pi / 6), 0.5, 0))
    nah(g, (5, 5.4))


def test_gaps_bad_axis():
    b = Box(1, 1, 1)
    wirft(lambda: gaps_along(b, (0, 0, 0), "Q"))
    wirft(lambda: gaps_along(b, (0, 0, 0), (0, 0, 0)))


# ---------------------------------------------------------------- find_holes

def test_holes_all_axes():
    p = Box(60, 40, 20, align=C)
    p -= Pos(-20, 10, 0) * Cylinder(1.6, 20, align=C)
    p -= Pos(20, 10, 0) * Cylinder(1.6, 20, align=C)
    p -= Pos(0, -10, 10) * Rot(0, 90, 0) * Cylinder(2.5, 60)
    p -= Pos(0, 10, 10) * Rot(90, 0, 0) * Cylinder(3, 20)   # Sackloch von +Y: y = 0 … 20
    h = find_holes(p)
    assert [(x["achse"], x["d"]) for x in h] == [("Z", 3.2), ("Z", 3.2), ("X", 5.0), ("Y", 6.0)], h
    nah(h[0]["mitte"], (-20, 10, 10))
    nah(h[1]["mitte"], (20, 10, 10))
    nah(math.dist(h[0]["mitte"], h[1]["mitte"]), 40)
    nah(h[2]["mitte"], (0, -10, 10))
    nah(h[3]["mitte"], (0, 10, 10))
    assert len(find_holes(p, 3.2)) == 2 and len(find_holes(p, 5.03)) == 1 and find_holes(p, 4) == []


def test_holes_oblique_rotated_mirrored():
    p = Box(40, 40, 10) - Pos(8, 0, 0) * Cylinder(2, 10)
    q = Pos(5, 6, 7) * Rot(0, 30, 0) * p
    (h,) = find_holes(q)
    nah(h["achse"], (0.5, 0, math.cos(math.pi / 6)))
    nah(h["mitte"], (5 + 8 * math.cos(math.pi / 6), 6, 7 - 4))
    nah(h["d"], 4)
    (h,) = find_holes(mirror(p, about=Plane.YZ))
    assert h["achse"] == "Z"
    nah(h["mitte"], (-8, 0, 0))


def test_holes_ignore_outside_fillets_slots():
    p = Box(60, 40, 10, align=C) - Pos(0, 0, 2) * fillet(Box(50, 30, 10, align=C).edges().filter_by(Axis.Z), 4)
    p += Cylinder(5, 10, align=C)                           # Zapfen: aussen rund
    p -= Pos(18, 0, 0) * parts.slot_cut(6, 3, 10)
    assert find_holes(p) == []
    p -= Cylinder(1.5, 10, align=C)
    assert [h["d"] for h in find_holes(p)] == [3.0]


def test_holes_split_teardrop_open_and_two_walls():
    halb = Box(20, 20, 10, align=C) - Cylinder(3, 10, align=C)
    links = halb & Pos(-10, 0, 0) * Box(20, 20, 10, align=C)
    rechts = halb & Pos(10, 0, 0) * Box(20, 20, 10, align=C)
    (h,) = find_holes(Compound(children=[links, rechts]))   # zwei halbe Lochwände = ein Loch
    nah(h["mitte"], (0, 0, 5))
    assert find_holes(links) == []                          # halbe Rinne ist kein Loch
    r, s = 3, 3 / math.sqrt(2)
    spitze = Polygon((-s, s), (0, r * math.sqrt(2)), (s, s), (0, 0), align=None)
    tropfen = Box(20, 20, 10, align=C) - Cylinder(r, 10, align=C) - Pos(0, 0, 5) * extrude(spitze, 5, both=True)
    (h,) = find_holes(tropfen)
    nah(h["d"], 6)
    clip = Box(20, 20, 10, align=C) - Pos(8, 0, 0) * Cylinder(4, 10, align=C)
    (h,) = find_holes(clip)                                 # seitlich offen, 240° stehen noch
    nah(h["mitte"], (8, 0, 5))
    u = Box(40, 20, 20, align=C) - Pos(0, 0, 3) * Box(30, 20, 20, align=C)
    u -= Pos(0, 0, 12) * Rot(0, 90, 0) * Cylinder(2, 40)
    h = find_holes(u)
    assert len(h) == 2
    nah(h[0]["mitte"], (-17.5, 0, 12))
    nah(h[1]["mitte"], (17.5, 0, 12))


def test_holes_from_lib_parts():
    p = Box(30, 30, 10, align=C) - parts.counterbore_cut("M3", 10)
    p = parts.bottom_chamfer(p)
    d_loch, d_kopf = parts.hole_d(parts.SCREW_CLEARANCE["M3"]), parts.hole_d(parts.HEAD_D["M3"] + 0.6)
    assert [h["d"] for h in find_holes(p)] == [round(d_loch, 4), round(d_kopf, 4)]
    assert len(find_holes(p, d_loch)) == 1


def test_builder_mode_part():
    with BuildPart() as bp:
        Box(20, 20, 10, align=C)
        Cylinder(2, 10, align=C, mode=Mode.SUBTRACT)
    assert len(find_holes(bp)) == 1
    nah(gaps_along(bp, (0, 0, 5), "X")[0], (-2, 2))
    nah(section_size(bp, 5)["b"], 20)


# ---------------------------------------------------------------- section_size

def test_section_round_flat_ring_and_near():
    p = Box(80, 40, 4, align=C) + Pos(20, 0, 0) * Cylinder(6, 20, align=C)
    p += Pos(-20, 0, 0) * (Cylinder(10, 20, align=C) - Cylinder(7, 20, align=C))
    p += Pos(-20, 0, 0) * Cylinder(2, 20, align=C)
    nah(list(section_size(p, 10, near=(20, 0)).values()), (12, 12, 12))
    nah(section_size(p, 10, near=(24, 40))["d"], 12)        # ausserhalb: nächste Kontur
    nah(section_size(p, 10, near=(-20, 8))["d"], 20)        # Ring: Aussen-Ø, nicht die Bohrung
    nah(section_size(p, 10, near=(-20, 0))["d"], 4)         # Stift im Ring
    s = section_size(p, 2, near=(20, 0))                    # Platte
    nah((s["b"], s["h"], s["d"]), (80, 40, math.hypot(80, 40)))


def test_section_d_shaft_cone_gear():
    welle = Cylinder(5, 20, align=C) - Pos(9, 0, 0) * Box(10, 20, 20, align=C)      # Abflachung bei x = 4
    for w in (0, 17):
        s = section_size(Rot(0, 0, w) * welle, 10)
        nah(s["d"], 10)
    s = section_size(welle, 10)
    nah((s["b"], s["h"]), (9, 10))
    nah(section_size(Rot(0, 0, 33) * Cylinder(50, 5, align=C), 2)["b"], 100)
    zm = zahnmasse(16, 1.0)
    rad = extrude(gear_face(16, 1.0, zm["r_kopf"], zm["r_fuss"], zm["s"]), amount=5)
    nah(section_size(rad, 2)["d"], 2 * zm["r_kopf"], 0.01)


def test_section_without_material():
    rohr = Cylinder(10, 5, align=C) - Cylinder(8, 5, align=C)
    nah(section_size(rohr, 2)["d"], 20)
    wirft(lambda: section_size(rohr, 6))
    wirft(lambda: section_size(rohr, -1))


# ---------------------------------------------------------------- Übersicht

def test_listed_in_bausteine():
    ref = lib_reference()["lib.measure"]
    assert [s.split("(")[0] for s in ref] == ["gaps_along", "find_holes", "section_size"]
    assert all(" – " in s for s in ref)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

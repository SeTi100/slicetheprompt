"""Ist-Masse am fertigen Körper messen (build123d), z. B. für `checks` in model.py.

Einbinden:
    from lib.measure import *
    checks = {"Spalt": (gap[1] - gap[0], 0.4, 0.05)}      # gap = gaps_along(part, (0, 0, 5), "X")[0]

Alle Masse in mm, alle Orte in Modellkoordinaten.
"""

from __future__ import annotations

import math

from build123d import Pos, Rectangle, Vector
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepTools import BRepTools
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.gp import gp_Lin
from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
from OCP.TopAbs import TopAbs_REVERSED

__all__ = ["gaps_along", "find_holes", "section_size"]

_EPS = 1e-4                       # Lagen/Längen darunter gelten als gleich
_HOLE_MIN_DEG = 190.0             # Langloch-Enden (180°) und Innenrundungen (90°) sind keine Löcher
_HOLE_D_TOL = 0.05                # Toleranz beim Filtern nach d
_ACHSEN = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}


def _unwrap(p):
    return p.part if hasattr(p, "part") and not hasattr(p, "volume") else p


def _richtung(achse) -> Vector:
    """'X'/'Y'/'Z', build123d-Axis oder Vektor → Einheitsvektor."""
    if isinstance(achse, str):
        if achse.upper() not in _ACHSEN:
            raise ValueError(f"Achse '{achse}' unbekannt – 'X', 'Y', 'Z' oder Vektor angeben")
        return Vector(*_ACHSEN[achse.upper()])
    v = Vector(getattr(achse, "direction", achse))
    if v.length < 1e-9:
        raise ValueError("Achse hat die Länge 0")
    return v.normalized()


def _rund(x: float) -> float:
    return round(float(x), 4) + 0.0          # + 0.0: aus -0.0 wird 0.0


# ---------------------------------------------------------------- Spalte

def gaps_along(part, punkt, achse) -> list[tuple[float, float]]:
    """Freie Strecken [(von, bis), …] zwischen Material auf der Geraden durch `punkt` in Richtung `achse`
    ('X', 'Y', 'Z' oder Vektor) – für Spalt, Kanal, Innenmass, Öffnung; Mass = bis - von.

    von/bis sind Koordinaten entlang der Achse (bei 'X' also x-Werte), aufsteigend. Nur Strecken mit Material
    auf beiden Seiten zählen; nach aussen offene Enden nicht. Kein Spalt: leere Liste. Bei runden
    Innenformen muss die Gerade durch die Mitte gehen, sonst misst sie eine Sehne. Die Gerade nicht genau in
    eine Fläche legen (die Fläche selbst zählt als Material)."""
    p = _unwrap(part)
    r = _richtung(achse)
    start = Vector(punkt)
    t0 = start.dot(r)
    solids = p.solids()
    if not solids:
        raise ValueError("gaps_along: part enthält keinen Volumenkörper")

    schnitt = IntCurvesFace_ShapeIntersector()
    schnitt.Load(p.wrapped, 1e-6)
    schnitt.Perform(gp_Lin(start.to_pnt(), r.to_dir()), -math.inf, math.inf)
    ts: list[float] = []
    for t in sorted(schnitt.WParameter(i) for i in range(1, schnitt.NbPnt() + 1)):
        if not ts or t - ts[-1] > _EPS:
            ts.append(t)

    material = [any(s.is_inside(start + r * ((a + b) / 2)) for s in solids) for a, b in zip(ts, ts[1:])]
    if True not in material:
        return []
    erste, letzte = material.index(True), len(material) - 1 - material[::-1].index(True)
    out: list[tuple[float, float]] = []
    offen = None
    for i in range(erste, letzte + 1):
        if not material[i]:
            offen = ts[i] if offen is None else offen
        elif offen is not None:
            out.append((_rund(t0 + offen), _rund(t0 + ts[i])))
            offen = None
    return out


# ---------------------------------------------------------------- Löcher

def _zylinder_innen(face) -> dict | None:
    """Daten einer nach innen gewölbten Zylinderfläche (Lochwand), sonst None."""
    flaeche = BRepAdaptor_Surface(face.wrapped)
    if flaeche.GetType() != GeomAbs_Cylinder:
        return None
    zyl = flaeche.Cylinder()
    lage = zyl.Position()
    # Die Flächennormale zeigt vom Material weg: bei einer Lochwand zur Achse hin
    if lage.Direct() == (face.wrapped.Orientation() != TopAbs_REVERSED):
        return None
    u0, u1, v0, v1 = BRepTools.UVBounds_s(face.wrapped)
    ort = Vector(lage.Location())
    r = Vector(lage.Direction())
    # Richtung eindeutig machen, damit Teilflächen desselben Lochs zusammenfinden
    erste = next(c for c in (r.Z, r.Y, r.X) if abs(c) > 1e-6)
    achse = r if erste > 0 else r * -1
    enden = sorted((ort + r * v).dot(achse) for v in (v0, v1))
    return {"r": zyl.Radius(), "achse": achse, "fuss": ort - achse * ort.dot(achse), "von": enden[0], "bis": enden[1],
            "x": Vector(lage.XDirection()), "y": Vector(lage.YDirection()), "u": (u0, u1)}


def _winkel_abdeckung(flaechen: list[dict]) -> float:
    """Von den Flächen zusammen abgedeckter Winkel um die gemeinsame Achse in Grad."""
    achse = flaechen[0]["achse"]
    ex = flaechen[0]["x"]
    ey = achse.cross(ex)
    bereiche = []
    for f in flaechen:
        spanne = f["u"][1] - f["u"][0]
        if spanne >= 2 * math.pi - 1e-6:
            return 360.0
        # Anfang so wählen, dass der Bereich gegen den Uhrzeigersinn um `achse` läuft
        u = f["u"][0] if f["x"].cross(f["y"]).dot(achse) > 0 else f["u"][1]
        v = f["x"] * math.cos(u) + f["y"] * math.sin(u)
        a = math.atan2(v.dot(ey), v.dot(ex)) % (2 * math.pi)
        bereiche.append((a, min(a + spanne, 2 * math.pi)))
        if a + spanne > 2 * math.pi:
            bereiche.append((0.0, a + spanne - 2 * math.pi))
    summe, ende = 0.0, 0.0
    for a, b in sorted(bereiche):
        summe += max(0.0, b - max(a, ende))
        ende = max(ende, b)
    return math.degrees(summe)


def find_holes(part, d=None) -> list[dict]:
    """Runde Löcher als [{achse, d, mitte}, …] in jeder Richtung – für Loch-Ø und Lochabstand
    (Abstand der `mitte`-Punkte). Mit `d` nur Löcher dieses modellierten Durchmessers (± 0,05 mm).

    achse: 'X', 'Y', 'Z' oder bei schrägen Löchern der Einheitsvektor. mitte: Mitte der zylindrischen Wand auf
    der Lochachse. `d` ist das Mass im Modell, also inklusive Zugabe: find_holes(part, hole_d(3.2)).
    Eine Senkung für den Zylinderkopf ist ein eigener Eintrag; geht ein Loch durch zwei getrennte Wände, gibt
    es je Wand einen. Tropfenlöcher und seitlich offene Löcher zählen, solange über die Hälfte des
    Umfangs steht; Langlöcher, Innenrundungen und Kegel nicht."""
    gruppen: list[list[dict]] = []           # gleiche Achse, gleicher Radius
    for face in _unwrap(part).faces():
        z = _zylinder_innen(face)
        if z is None:
            continue
        for g in gruppen:
            if (abs(g[0]["r"] - z["r"]) < _EPS and (g[0]["achse"] - z["achse"]).length < 1e-5
                    and (g[0]["fuss"] - z["fuss"]).length < 1e-3):
                g.append(z)
                break
        else:
            gruppen.append([z])

    out = []
    for g in gruppen:
        abschnitte: list[list[dict]] = []    # entlang der Achse zusammenhängend
        ende = -math.inf
        for z in sorted(g, key=lambda f: f["von"]):
            if z["von"] > ende + 1e-3:
                abschnitte.append([])
            abschnitte[-1].append(z)
            ende = max(ende, z["bis"])
        for teil in abschnitte:
            dm = 2 * teil[0]["r"]
            if _winkel_abdeckung(teil) < _HOLE_MIN_DEG or (d is not None and abs(dm - d) > _HOLE_D_TOL):
                continue
            achse = teil[0]["achse"]
            m = teil[0]["fuss"] + achse * ((teil[0]["von"] + max(f["bis"] for f in teil)) / 2)
            name = next((n for n, v in _ACHSEN.items() if (achse - Vector(*v)).length < 1e-5), None)
            out.append({"achse": name or tuple(round(c, 6) + 0.0 for c in achse), "d": _rund(dm),
                        "mitte": tuple(_rund(c) for c in m)})
    return sorted(out, key=lambda h: (h["d"], h["mitte"]))


# ---------------------------------------------------------------- Aussenkontur

def _umkreis_d(punkte: list[tuple[float, float]]) -> float:
    """Durchmesser des kleinsten Kreises, der alle Punkte enthält (Welzl, schrittweise)."""
    import random

    pts = list(punkte)
    random.Random(0).shuffle(pts)

    def zwei(a, b):
        return (a[0] + b[0]) / 2, (a[1] + b[1]) / 2, math.dist(a, b) / 2

    def drei(a, b, c):
        bx, by, cx, cy = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
        det = 2 * (bx * cy - by * cx)
        if abs(det) < 1e-12:                 # auf einer Geraden
            return max(zwei(a, b), zwei(a, c), zwei(b, c), key=lambda k: k[2])
        b2, c2 = bx * bx + by * by, cx * cx + cy * cy
        x, y = (cy * b2 - by * c2) / det, (bx * c2 - cx * b2) / det
        return a[0] + x, a[1] + y, math.hypot(x, y)

    def drin(k, p):
        return math.dist(k[:2], p) <= k[2] + 1e-7

    kreis = (*pts[0], 0.0)
    for i, p in enumerate(pts):
        if drin(kreis, p):
            continue
        kreis = (*p, 0.0)
        for j, q in enumerate(pts[:i]):
            if drin(kreis, q):
                continue
            kreis = zwei(p, q)
            for s in pts[:j]:
                if not drin(kreis, s):
                    kreis = drei(p, q, s)
    return 2 * kreis[2]


def section_size(part, z, near=(0, 0)) -> dict:
    """Aussenmasse {d, b, h} der Kontur, die der Schnitt in Höhe `z` beim Punkt `near` = (x, y) zeigt – für
    Aussen-Ø, Radius (d / 2) und Breite von Zapfen, Rippe, Ring. b = Breite in X, h = Breite in Y.

    d ist der Durchmesser des kleinsten umschliessenden Kreises: bei runden Teilen (auch mit Abflachung) der
    Aussen-Ø, beim Zahnrad der Kopfkreis, beim Rechteck die Diagonale. Gewählt wird die Schnittfläche, in der
    `near` liegt, sonst die nächstgelegene; Löcher darin zählen nicht (→ find_holes, gaps_along).
    `z` nicht genau auf eine Stufe legen, sondern knapp darüber oder darunter. Ohne Material: ValueError."""
    p = _unwrap(part)
    bb = p.bounding_box()
    ebene = Pos(bb.center().X, bb.center().Y, z) * Rectangle(bb.size.X + 2, bb.size.Y + 2)
    flaechen = []
    if bb.min.Z - 1e-6 <= z <= bb.max.Z + 1e-6:
        for s in p.solids():
            schnitt = s & ebene
            if schnitt is not None:
                flaechen += list(schnitt.faces())
    if not flaechen:
        raise ValueError(f"Bei z = {z} ist kein Material (Teil: z = {bb.min.Z:.2f} … {bb.max.Z:.2f})")
    ort = Vector(near[0], near[1], z)
    kontur = min(flaechen, key=lambda f: f.distance_to(ort)).outer_wire()
    punkte = []
    for e in kontur.edges():
        n = 1 if e.geom_type.name == "LINE" else 360
        punkte += [(q.X, q.Y) for q in (e.position_at(i / n) for i in range(n + 1))]
    kbb = kontur.bounding_box()
    return {"d": _rund(_umkreis_d(punkte)), "b": _rund(kbb.size.X), "h": _rund(kbb.size.Y)}

"""Tests für den Z-Buffer-Renderer in slicetheprompt/render.py."""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np

from slicetheprompt.render import (
    _camera_basis,
    _extract_feature_edges,
    _render_view,
    render,
)
from slicetheprompt.stlio import face_normals


def _box_tris(x0: float, y0: float, z0: float, x1: float, y1: float, z1: float) -> np.ndarray:
    """Erzeugt 12 Dreiecke (nach außen orientiert) für einen achsenparallelen Quader."""
    v = np.array(
        [
            [x0, y0, z0],  # 0
            [x1, y0, z0],  # 1
            [x1, y1, z0],  # 2
            [x0, y1, z0],  # 3
            [x0, y0, z1],  # 4
            [x1, y0, z1],  # 5
            [x1, y1, z1],  # 6
            [x0, y1, z1],  # 7
        ],
        dtype=np.float64,
    )
    idx = [
        (0, 2, 1), (0, 3, 2),  # -Z
        (4, 5, 6), (4, 6, 7),  # +Z
        (0, 1, 5), (0, 5, 4),  # -Y
        (2, 3, 7), (2, 7, 6),  # +Y
        (0, 4, 7), (0, 7, 3),  # -X
        (1, 2, 6), (1, 6, 5),  # +X
    ]
    return v[np.array(idx)]


def test_feature_edges_ignore_coplanar_diagonals() -> None:
    """Ein Quader hat genau 12 echte Kanten – keine 6 internen Flächendiagonalen."""
    tris = _box_tris(0, 0, 0, 20, 10, 5)
    norms = face_normals(tris)
    edges = _extract_feature_edges(tris, norms, angle_deg=24.0)
    assert len(edges) == 12, f"Erwartet 12 Quaderkanten, erhalten {len(edges)}"


def test_zbuffer_no_backface_poke_through() -> None:
    """Dünne Platte vor dunkler Rückplatte: vordere Farbe darf nie von der Rückseite übermalt werden."""
    front = _box_tris(-30, -2, -15, 30, 0, 15)   # helles Rot vorne (-Y)
    back = _box_tris(-30, 0.5, -15, 30, 2.5, 15)  # dunkles Blau dahinter (+Y)
    tris = np.concatenate([front, back], axis=0)
    norms = face_normals(tris)
    base = np.vstack([
        np.tile([0.9, 0.2, 0.2], (len(front), 1)),
        np.tile([0.1, 0.2, 0.9], (len(back), 1)),
    ])
    centre = np.array([0.0, 0.25, 0.0])
    img = _render_view(
        tris,
        norms,
        base,
        np.empty((0, 2, 3)),
        [],
        centre,
        half=35.0,
        elev=0.0,
        azim=-90.0,  # Blick von -Y -> nur rote Vorderseite sichtbar
        out_px=120,
        ssaa=1,
    )
    # Mitte der Platte muss eindeutig rot sein (R >> B), kein blaues Durchscheinen
    patch = img[45:75, 30:90]
    assert float(patch[..., 0].mean()) > 0.65, "Vorderseite nicht korrekt gerendert"
    assert float(patch[..., 2].max()) < 0.35, "Rückseite schlägt durch Vorderseite durch"


def test_render_single_multicolor_and_ghost() -> None:
    """render() funktioniert für Einzelteil (ndarray), Mehrfarbig und Baugruppe mit Geist."""
    box1 = _box_tris(0, 0, 0, 20, 15, 8)
    box2 = _box_tris(5, 3, 8, 15, 12, 12)
    ghost = _box_tris(-2, -2, 0, 22, 17, 14)

    with tempfile.TemporaryDirectory() as tmp:
        p1 = render(box1, Path(tmp) / "single.png", title="Einzel", bed={"x": 260, "y": 260})
        assert p1.is_file() and p1.stat().st_size > 10_000

        p2 = render(
            [
                (box1, "#4682B4", "basis"),
                (box2, "#E8E8E8", "deckel"),
                (ghost, (0.3, 0.8, 0.4, 0.2), "huelle (Geist)"),
            ],
            Path(tmp) / "multi.png",
            title="Baugruppe",
        )
        assert p2.is_file() and p2.stat().st_size > 10_000


def test_camera_basis_orthonormal() -> None:
    for elev, azim in [(25, -55), (0, -90), (0, 0), (90, -90)]:
        r, u, c = _camera_basis(elev, azim)
        M = np.stack([r, u, c], axis=0)
        assert np.allclose(M @ M.T, np.eye(3), atol=1e-12)


if __name__ == "__main__":
    test_camera_basis_orthonormal()
    test_feature_edges_ignore_coplanar_diagonals()
    test_zbuffer_no_backface_poke_through()
    test_render_single_multicolor_and_ghost()
    print("test_render: alle Tests bestanden.")

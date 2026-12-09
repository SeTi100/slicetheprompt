"""Vier Ansichten eines (mehrfarbigen) Netzes als PNG (Z-Buffer-Rasterizer, ohne Bildschirm)."""

from __future__ import annotations

import os
from pathlib import Path

from .config import STATE_DIR

_MPL_DIR = STATE_DIR / "matplotlib"
_MPL_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MPLCONFIGDIR", str(_MPL_DIR))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.colors import to_rgba  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from .stlio import face_areas, face_normals  # noqa: E402

VIEWS = [
    ("Isometrie", 25, -55),
    ("Vorne (−Y)", 0, -90),
    ("Rechts (+X)", 0, 0),
    ("Oben (+Z)", 90, -90),
]

_BG_RGB = np.array([0.975, 0.978, 0.985], dtype=np.float32)
_EDGE_RGB = np.array([0.14, 0.16, 0.20], dtype=np.float32)
_KEY_LIGHT = np.array([-0.42, 0.56, 0.71], dtype=np.float64)
_KEY_LIGHT /= np.linalg.norm(_KEY_LIGHT)
_FILL_LIGHT = np.array([0.62, -0.32, 0.52], dtype=np.float64)
_FILL_LIGHT /= np.linalg.norm(_FILL_LIGHT)


def _camera_basis(elev_deg: float, azim_deg: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Orthonormale Kamerabasis (right, up, cam_dir) passend zu matplotlib elev/azim."""
    e = np.deg2rad(elev_deg)
    a = np.deg2rad(azim_deg)
    cam_dir = np.array([np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)], dtype=np.float64)
    right = np.array([-np.sin(a), np.cos(a), 0.0], dtype=np.float64)
    up = np.cross(cam_dir, right)
    return right, up, cam_dir


def _shade_view(normals: np.ndarray, base_rgb: np.ndarray,
                right: np.ndarray, up: np.ndarray, cam_dir: np.ndarray) -> np.ndarray:
    """Flächen-Schattierung im Kameraraum (koplanare Dreiecke erhalten exakt dieselbe Farbe)."""
    nx = normals @ right
    ny = normals @ up
    nz = normals @ cam_dir
    # Rückseiten-Normalen für zweiseitige Beleuchtung umdrehen (z. B. offene Netze)
    flip = np.where(nz < 0.0, -1.0, 1.0)
    n_cam = np.stack([nx * flip, ny * flip, nz * flip], axis=1)
    k1 = np.clip(n_cam @ _KEY_LIGHT, 0.0, 1.0)
    k2 = np.clip(n_cam @ _FILL_LIGHT, 0.0, 1.0)
    intensity = 0.36 + 0.50 * k1 + 0.16 * k2
    rgb = np.clip(base_rgb * intensity[:, None] + 0.03, 0.0, 1.0)
    return rgb.astype(np.float32)


def _extract_feature_edges(tris: np.ndarray, normals: np.ndarray, angle_deg: float = 24.0) -> np.ndarray:
    """Extrahiert nur echte CAD-Kanten (Winkel > angle_deg oder Randkanten), keine internen Diagonalen."""
    n = len(tris)
    if n == 0:
        return np.empty((0, 2, 3), dtype=np.float64)
    cos_thresh = float(np.cos(np.deg2rad(angle_deg)))
    # Alle 3 Kanten pro Dreieck als (3*n, 2, 3)
    e_pts = np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]], axis=0)
    tri_ids = np.tile(np.arange(n, dtype=np.int32), 3)

    # Vertices auf 0.1 µm quantisieren für exakten Kantenabgleich
    q = np.round(e_pts * 1e4).astype(np.int64)
    a, b = q[:, 0], q[:, 1]
    swap = (a[:, 0] > b[:, 0]) | (
        (a[:, 0] == b[:, 0]) & ((a[:, 1] > b[:, 1]) | ((a[:, 1] == b[:, 1]) & (a[:, 2] > b[:, 2])))
    )
    k0 = np.where(swap[:, None], b, a)
    k1 = np.where(swap[:, None], a, b)
    keys = np.ascontiguousarray(np.concatenate([k0, k1], axis=1))
    key_view = keys.view(np.dtype((np.void, keys.shape[1] * 8))).ravel()

    order = np.argsort(key_view, kind="mergesort")
    kv_s = key_view[order]
    m = len(kv_s)

    # Grenzen gleicher Kanten-Gruppen finden
    diff = np.empty(m + 1, dtype=bool)
    diff[0] = True
    diff[-1] = True
    diff[1:-1] = kv_s[1:] != kv_s[:-1]
    starts = np.flatnonzero(diff[:-1])
    counts = np.diff(np.flatnonzero(diff))

    keep_indices = []
    # Randkanten (count == 1) und nicht-mannigfaltige Kanten (count >= 3)
    single_or_multi = starts[counts != 2]
    if len(single_or_multi):
        keep_indices.append(order[single_or_multi])

    # Geteilte Kanten (count == 2): nur behalten, wenn Flächenwinkel > angle_deg
    pairs = starts[counts == 2]
    if len(pairs):
        t0 = tri_ids[order[pairs]]
        t1 = tri_ids[order[pairs + 1]]
        dots = np.einsum("ij,ij->i", normals[t0], normals[t1])
        sharp = pairs[dots < cos_thresh]
        if len(sharp):
            keep_indices.append(order[sharp])

    if not keep_indices:
        return np.empty((0, 2, 3), dtype=np.float64)
    sel = np.concatenate(keep_indices)
    return e_pts[sel]


def _rasterize_tris(
    px: np.ndarray,
    py: np.ndarray,
    pz: np.ndarray,
    width: int,
    height: int,
    zbuf: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Exakte Z-Buffer-Rasterisierung in reinem NumPy (keine Painter's-Algorithm-Artefakte).

    px, py, pz: Arrays der Form (N, 3) in Pixelkoordinaten bzw. Tiefe (kleiner = näher zur Kamera).
    Rückgabe: (zbuf, tri_buf) jeweils flach (height * width).
    """
    if zbuf is None:
        zbuf = np.full(height * width, np.inf, dtype=np.float64)
    tri_buf = np.full(height * width, -1, dtype=np.int32)
    if len(px) == 0:
        return zbuf, tri_buf

    x0, x1, x2 = px[:, 0].copy(), px[:, 1].copy(), px[:, 2].copy()
    y0, y1, y2 = py[:, 0].copy(), py[:, 1].copy(), py[:, 2].copy()
    z0, z1, z2 = pz[:, 0].copy(), pz[:, 1].copy(), pz[:, 2].copy()

    area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
    valid = np.abs(area) > 1e-6
    if not np.any(valid):
        return zbuf, tri_buf

    # Negative Orientierung umdrehen, damit area > 0 für alle Dreiecke gilt
    neg = area < 0.0
    if np.any(neg):
        x1[neg], x2[neg] = x2[neg].copy(), x1[neg].copy()
        y1[neg], y2[neg] = y2[neg].copy(), y1[neg].copy()
        z1[neg], z2[neg] = z2[neg].copy(), z1[neg].copy()
        area[neg] = -area[neg]

    xmin = np.floor(np.minimum(np.minimum(x0, x1), x2)).astype(np.int32)
    xmax = np.floor(np.maximum(np.maximum(x0, x1), x2)).astype(np.int32)
    ymin = np.floor(np.minimum(np.minimum(y0, y1), y2)).astype(np.int32)
    ymax = np.floor(np.maximum(np.maximum(y0, y1), y2)).astype(np.int32)

    xmin = np.maximum(xmin, 0)
    ymin = np.maximum(ymin, 0)
    xmax = np.minimum(xmax, width - 1)
    ymax = np.minimum(ymax, height - 1)

    in_bounds = valid & (xmin <= xmax) & (ymin <= ymax)
    ids = np.flatnonzero(in_bounds)
    if len(ids) == 0:
        return zbuf, tri_buf

    bw = xmax[ids] - xmin[ids] + 1
    bh = ymax[ids] - ymin[ids] + 1
    bbox_pix = bw.astype(np.int64) * bh.astype(np.int64)

    # Kleine/mittlere Dreiecke vektorisiert in Batches rasterisieren
    small_mask = bbox_pix <= 1024
    small_ids = ids[small_mask]
    small_bw = bw[small_mask]
    small_pix = bbox_pix[small_mask]

    if len(small_ids):
        chunk_limit = 600_000
        cum = np.cumsum(small_pix)
        pos = 0
        total_small = len(small_ids)
        while pos < total_small:
            base = cum[pos - 1] if pos > 0 else 0
            end = int(np.searchsorted(cum, base + chunk_limit, side="right"))
            if end <= pos:
                end = pos + 1
            sub_ids = small_ids[pos:end]
            sub_bw = small_bw[pos:end]
            sub_pix = small_pix[pos:end]
            n_cand = int(sub_pix.sum())
            if n_cand > 0:
                t_rep = np.repeat(sub_ids, sub_pix)
                starts = np.cumsum(sub_pix) - sub_pix
                local = np.arange(n_cand, dtype=np.int64) - np.repeat(starts, sub_pix)
                bw_rep = np.repeat(sub_bw, sub_pix)
                ix = xmin[t_rep] + (local % bw_rep)
                iy = ymin[t_rep] + (local // bw_rep)
                fx = ix + 0.5
                fy = iy + 0.5

                ax0, ay0, az0 = x0[t_rep], y0[t_rep], z0[t_rep]
                ax1, ay1, az1 = x1[t_rep], y1[t_rep], z1[t_rep]
                ax2, ay2, az2 = x2[t_rep], y2[t_rep], z2[t_rep]
                ar = area[t_rep]
                eps = -1e-6 * ar

                e0 = (ax2 - ax1) * (fy - ay1) - (ay2 - ay1) * (fx - ax1)
                e1 = (ax0 - ax2) * (fy - ay2) - (ay0 - ay2) * (fx - ax2)
                e2 = (ax1 - ax0) * (fy - ay0) - (ay1 - ay0) * (fx - ax0)
                inside = (e0 >= eps) & (e1 >= eps) & (e2 >= eps)
                if np.any(inside):
                    inv_a = 1.0 / ar[inside]
                    z_val = (e0[inside] * az0[inside] + e1[inside] * az1[inside] + e2[inside] * az2[inside]) * inv_a
                    pix = (iy[inside] * width + ix[inside]).astype(np.int64)
                    t_in = t_rep[inside]
                    closer = z_val < zbuf[pix]
                    if np.any(closer):
                        p_c = pix[closer]
                        z_c = z_val[closer]
                        t_c = t_in[closer]
                        np.minimum.at(zbuf, p_c, z_c)
                        win = z_c == zbuf[p_c]
                        tri_buf[p_c[win]] = t_c[win]
            pos = end

    # Große Dreiecke einzeln per 2D-NumPy-Slice (typisch nur wenige pro Netz)
    large_ids = ids[~small_mask]
    if len(large_ids):
        zbuf_2d = zbuf.reshape(height, width)
        tri_2d = tri_buf.reshape(height, width)
        for tid in large_ids:
            xi0, xi1 = int(xmin[tid]), int(xmax[tid])
            yi0, yi1 = int(ymin[tid]), int(ymax[tid])
            xs = np.arange(xi0, xi1 + 1, dtype=np.float64)[None, :] + 0.5
            ys = np.arange(yi0, yi1 + 1, dtype=np.float64)[:, None] + 0.5
            tx0, ty0, tz0 = x0[tid], y0[tid], z0[tid]
            tx1, ty1, tz1 = x1[tid], y1[tid], z1[tid]
            tx2, ty2, tz2 = x2[tid], y2[tid], z2[tid]
            ar = area[tid]
            eps = -1e-6 * ar

            e0 = (tx2 - tx1) * (ys - ty1) - (ty2 - ty1) * (xs - tx1)
            e1 = (tx0 - tx2) * (ys - ty2) - (ty0 - ty2) * (xs - tx2)
            e2 = (tx1 - tx0) * (ys - ty0) - (ty1 - ty0) * (xs - tx0)
            inside = (e0 >= eps) & (e1 >= eps) & (e2 >= eps)
            if not np.any(inside):
                continue
            z_sub = (e0 * tz0 + e1 * tz1 + e2 * tz2) / ar
            z_slice = zbuf_2d[yi0:yi1 + 1, xi0:xi1 + 1]
            t_slice = tri_2d[yi0:yi1 + 1, xi0:xi1 + 1]
            closer = inside & (z_sub < z_slice)
            if np.any(closer):
                z_slice[closer] = z_sub[closer]
                t_slice[closer] = tid

    return zbuf, tri_buf


def _draw_edges_zbuf(
    img: np.ndarray,
    zbuf: np.ndarray,
    ex: np.ndarray,
    ey: np.ndarray,
    ez: np.ndarray,
    edge_rgb: np.ndarray,
    alpha: float,
    z_bias: float,
) -> None:
    """Zeichnet Kanten Z-gepuffert (verdeckte Kanten bleiben unsichtbar)."""
    if len(ex) == 0:
        return
    h, w, _ = img.shape
    dx = ex[:, 1] - ex[:, 0]
    dy = ey[:, 1] - ey[:, 0]
    steps = np.maximum(1, np.ceil(np.maximum(np.abs(dx), np.abs(dy))).astype(np.int32))
    # Extrem lange Ausreisser deckeln
    steps = np.minimum(steps, max(w, h) * 2)
    counts = steps + 1
    total = int(counts.sum())
    if total == 0:
        return

    chunk_limit = 400_000
    cum = np.cumsum(counts)
    pos = 0
    n_edges = len(ex)
    while pos < n_edges:
        base = cum[pos - 1] if pos > 0 else 0
        end = int(np.searchsorted(cum, base + chunk_limit, side="right"))
        if end <= pos:
            end = pos + 1
        sub_c = counts[pos:end]
        sub_s = steps[pos:end]
        n_pts = int(sub_c.sum())
        if n_pts > 0:
            e_rep = np.repeat(np.arange(pos, end, dtype=np.int32), sub_c)
            starts = np.cumsum(sub_c) - sub_c
            local = np.arange(n_pts, dtype=np.float64) - np.repeat(starts, sub_c)
            t = local / np.repeat(sub_s, sub_c)
            px = np.floor(ex[e_rep, 0] + t * dx[e_rep]).astype(np.int32)
            py = np.floor(ey[e_rep, 0] + t * dy[e_rep]).astype(np.int32)
            pz = ez[e_rep, 0] + t * (ez[e_rep, 1] - ez[e_rep, 0])

            in_b = (px >= 0) & (px < w) & (py >= 0) & (py < h)
            if np.any(in_b):
                px, py, pz = px[in_b], py[in_b], pz[in_b]
                pix = py * w + px
                vis = pz <= zbuf[pix] + z_bias
                if np.any(vis):
                    px_v, py_v = px[vis], py[vis]
                    # Duplikate entfernen, damit Alpha nicht mehrfach addiert wird
                    uniq = np.unique(py_v * w + px_v)
                    uy, ux = np.divmod(uniq, w)
                    img[uy, ux] = img[uy, ux] * (1.0 - alpha) + edge_rgb * alpha
        pos = end


def _project_points(
    pts: np.ndarray,
    centre: np.ndarray,
    half: float,
    right: np.ndarray,
    up: np.ndarray,
    cam_dir: np.ndarray,
    size_px: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Projiziert 3D-Punkte orthografisch in (px, py, depth)."""
    rel = pts - centre
    u = rel @ right
    v = rel @ up
    depth = -(rel @ cam_dir)
    scale = size_px / (2.0 * half)
    px = (u + half) * scale
    py = (half - v) * scale
    return px, py, depth


def _render_view(
    opaque_tris: np.ndarray,
    opaque_normals: np.ndarray,
    opaque_base: np.ndarray,
    opaque_edges: np.ndarray,
    ghosts: list[tuple[np.ndarray, np.ndarray, np.ndarray, float, np.ndarray]],
    centre: np.ndarray,
    half: float,
    elev: float,
    azim: float,
    out_px: int = 440,
    ssaa: int = 2,
    bed_z: float | None = None,
    transparent_bg: bool = False,
) -> np.ndarray:
    """Rendert eine Ansicht mit Z-Buffer, CAD-Kanten und 2× Supersampling-Antialiasing."""
    size_px = out_px * ssaa
    right, up, cam_dir = _camera_basis(elev, azim)
    img = np.broadcast_to(_BG_RGB, (size_px, size_px, 3)).copy()
    alpha_buf = np.zeros(size_px * size_px, dtype=np.float32) if transparent_bg else None
    zbuf = np.full(size_px * size_px, np.inf, dtype=np.float64)
    z_bias = half * 4e-3

    # Optionales Druckbett bei z = 0 (dezent hinter/unter dem Teil)
    if bed_z is not None and elev > 1.0:
        grid_half = half * 0.96
        step = max(1.0, float(10 ** np.floor(np.log10(max(grid_half / 3.0, 1.0)))))
        if grid_half / step > 7:
            step *= 2.0
        elif grid_half / step < 2.5:
            step *= 0.5
        xs = np.arange(np.ceil((centre[0] - grid_half) / step) * step, centre[0] + grid_half + 1e-6, step)
        ys = np.arange(np.ceil((centre[1] - grid_half) / step) * step, centre[1] + grid_half + 1e-6, step)
        segs = []
        for x in xs:
            segs.append([[x, centre[1] - grid_half, bed_z - 0.02], [x, centre[1] + grid_half, bed_z - 0.02]])
        for y in ys:
            segs.append([[centre[0] - grid_half, y, bed_z - 0.02], [centre[0] + grid_half, y, bed_z - 0.02]])
        if segs:
            bed_arr = np.asarray(segs, dtype=np.float64)
            bx, by, bz = _project_points(bed_arr, centre, half, right, up, cam_dir, size_px)
            _draw_edges_zbuf(img, zbuf, bx, by, bz, np.array([0.80, 0.82, 0.85], dtype=np.float32), 0.75, z_bias=0.0)

    # Opake Körper mit exaktem Z-Buffer
    if len(opaque_tris):
        colors = _shade_view(opaque_normals, opaque_base, right, up, cam_dir)
        px, py, pz = _project_points(opaque_tris, centre, half, right, up, cam_dir, size_px)
        zbuf, tri_buf = _rasterize_tris(px, py, pz, size_px, size_px, zbuf=zbuf)
        hit = tri_buf >= 0
        if np.any(hit):
            img_flat = img.reshape(-1, 3)
            img_flat[hit] = colors[tri_buf[hit]]
            if alpha_buf is not None:
                alpha_buf[hit] = 1.0

        # Scharfe CAD-Kanten (Z-gepuffert)
        if len(opaque_edges):
            ex, ey, ez = _project_points(opaque_edges, centre, half, right, up, cam_dir, size_px)
            _draw_edges_zbuf(img, zbuf, ex, ey, ez, _EDGE_RGB, 0.48, z_bias=z_bias)

    # Durchscheinende Körper (z. B. Geister in Baugruppen)
    for g_tris, g_norm, g_base, g_alpha, g_edges in ghosts:
        if not len(g_tris):
            continue
        g_cols = _shade_view(g_norm, g_base, right, up, cam_dir)
        gpx, gpy, gpz = _project_points(g_tris, centre, half, right, up, cam_dir, size_px)
        g_zbuf, g_tribuf = _rasterize_tris(gpx, gpy, gpz, size_px, size_px)
        vis = (g_tribuf >= 0) & (g_zbuf < zbuf)
        if np.any(vis):
            img_flat = img.reshape(-1, 3)
            img_flat[vis] = img_flat[vis] * (1.0 - g_alpha) + g_cols[g_tribuf[vis]] * g_alpha
            if alpha_buf is not None:
                alpha_buf[vis] = np.maximum(alpha_buf[vis], g_alpha)
        if len(g_edges):
            ex, ey, ez = _project_points(g_edges, centre, half, right, up, cam_dir, size_px)
            edge_z = np.minimum(zbuf, g_zbuf)
            _draw_edges_zbuf(img, edge_z, ex, ey, ez, _EDGE_RGB, min(0.45, g_alpha * 1.4), z_bias=z_bias)

    if alpha_buf is not None:
        rgba = np.concatenate([img, alpha_buf.reshape(size_px, size_px, 1)], axis=2)
        if ssaa > 1:
            rgba = rgba.reshape(out_px, ssaa, out_px, ssaa, 4).mean(axis=(1, 3))
        return np.clip(rgba, 0.0, 1.0)

    if ssaa > 1:
        img = img.reshape(out_px, ssaa, out_px, ssaa, 3).mean(axis=(1, 3))
    return np.clip(img, 0.0, 1.0)


def _draw_iso_triad(ax, elev: float, azim: float) -> None:
    """Dezentes X/Y/Z-Achsenkreuz unten links in der Isometrie."""
    right, up, _ = _camera_basis(elev, azim)
    origin = np.array([0.11, 0.11])
    length = 0.075
    axes_spec = [
        ("X", np.array([1.0, 0.0, 0.0]), "#d94040"),
        ("Y", np.array([0.0, 1.0, 0.0]), "#2f9e44"),
        ("Z", np.array([0.0, 0.0, 1.0]), "#2b6cb0"),
    ]
    for label, vec, col in axes_spec:
        dx = float(vec @ right) * length
        dy = float(vec @ up) * length
        ax.annotate(
            "",
            xy=(origin[0] + dx, origin[1] + dy),
            xytext=(origin[0], origin[1]),
            xycoords="axes fraction",
            arrowprops={"arrowstyle": "->", "color": col, "lw": 1.4, "shrinkA": 0, "shrinkB": 0},
        )
        ax.text(
            origin[0] + dx * 1.28,
            origin[1] + dy * 1.28,
            label,
            transform=ax.transAxes,
            color=col,
            fontsize=8,
            fontweight="bold",
            ha="center",
            va="center",
        )


def render(parts, out: str | Path, title: str = "", bed: dict | None = None, max_tris: int = 500_000) -> Path:
    """parts: Dreiecks-Array ODER Liste von (Dreiecke, Farbe, Name). Farbe mit Alpha (RGBA-Tupel)
    zeichnet durchscheinend (z. B. Geisterkörper einer Baugruppe)."""
    if isinstance(parts, np.ndarray):
        parts = [(parts, "#4682B4", None)]

    opaque_tris_list, opaque_norm_list, opaque_base_list, opaque_edge_list = [], [], [], []
    ghosts: list[tuple[np.ndarray, np.ndarray, np.ndarray, float, np.ndarray]] = []
    all_pts = []

    total = sum(len(p[0]) for p in parts)
    for tris, color, _ in parts:
        tris = np.asarray(tris, dtype=np.float64)
        if len(tris) == 0:
            continue
        if total > max_tris:
            k = max(1, int(len(tris) * max_tris / total))
            if k < len(tris):
                # Nie zufällig große Flächen-Dreiecke löschen (erzeugt diagonale Löcher):
                # stattdessen die flächengrößten Dreiecke behalten.
                keep = np.argpartition(face_areas(tris), -k)[-k:]
                tris = tris[keep]
        rgba = to_rgba(color)
        rgb = rgba[:3]
        # sehr helle Farben (weiss) etwas abdunkeln, damit sie vor dem Hintergrund sichtbar sind
        if min(rgb) > 0.85:
            rgb = tuple(c * 0.88 for c in rgb)
        rgb_arr = np.asarray(rgb, dtype=np.float64)
        norms = face_normals(tris)
        edges = _extract_feature_edges(tris, norms) if len(tris) <= 60_000 else np.empty((0, 2, 3), dtype=np.float64)
        all_pts.append(tris.reshape(-1, 3))

        if rgba[3] >= 0.99:
            opaque_tris_list.append(tris)
            opaque_norm_list.append(norms)
            opaque_base_list.append(np.broadcast_to(rgb_arr, (len(tris), 3)).copy())
            if len(edges):
                opaque_edge_list.append(edges)
        else:
            ghosts.append((tris, norms, np.broadcast_to(rgb_arr, (len(tris), 3)).copy(), float(rgba[3]), edges))

    pts = np.concatenate(all_pts, axis=0) if all_pts else np.zeros((1, 3), dtype=np.float64)
    mn, mx = pts.min(0), pts.max(0)
    size = mx - mn
    centre = (mn + mx) / 2.0
    half = max(float(size.max()) / 2.0, 1.0) * 1.08

    opaque_tris = np.concatenate(opaque_tris_list, axis=0) if opaque_tris_list else np.empty((0, 3, 3), dtype=np.float64)
    opaque_normals = np.concatenate(opaque_norm_list, axis=0) if opaque_norm_list else np.empty((0, 3), dtype=np.float64)
    opaque_base = np.concatenate(opaque_base_list, axis=0) if opaque_base_list else np.empty((0, 3), dtype=np.float64)
    opaque_edges = np.concatenate(opaque_edge_list, axis=0) if opaque_edge_list else np.empty((0, 2, 3), dtype=np.float64)

    bed_z = 0.0 if (bed is not None and abs(float(mn[2])) < 1e-6) else None

    # Exakte projizierte Halbweite für Isometrie, damit Ecken nie abgeschnitten werden
    iso_r, iso_u, _ = _camera_basis(VIEWS[0][1], VIEWS[0][2])
    rel_pts = pts - centre
    iso_half = max(float(np.abs(rel_pts @ iso_r).max()), float(np.abs(rel_pts @ iso_u).max()), 1.0) * 1.12

    ortho_axes = {
        1: ("X", "Z", centre[0] - half, centre[0] + half, centre[2] - half, centre[2] + half),
        2: ("Y", "Z", centre[1] - half, centre[1] + half, centre[2] - half, centre[2] + half),
        3: ("X", "Y", centre[0] - half, centre[0] + half, centre[1] - half, centre[1] + half),
    }

    fig, axes = plt.subplots(2, 2, figsize=(10, 9), dpi=110)
    for i, ((name, elev, azim), ax) in enumerate(zip(VIEWS, axes.flat)):
        img = _render_view(
            opaque_tris,
            opaque_normals,
            opaque_base,
            opaque_edges,
            ghosts,
            centre,
            iso_half if i == 0 else half,
            elev,
            azim,
            out_px=440,
            ssaa=2,
            bed_z=bed_z if i == 0 else None,
            transparent_bg=(i > 0),
        )
        ax.set_title(name, fontsize=10)
        if i == 0:
            ax.imshow(img, interpolation="bilinear")
            ax.set_xticks([])
            ax.set_yticks([])
            for sp in ax.spines.values():
                sp.set_edgecolor("#d0d5dd")
                sp.set_linewidth(0.8)
            _draw_iso_triad(ax, elev, azim)
        else:
            xl, yl, x0, x1, y0, y1 = ortho_axes[i]
            ax.set_facecolor(tuple(_BG_RGB))
            ax.set_axisbelow(True)
            ax.grid(True, color="#cbd5e1", linewidth=0.5, alpha=0.7)
            ax.imshow(img, extent=(x0, x1, y0, y1), origin="upper", interpolation="bilinear", aspect="equal", zorder=2)
            ax.set_xlabel(xl, fontsize=8)
            ax.set_ylabel(yl, fontsize=8)
            ax.tick_params(labelsize=7)
            for sp in ax.spines.values():
                sp.set_edgecolor("#cbd5e1")
                sp.set_linewidth(0.8)

    dims = "{:.2f} × {:.2f} × {:.2f} mm".format(*size)
    fig.suptitle(f"{title}   {dims}".strip(), fontsize=12)
    labels = [(n, c) for _, c, n in parts if n]
    bottom = 0.0
    if labels:
        ncol = min(len(labels), 4 if len(labels) > 12 else 6)
        nrows = int(np.ceil(len(labels) / ncol))
        fsize = 7.5 if len(labels) > 12 else 9
        fig.legend(
            handles=[Patch(facecolor=to_rgba(c), edgecolor="k", label=n) for n, c in labels],
            loc="lower center",
            ncol=ncol,
            fontsize=fsize,
            frameon=True,
        )
        bottom = min(0.18, 0.03 + 0.024 * nrows)
    fig.tight_layout(rect=(0, bottom, 1, 0.97))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out)
    plt.close(fig)
    return out

/**
 * Interaktive Druckbett-Ansicht für SliceThePrompt Studio.
 * Eigenständige Three.js-Implementierung: Objekte auf dem Bett verschieben & drehen,
 * Freigängigkeits-Schutzzonen für 'Nach Objekt drucken' live prüfen und direkt neu slicen.
 */
import * as THREE from "three";

const BED_PLANE = new THREE.Plane(new THREE.Vector3(0, 0, 1), 0);

function roundedRectPoints(x0, y0, x1, y1, r, z = 0.14, segs = 10) {
  const rad = Math.max(0, r);
  const pts = [];
  const corners = [
    { cx: x1, cy: y1, a0: 0, a1: Math.PI / 2 },
    { cx: x0, cy: y1, a0: Math.PI / 2, a1: Math.PI },
    { cx: x0, cy: y0, a0: Math.PI, a1: 1.5 * Math.PI },
    { cx: x1, cy: y0, a0: 1.5 * Math.PI, a1: 2 * Math.PI },
  ];
  for (const c of corners) {
    if (rad <= 0.01) {
      pts.push(new THREE.Vector3(c.cx, c.cy, z));
    } else {
      for (let i = 0; i <= segs; i++) {
        const a = c.a0 + ((c.a1 - c.a0) * i) / segs;
        pts.push(new THREE.Vector3(c.cx + rad * Math.cos(a), c.cy + rad * Math.sin(a), z));
      }
    }
  }
  if (pts.length) pts.push(pts[0].clone());
  return pts;
}

function transformedBoxXY(baseBbox, baseCenter, tf) {
  const x0 = baseBbox[0][0];
  const y0 = baseBbox[0][1];
  const x1 = baseBbox[1][0];
  const y1 = baseBbox[1][1];
  const [cx, cy] = baseCenter;
  const dx = Number(tf.dx || 0);
  const dy = Number(tf.dy || 0);
  const ang = ((Number(tf.rot_z || 0)) * Math.PI) / 180;
  const c = Math.cos(ang);
  const s = Math.sin(ang);
  const xs = [];
  const ys = [];
  for (const [px, py] of [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]) {
    const rx = px - cx;
    const ry = py - cy;
    xs.push(cx + rx * c - ry * s + dx);
    ys.push(cy + rx * s + ry * c + dy);
  }
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
}

export class PlateEditor {
  constructor(parentGroup, { camera, canvas, controls, loadSTL, onStateChange, onCommit }) {
    this.root = parentGroup;
    this.camera = camera;
    this.canvas = canvas;
    this.controls = controls;
    this.loadSTL = loadSTL;
    this.onStateChange = onStateChange;
    this.onCommit = onCommit;

    this.raycaster = new THREE.Raycaster();
    this.ndc = new THREE.Vector2();
    this.bed = { x: 260, y: 260, z: 300, usable_xy: [250, 250] };
    this.clearanceRadius = 32;
    this.printSequence = "by layer";
    this.quality = "standard";
    this.material = "";
    this.snapMm = 1;

    this.entries = [];        // [{ meta, pivot, inner, meshes, footprint, clearanceRing, tf }]
    this.selectedKey = null;
    this.drag = null;         // { entry, offsetX, offsetY, moved }
    this.clearance = { ok: true, out_of_bounds: [], overlaps: [], clearance_issues: [] };
    this._loadSeq = 0;
    this.bounds = null;
  }

  clear() {
    this.drag = null;
    for (const ent of this.entries) {
      ent.pivot.traverse((obj) => {
        if (obj.geometry) obj.geometry.dispose();
        if (obj.material) {
          if (Array.isArray(obj.material)) obj.material.forEach((m) => m.dispose());
          else obj.material.dispose();
        }
      });
      this.root.remove(ent.pivot);
      if (ent.footprint) {
        ent.footprint.geometry.dispose();
        ent.footprint.material.dispose();
        this.root.remove(ent.footprint);
      }
      if (ent.clearanceRing) {
        ent.clearanceRing.geometry.dispose();
        ent.clearanceRing.material.dispose();
        this.root.remove(ent.clearanceRing);
      }
    }
    this.entries = [];
    this.bounds = null;
  }

  async loadFromState(state) {
    const seq = ++this._loadSeq;
    this.clear();
    const plate = state?.plate;
    this.bed = state?.printer_bed || { x: 260, y: 260, z: 300, usable_xy: [250, 250] };
    if (!plate || !plate.supported || !(plate.objects || []).length) {
      this.selectedKey = null;
      this.clearance = { ok: true, out_of_bounds: [], overlaps: [], clearance_issues: [] };
      this._notify();
      return;
    }

    const lay = plate.layout || {};
    this.printSequence = lay.print_sequence || "by layer";
    this.quality = lay.quality || "standard";
    this.material = lay.material || "";
    this.clearanceRadius = Number(plate.clearance_radius_mm || 32);

    const overall = new THREE.Box3();
    const loadedEntries = [];

    for (const objMeta of plate.objects) {
      const pivot = new THREE.Group();
      const inner = new THREE.Group();
      const [cx, cy] = objMeta.base_center_xy;
      const [sx, sy, sz] = objMeta.bed_shift || [0, 0, 0];
      const tf = {
        dx: Number(objMeta.transform?.dx || 0),
        dy: Number(objMeta.transform?.dy || 0),
        rot_z: Number(objMeta.transform?.rot_z || 0),
      };

      inner.position.set(sx - cx, sy - cy, sz);
      pivot.add(inner);
      pivot.position.set(cx + tf.dx, cy + tf.dy, 0);
      pivot.rotation.z = (tf.rot_z * Math.PI) / 180;

      const meshes = [];
      for (const p of objMeta.parts || []) {
        try {
          const geo = await this.loadSTL(p.stl_url);
          if (seq !== this._loadSeq) {
            geo.dispose();
            return;
          }
          geo.computeVertexNormals();
          geo.computeBoundingBox();

          const mat = new THREE.MeshStandardMaterial({
            color: new THREE.Color(p.color || objMeta.color || "#4682B4"),
            roughness: 0.42,
            metalness: 0.08,
            side: THREE.DoubleSide,
            polygonOffset: true,
            polygonOffsetFactor: 1,
            polygonOffsetUnits: 1,
          });
          const mesh = new THREE.Mesh(geo, mat);
          mesh.userData = { plateObjectKey: objMeta.key, partName: p.name };
          inner.add(mesh);
          meshes.push(mesh);

          const eGeo = new THREE.EdgesGeometry(geo, 15);
          const eMat = new THREE.LineBasicMaterial({ color: 0x090d16, transparent: true, opacity: 0.5 });
          inner.add(new THREE.LineSegments(eGeo, eMat));
        } catch (err) {
          console.warn("Druckbett STL Fehler:", p.stl_url, err);
        }
      }

      const fpGeo = new THREE.BufferGeometry();
      const fpMat = new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.85 });
      const footprint = new THREE.Line(fpGeo, fpMat);

      const clGeo = new THREE.BufferGeometry();
      const clMat = new THREE.LineBasicMaterial({ color: 0x22c55e, transparent: true, opacity: 0.55 });
      const clearanceRing = new THREE.Line(clGeo, clMat);

      this.root.add(pivot, footprint, clearanceRing);
      const ent = { meta: objMeta, pivot, inner, meshes, footprint, clearanceRing, tf };
      loadedEntries.push(ent);
    }

    if (seq !== this._loadSeq) return;
    this.entries = loadedEntries;
    if (!this.entries.some((e) => e.meta.key === this.selectedKey)) {
      this.selectedKey = this.entries[0]?.meta.key || null;
    }

    this._syncAllVisuals();
    for (const ent of this.entries) {
      overall.expandByObject(ent.pivot);
    }
    this.bounds = overall.isEmpty() ? null : overall;
    this._notify();
  }

  selectObject(key) {
    if (!this.entries.some((e) => e.meta.key === key)) return;
    this.selectedKey = key;
    this._syncAllVisuals();
    this._notify();
  }

  getSelected() {
    return this.entries.find((e) => e.meta.key === this.selectedKey) || null;
  }

  setSnap(mm) {
    this.snapMm = Math.max(0, Number(mm) || 0);
    this._notify();
  }

  setPrintSequence(seq) {
    this.printSequence = seq === "by object" ? "by object" : "by layer";
    this._syncAllVisuals();
    this._notify();
    this._commit();
  }

  setQuality(q) {
    if (["fein", "standard", "grob"].includes(q)) {
      this.quality = q;
      this._notify();
      this._commit();
    }
  }

  setMaterial(mat) {
    this.material = String(mat || "").trim().toLowerCase();
    this._notify();
    this._commit();
  }

  updateSelectedTransform(patch, commit = true) {
    const ent = this.getSelected();
    if (!ent) return;
    if (patch.dx !== undefined && Number.isFinite(Number(patch.dx))) ent.tf.dx = Math.round(Number(patch.dx) * 100) / 100;
    if (patch.dy !== undefined && Number.isFinite(Number(patch.dy))) ent.tf.dy = Math.round(Number(patch.dy) * 100) / 100;
    if (patch.x !== undefined && Number.isFinite(Number(patch.x))) {
      ent.tf.dx = Math.round((Number(patch.x) - ent.meta.base_center_xy[0]) * 100) / 100;
    }
    if (patch.y !== undefined && Number.isFinite(Number(patch.y))) {
      ent.tf.dy = Math.round((Number(patch.y) - ent.meta.base_center_xy[1]) * 100) / 100;
    }
    if (patch.rot_z !== undefined && Number.isFinite(Number(patch.rot_z))) {
      ent.tf.rot_z = ((Number(patch.rot_z) % 360) + 360) % 360;
    }
    this._syncAllVisuals();
    this._notify();
    if (commit) this._commit();
  }

  rotateSelected(deltaDeg) {
    const ent = this.getSelected();
    if (!ent) return;
    const next = ((ent.tf.rot_z + deltaDeg) % 360 + 360) % 360;
    this.updateSelectedTransform({ rot_z: Math.round(next * 10) / 10 }, true);
  }

  centerSelected() {
    const ent = this.getSelected();
    if (!ent) return;
    this.updateSelectedTransform({ x: this.bed.x / 2, y: this.bed.y / 2 }, true);
  }

  /**
   * Verteilt alle Objekte sauber auf dem Druckbett (bei 'Nach Objekt drucken' inkl. Druckkopf-Freiraum).
   */
  autoArrange() {
    if (!this.entries.length) return;
    const gap = this.printSequence === "by object" ? (this.clearanceRadius + 4) : 10;
    const items = this.entries.map((ent) => {
      const bb = transformedBoxXY(ent.meta.base_bbox, ent.meta.base_center_xy, { dx: 0, dy: 0, rot_z: ent.tf.rot_z });
      return { ent, w: bb[2] - bb[0], h: bb[3] - bb[1] };
    });

    const usableW = (this.bed.usable_xy?.[0] || this.bed.x - 10);
    const rows = [];
    let curRow = [];
    let rowW = 0;
    let rowH = 0;
    for (const it of items) {
      const addW = curRow.length ? (rowW + gap + it.w) : it.w;
      if (curRow.length && addW > usableW) {
        rows.push({ items: curRow, w: rowW, h: rowH });
        curRow = [it];
        rowW = it.w;
        rowH = it.h;
      } else {
        curRow.push(it);
        rowW = addW;
        rowH = Math.max(rowH, it.h);
      }
    }
    if (curRow.length) rows.push({ items: curRow, w: rowW, h: rowH });

    const totalH = rows.reduce((acc, r) => acc + r.h, 0) + Math.max(0, rows.length - 1) * gap;
    let curY = (this.bed.y - totalH) / 2;
    for (const row of rows) {
      let curX = (this.bed.x - row.w) / 2;
      for (const it of row.items) {
        const targetCx = curX + it.w / 2;
        const targetCy = curY + row.h / 2;
        it.ent.tf.dx = Math.round((targetCx - it.ent.meta.base_center_xy[0]) * 100) / 100;
        it.ent.tf.dy = Math.round((targetCy - it.ent.meta.base_center_xy[1]) * 100) / 100;
        curX += it.w + gap;
      }
      curY += row.h + gap;
    }

    this._syncAllVisuals();
    this._notify();
    this._commit();
  }

  resetLocalTransforms() {
    for (const ent of this.entries) {
      ent.tf.dx = 0;
      ent.tf.dy = 0;
      ent.tf.rot_z = 0;
    }
    this._syncAllVisuals();
    this._notify();
  }

  exportLayoutPayload() {
    const objects = {};
    for (const ent of this.entries) {
      objects[ent.meta.key] = {
        dx: Math.round(ent.tf.dx * 1000) / 1000,
        dy: Math.round(ent.tf.dy * 1000) / 1000,
        rot_z: Math.round((((ent.tf.rot_z % 360) + 360) % 360) * 100) / 100,
      };
    }
    return {
      print_sequence: this.printSequence,
      quality: this.quality,
      material: this.material,
      objects,
    };
  }

  _computeClearance() {
    const bx = this.bed.x || 260;
    const by = this.bed.y || 260;
    const ux = this.bed.usable_xy?.[0] || bx - 10;
    const uy = this.bed.usable_xy?.[1] || by - 10;
    const mx = Math.max(0, (bx - ux) * 0.5);
    const my = Math.max(0, (by - uy) * 0.5);

    const outOfBounds = [];
    const overlaps = [];
    const clearanceIssues = [];
    const boxes = [];

    for (const ent of this.entries) {
      const bb = transformedBoxXY(ent.meta.base_bbox, ent.meta.base_center_xy, ent.tf);
      boxes.push({ ent, bb });
      if (bb[0] < mx - 0.1 || bb[2] > bx - mx + 0.1 || bb[1] < my - 0.1 || bb[3] > by - my + 0.1) {
        outOfBounds.push(ent.meta.key);
      }
    }

    const byObj = this.printSequence === "by object";
    for (let i = 0; i < boxes.length; i++) {
      const a = boxes[i];
      for (let j = i + 1; j < boxes.length; j++) {
        const b = boxes[j];
        const gx = Math.max(0, Math.max(a.bb[0] - b.bb[2], b.bb[0] - a.bb[2]));
        const gy = Math.max(0, Math.max(a.bb[1] - b.bb[3], b.bb[1] - a.bb[3]));
        const gap = Math.hypot(gx, gy);
        if (gap < 0.1) {
          overlaps.push({ a: a.ent.meta.key, b: b.ent.meta.key, names: [a.ent.meta.name, b.ent.meta.name], gap_mm: 0 });
        } else if (byObj && gap < this.clearanceRadius) {
          clearanceIssues.push({
            a: a.ent.meta.key,
            b: b.ent.meta.key,
            names: [a.ent.meta.name, b.ent.meta.name],
            gap_mm: Math.round(gap * 10) / 10,
            min_mm: this.clearanceRadius,
          });
        }
      }
    }

    this.clearance = {
      ok: !outOfBounds.length && !overlaps.length && !clearanceIssues.length,
      out_of_bounds: outOfBounds,
      overlaps,
      clearance_issues: clearanceIssues,
      clearance_radius_mm: this.clearanceRadius,
    };
    return boxes;
  }

  _syncAllVisuals() {
    const boxes = this._computeClearance();
    const oobSet = new Set(this.clearance.out_of_bounds);
    const errSet = new Set();
    for (const o of this.clearance.overlaps) { errSet.add(o.a); errSet.add(o.b); }
    for (const c of this.clearance.clearance_issues) { errSet.add(c.a); errSet.add(c.b); }
    const showClearance = this.printSequence === "by object" && this.entries.length > 1;

    for (const { ent, bb } of boxes) {
      const [cx, cy] = ent.meta.base_center_xy;
      ent.pivot.position.set(cx + ent.tf.dx, cy + ent.tf.dy, 0);
      ent.pivot.rotation.z = (ent.tf.rot_z * Math.PI) / 180;

      const isSel = ent.meta.key === this.selectedKey;
      const isBad = oobSet.has(ent.meta.key) || errSet.has(ent.meta.key);

      // Objekt-Highlight (sanftes Emissive)
      for (const m of ent.meshes) {
        if (isBad) m.material.emissive.setHex(0x6b1020);
        else if (isSel) m.material.emissive.setHex(0x0c3450);
        else m.material.emissive.setHex(0x000000);
      }

      // Grundriss-Rahmen auf dem Bett
      const fpPts = roundedRectPoints(bb[0] - 0.6, bb[1] - 0.6, bb[2] + 0.6, bb[3] + 0.6, 0.5, 0.14, 4);
      ent.footprint.geometry.dispose();
      ent.footprint.geometry = new THREE.BufferGeometry().setFromPoints(fpPts);
      ent.footprint.material.color.setHex(isBad ? 0xef4444 : isSel ? 0x38bdf8 : 0x64748b);
      ent.footprint.material.opacity = isBad ? 0.95 : isSel ? 0.92 : 0.45;

      // Freigängigkeits-Ring für 'Nach Objekt drucken' (halber Mindestabstand je Objekt)
      ent.clearanceRing.visible = showClearance;
      if (showClearance) {
        const halfR = this.clearanceRadius * 0.5;
        const clPts = roundedRectPoints(bb[0], bb[1], bb[2], bb[3], halfR, 0.18, 10);
        ent.clearanceRing.geometry.dispose();
        ent.clearanceRing.geometry = new THREE.BufferGeometry().setFromPoints(clPts);
        ent.clearanceRing.material.color.setHex(isBad ? 0xef4444 : 0x22c55e);
        ent.clearanceRing.material.opacity = isBad ? 0.85 : 0.45;
      }
    }
  }

  _hitBed(clientX, clientY) {
    const rect = this.canvas.getBoundingClientRect();
    this.ndc.x = ((clientX - rect.left) / rect.width) * 2 - 1;
    this.ndc.y = -((clientY - rect.top) / rect.height) * 2 + 1;
    this.raycaster.setFromCamera(this.ndc, this.camera);
    const pt = new THREE.Vector3();
    return this.raycaster.ray.intersectPlane(BED_PLANE, pt) ? pt : null;
  }

  onPointerDown(ev) {
    if (ev.button !== 0 || !this.entries.length) return false;
    const rect = this.canvas.getBoundingClientRect();
    this.ndc.x = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
    this.ndc.y = -((ev.clientY - rect.top) / rect.height) * 2 + 1;
    this.raycaster.setFromCamera(this.ndc, this.camera);

    const allMeshes = this.entries.flatMap((e) => e.meshes);
    const hits = this.raycaster.intersectObjects(allMeshes, false);
    if (!hits.length) return false;

    const key = hits[0].object.userData?.plateObjectKey;
    const ent = this.entries.find((e) => e.meta.key === key);
    if (!ent) return false;

    this.selectedKey = key;
    const bedPt = this._hitBed(ev.clientX, ev.clientY);
    if (!bedPt) return false;

    const curCx = ent.meta.base_center_xy[0] + ent.tf.dx;
    const curCy = ent.meta.base_center_xy[1] + ent.tf.dy;
    this.drag = {
      entry: ent,
      offsetX: curCx - bedPt.x,
      offsetY: curCy - bedPt.y,
      moved: false,
    };
    this.controls.enabled = false;
    try { this.canvas.setPointerCapture(ev.pointerId); } catch {}
    this.canvas.style.cursor = "grabbing";
    this._syncAllVisuals();
    this._notify();
    return true;
  }

  onPointerMove(ev) {
    if (!this.drag) return false;
    const bedPt = this._hitBed(ev.clientX, ev.clientY);
    if (!bedPt) return true;
    const ent = this.drag.entry;
    let targetCx = bedPt.x + this.drag.offsetX;
    let targetCy = bedPt.y + this.drag.offsetY;
    if (this.snapMm > 0) {
      targetCx = Math.round(targetCx / this.snapMm) * this.snapMm;
      targetCy = Math.round(targetCy / this.snapMm) * this.snapMm;
    }
    const newDx = Math.round((targetCx - ent.meta.base_center_xy[0]) * 100) / 100;
    const newDy = Math.round((targetCy - ent.meta.base_center_xy[1]) * 100) / 100;
    if (Math.abs(newDx - ent.tf.dx) > 1e-4 || Math.abs(newDy - ent.tf.dy) > 1e-4) {
      ent.tf.dx = newDx;
      ent.tf.dy = newDy;
      this.drag.moved = true;
      this._syncAllVisuals();
      this._notify();
    }
    return true;
  }

  onPointerUp(ev) {
    if (!this.drag) return false;
    const moved = this.drag.moved;
    this.drag = null;
    this.controls.enabled = true;
    this.canvas.style.cursor = "";
    try { this.canvas.releasePointerCapture(ev.pointerId); } catch {}
    if (moved) this._commit();
    return true;
  }

  _commit() {
    if (this.onCommit) this.onCommit(this.exportLayoutPayload());
  }

  _notify() {
    if (this.onStateChange) this.onStateChange(this.getSnapshot());
  }

  getSnapshot() {
    const sel = this.getSelected();
    return {
      objects: this.entries.map((e) => ({
        key: e.meta.key,
        name: e.meta.name,
        color: e.meta.color,
        extruder: e.meta.extruder,
        size_mm: e.meta.size_mm,
        settings: e.meta.settings || {},
        x: Math.round((e.meta.base_center_xy[0] + e.tf.dx) * 10) / 10,
        y: Math.round((e.meta.base_center_xy[1] + e.tf.dy) * 10) / 10,
        dx: e.tf.dx,
        dy: e.tf.dy,
        rot_z: e.tf.rot_z,
      })),
      selectedKey: this.selectedKey,
      selected: sel
        ? {
            key: sel.meta.key,
            name: sel.meta.name,
            x: Math.round((sel.meta.base_center_xy[0] + sel.tf.dx) * 10) / 10,
            y: Math.round((sel.meta.base_center_xy[1] + sel.tf.dy) * 10) / 10,
            dx: sel.tf.dx,
            dy: sel.tf.dy,
            rot_z: sel.tf.rot_z,
          }
        : null,
      printSequence: this.printSequence,
      quality: this.quality,
      material: this.material,
      snapMm: this.snapMm,
      clearance: this.clearance,
    };
  }
}

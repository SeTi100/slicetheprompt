/**
 * Druckdatei-Ansicht (G-Code 3D-Viewer) für SliceThePrompt Studio.
 * Eigenständige Three.js-Implementierung ohne externe G-Code-Bibliotheken.
 *
 * Lädt das kompakte STPG-Binärformat vom Studio-Backend (Zero-Copy TypedArrays),
 * rendert Millionen Segmente (inkl. G2/G3-Bögen) in einem einzigen WebGL-Draw-Call
 * per ShaderMaterial, steuert Schicht- & Weg-Schieberegler, Abspielen und einen
 * vereinfachten 3D-Druckkopf mit Düse an der aktuellen Position.
 */
import * as THREE from "three";

const MAX_SLOTS = 16;

const VERT_SHADER = /* glsl */ `
attribute float aType;
attribute float aTool;
attribute float aLayer;

uniform vec3 uTypeColors[16];
uniform vec3 uToolColors[16];
uniform float uTypeVisible[16];
uniform int uColorMode;
uniform float uCurrentLayer;
uniform float uOnlyCurrentLayer;

varying vec3 vColor;
varying float vAlpha;

vec3 pickColor(vec3 palette[16], int idx) {
  for (int i = 0; i < 16; i++) {
    if (i == idx) return palette[i];
  }
  return vec3(0.6, 0.7, 0.8);
}

float pickVis(float vis[16], int idx) {
  for (int i = 0; i < 16; i++) {
    if (i == idx) return vis[i];
  }
  return 1.0;
}

void main() {
  int tIdx = int(aType + 0.5);
  int toolIdx = int(aTool + 0.5);

  float visible = pickVis(uTypeVisible, tIdx);
  if (uOnlyCurrentLayer > 0.5 && aLayer < uCurrentLayer - 0.5) {
    visible = 0.0;
  }

  vec3 baseCol = (uColorMode == 1 && tIdx != 12)
    ? pickColor(uToolColors, toolIdx)
    : pickColor(uTypeColors, tIdx);

  bool isCurrent = aLayer >= uCurrentLayer - 0.5;
  if (!isCurrent) {
    // Vorherige Schichten deutlich abdunkeln, damit Infill & Wände der aktuellen Schicht klar lesbar bleiben
    baseCol = mix(baseCol, vec3(0.11, 0.16, 0.23), 0.62);
    vAlpha = visible * (tIdx == 12 ? 0.10 : 0.65);
  } else {
    vAlpha = visible * (tIdx == 12 ? 0.52 : 1.0);
  }

  vColor = baseCol;
  gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
}
`;

const FRAG_SHADER = /* glsl */ `
varying vec3 vColor;
varying float vAlpha;

void main() {
  if (vAlpha <= 0.01) discard;
  gl_FragColor = vec4(vColor, vAlpha);
}
`;

function hexToVec3(hex) {
  const c = new THREE.Color(hex || "#94a3b8");
  return new THREE.Vector3(c.r, c.g, c.b);
}

function makePalette(entries, fallbackHex = "#94a3b8") {
  const out = [];
  for (let i = 0; i < MAX_SLOTS; i++) {
    out.push(hexToVec3(entries[i] || fallbackHex));
  }
  return out;
}

/**
 * Decodiert ein STPG-Binärpaket (Zero-Copy Views auf denselben ArrayBuffer).
 */
export function parseSTPG(arrayBuffer) {
  if (!arrayBuffer || arrayBuffer.byteLength < 32) {
    throw new Error("Ungültiges G-Code-Vorschaupaket (zu kurz)");
  }
  const view = new DataView(arrayBuffer);
  const magic =
    String.fromCharCode(view.getUint8(0), view.getUint8(1), view.getUint8(2), view.getUint8(3));
  if (magic !== "STPG") {
    throw new Error(`Unbekanntes G-Code-Format: ${magic}`);
  }
  const version = view.getUint32(4, true);
  if (version !== 1) {
    throw new Error(`Nicht unterstützte G-Code-Vorschauversion: ${version}`);
  }
  const jsonLen = view.getUint32(8, true);
  const segCount = view.getUint32(12, true);
  const metaText = new TextDecoder("utf-8").decode(new Uint8Array(arrayBuffer, 32, jsonLen));
  const meta = JSON.parse(metaText);

  const posOff = 32 + jsonLen;
  const posBytes = segCount * 6 * 4;
  const typOff = posOff + posBytes;
  const typBytes = segCount * 2;
  const tolOff = typOff + typBytes;
  const tolBytes = segCount * 2;
  const layOff = tolOff + tolBytes;

  const positions = new Float32Array(arrayBuffer, posOff, segCount * 6);
  const types = new Uint8Array(arrayBuffer, typOff, segCount * 2);
  const tools = new Uint8Array(arrayBuffer, tolOff, segCount * 2);
  const layers = new Uint16Array(arrayBuffer, layOff, segCount * 2);

  return { meta, segCount, positions, types, tools, layers };
}

/**
 * Vereinfachter 3D-Druckkopf (Z-Up). Düsenspitze liegt exakt im lokalen Ursprung (0, 0, 0).
 */
function buildPrinthead() {
  const group = new THREE.Group();
  group.name = "gcode-printhead";

  // 1. Messing-Düse: Spitze exakt bei z = 0, Kegel nach oben (z = 0..4.5)
  const coneGeo = new THREE.ConeGeometry(2.1, 4.5, 16);
  coneGeo.rotateX(-Math.PI / 2); // Spitze zeigt nach -Z
  const brassMat = new THREE.MeshStandardMaterial({
    color: 0xd9a13b,
    metalness: 0.78,
    roughness: 0.28,
  });
  const cone = new THREE.Mesh(coneGeo, brassMat);
  cone.position.set(0, 0, 2.25);
  group.add(cone);

  // Sechskant-Düsenbund (z = 4.5..7.2)
  const hexGeo = new THREE.CylinderGeometry(3.2, 3.2, 2.7, 6);
  hexGeo.rotateX(Math.PI / 2);
  const hex = new THREE.Mesh(hexGeo, brassMat);
  hex.position.set(0, 0, 5.85);
  group.add(hex);

  // Leuchtender Extrusions-Indikator an der Düsenspitze
  const tipGeo = new THREE.SphereGeometry(0.95, 12, 10);
  const tipMat = new THREE.MeshBasicMaterial({
    color: 0xff8c24,
    transparent: true,
    opacity: 0.9,
  });
  const tipGlow = new THREE.Mesh(tipGeo, tipMat);
  tipGlow.position.set(0, 0, 0.35);
  group.add(tipGlow);

  // 2. Heizblock + Silikonsocke (z = 7.2..16.2)
  const blockGeo = new THREE.BoxGeometry(20, 16, 9);
  const sockMat = new THREE.MeshStandardMaterial({
    color: 0x1e293b,
    roughness: 0.65,
    metalness: 0.15,
  });
  const block = new THREE.Mesh(blockGeo, sockMat);
  block.position.set(0, 1.5, 11.7);
  group.add(block);

  // 3. Heatbreak / Kühlkörper (z = 16.2..24)
  const sinkGeo = new THREE.CylinderGeometry(5.5, 4.5, 7.8, 16);
  sinkGeo.rotateX(Math.PI / 2);
  const aluMat = new THREE.MeshStandardMaterial({
    color: 0x94a3b8,
    metalness: 0.7,
    roughness: 0.35,
  });
  const sink = new THREE.Mesh(sinkGeo, aluMat);
  sink.position.set(0, 0, 20.1);
  group.add(sink);

  // 4. Vereinfachtes Toolhead-Gehäuse (z = 24..60, leicht transparent für freie Sicht auf die Düse)
  const bodyGeo = new THREE.BoxGeometry(42, 34, 36);
  const bodyMat = new THREE.MeshStandardMaterial({
    color: 0x263244,
    roughness: 0.5,
    metalness: 0.25,
    transparent: true,
    opacity: 0.82,
  });
  const body = new THREE.Mesh(bodyGeo, bodyMat);
  body.position.set(0, 4, 42);
  group.add(body);

  // Akzent-Lüfterring vorne (-Y)
  const fanGeo = new THREE.TorusGeometry(11, 1.6, 10, 24);
  fanGeo.rotateX(Math.PI / 2);
  const fanMat = new THREE.MeshStandardMaterial({
    color: 0x38bdf8,
    roughness: 0.35,
    metalness: 0.4,
  });
  const fan = new THREE.Mesh(fanGeo, fanMat);
  fan.position.set(0, -13.4, 42);
  group.add(fan);

  // Bauteillüfter-Ducts links & rechts
  const ductGeo = new THREE.BoxGeometry(6, 12, 16);
  const ductMat = new THREE.MeshStandardMaterial({
    color: 0x334155,
    roughness: 0.55,
    metalness: 0.2,
    transparent: true,
    opacity: 0.85,
  });
  for (const sx of [-15, 15]) {
    const duct = new THREE.Mesh(ductGeo, ductMat);
    duct.position.set(sx, 0, 18);
    duct.rotation.y = sx > 0 ? 0.28 : -0.28;
    group.add(duct);
  }

  group.userData.tipGlow = tipGlow;
  group.userData.tipMat = tipMat;
  return group;
}

export class GcodeViewer {
  constructor(parentGroup, callbacks = {}) {
    this.root = parentGroup;
    this.cb = callbacks; // { onStateChange, onBoundsChange }
    this.data = null;
    this.lines = null;
    this.geometry = null;
    this.material = null;
    this.printhead = buildPrinthead();
    this.printhead.visible = false;
    this.root.add(this.printhead);

    this.state = {
      file: null,
      project: null,
      layerIdx: 0,
      moveIdx: 0,          // Segment-Index innerhalb der aktuellen Schicht (0..layerLen)
      moveFrac: 0.0,       // Feine Interpolation [0..1) für flüssiges Abspielen
      playing: false,
      playScope: "global", // "layer" | "global"
      speed: 2,            // Geschwindigkeitsfaktor
      colorMode: "type",   // "type" | "tool"
      onlyCurrentLayer: false,
      showPrinthead: true,
      typeVisible: new Array(MAX_SLOTS).fill(1),
    };
    this.state.typeVisible[12] = 0; // Leerfahrten standardmässig aus
    this._lastFrameMs = 0;
    this._cacheKey = null;
  }

  disposeGeometry() {
    if (this.lines) {
      this.root.remove(this.lines);
      this.lines = null;
    }
    if (this.geometry) {
      this.geometry.dispose();
      this.geometry = null;
    }
    if (this.material) {
      this.material.dispose();
      this.material = null;
    }
    this.data = null;
    this._cacheKey = null;
    this.printhead.visible = false;
    this.state.playing = false;
  }

  hasData() {
    return !!(this.data && this.data.segCount > 0);
  }

  getCacheKey() {
    return this._cacheKey;
  }

  loadBinary(arrayBuffer, project, file, cacheKey = null) {
    this.disposeGeometry();
    const parsed = parseSTPG(arrayBuffer);
    this.data = parsed;
    this._cacheKey = cacheKey || `${project}:${file}`;
    this.state.project = project;
    this.state.file = file;
    this.state.playing = false;

    // Sichtbarkeits-Defaults aus Metadaten übernehmen (ohne Nutzer-Toggle bei gleichem Typ zu verlieren? Beim neuen Laden Defaults)
    this.state.typeVisible = new Array(MAX_SLOTS).fill(1);
    for (const td of parsed.meta.types || []) {
      if (td.id >= 0 && td.id < MAX_SLOTS) {
        this.state.typeVisible[td.id] = td.defaultVisible === false ? 0 : 1;
      }
    }

    const typePalette = new Array(MAX_SLOTS).fill("#94a3b8");
    for (const td of parsed.meta.types || []) {
      if (td.id >= 0 && td.id < MAX_SLOTS) typePalette[td.id] = td.color;
    }
    const toolPalette = new Array(MAX_SLOTS).fill("#38bdf8");
    for (const tl of parsed.meta.tools || []) {
      if (tl.tool >= 0 && tl.tool < MAX_SLOTS) toolPalette[tl.tool] = tl.color;
    }

    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(parsed.positions, 3));
    geo.setAttribute("aType", new THREE.BufferAttribute(parsed.types, 1));
    geo.setAttribute("aTool", new THREE.BufferAttribute(parsed.tools, 1));
    geo.setAttribute("aLayer", new THREE.BufferAttribute(parsed.layers, 1));

    const bb = parsed.meta.bbox;
    if (bb && bb.length === 2) {
      geo.boundingBox = new THREE.Box3(
        new THREE.Vector3(bb[0][0], bb[0][1], bb[0][2]),
        new THREE.Vector3(bb[1][0], bb[1][1], bb[1][2])
      );
      geo.boundingSphere = geo.boundingBox.getBoundingSphere(new THREE.Sphere());
    }

    const mat = new THREE.ShaderMaterial({
      vertexShader: VERT_SHADER,
      fragmentShader: FRAG_SHADER,
      transparent: true,
      depthWrite: true,
      uniforms: {
        uTypeColors: { value: makePalette(typePalette) },
        uToolColors: { value: makePalette(toolPalette) },
        uTypeVisible: { value: this.state.typeVisible.slice() },
        uColorMode: { value: this.state.colorMode === "tool" ? 1 : 0 },
        uCurrentLayer: { value: 0 },
        uOnlyCurrentLayer: { value: this.state.onlyCurrentLayer ? 1.0 : 0.0 },
      },
    });

    const lines = new THREE.LineSegments(geo, mat);
    lines.frustumCulled = false; // DrawRange wechselt dynamisch
    this.geometry = geo;
    this.material = mat;
    this.lines = lines;
    this.root.add(lines);

    // Start: oberste Schicht komplett anzeigen
    const lastLayer = Math.max(0, (parsed.meta.layers?.length || 1) - 1);
    this.setLayer(lastLayer, true);

    if (this.cb.onBoundsChange && geo.boundingBox && !geo.boundingBox.isEmpty()) {
      this.cb.onBoundsChange(geo.boundingBox.clone());
    }
    return parsed.meta;
  }

  getCurrentLayerMeta() {
    if (!this.data) return null;
    const layers = this.data.meta.layers || [];
    if (!layers.length) return null;
    const idx = Math.max(0, Math.min(this.state.layerIdx, layers.length - 1));
    return layers[idx];
  }

  setLayer(idx, toEnd = true) {
    if (!this.data) return;
    const layers = this.data.meta.layers || [];
    if (!layers.length) return;
    const clamped = Math.max(0, Math.min(Math.round(idx), layers.length - 1));
    this.state.layerIdx = clamped;
    const lay = layers[clamped];
    const countInLayer = Math.max(0, lay.seg_end - lay.seg_start);
    this.state.moveIdx = toEnd ? countInLayer : 0;
    this.state.moveFrac = 0;
    this._applyVisuals();
    this._notify();
  }

  setMoveInLayer(moveIdx) {
    if (!this.data) return;
    const lay = this.getCurrentLayerMeta();
    if (!lay) return;
    const maxMove = Math.max(0, lay.seg_end - lay.seg_start);
    this.state.moveIdx = Math.max(0, Math.min(Math.round(moveIdx), maxMove));
    this.state.moveFrac = 0;
    this._applyVisuals();
    this._notify();
  }

  setGlobalMove(absSegIdx) {
    if (!this.data) return;
    const layers = this.data.meta.layers || [];
    if (!layers.length) return;
    const total = this.data.segCount;
    const target = Math.max(0, Math.min(Math.round(absSegIdx), total));

    // Binärsuche nach der Schicht, die das Ziel-Segment enthält
    let lo = 0;
    let hi = layers.length - 1;
    let chosen = hi;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      const lay = layers[mid];
      if (target < lay.seg_start) {
        hi = mid - 1;
      } else if (target > lay.seg_end) {
        lo = mid + 1;
      } else {
        chosen = mid;
        // Bei exakt seg_end (Grenze zur nächsten Schicht) bleiben wir am Ende der aktuellen Schicht,
        // ausser es ist das allererste Segment 0
        break;
      }
    }
    const lay = layers[chosen];
    this.state.layerIdx = chosen;
    this.state.moveIdx = Math.max(0, Math.min(target - lay.seg_start, lay.seg_end - lay.seg_start));
    this.state.moveFrac = 0;
    this._applyVisuals();
    this._notify();
  }

  setPlaying(playing, scope = null) {
    if (!this.data) return;
    const next = !!playing;
    const nextScope = scope === "layer" || scope === "global" ? scope : this.state.playScope;
    if (this.state.playing === next && this.state.playScope === nextScope) return;
    this.state.playScope = nextScope;
    if (next) {
      const layers = this.data.meta.layers || [];
      const lay = this.getCurrentLayerMeta();
      const maxMove = lay ? Math.max(0, lay.seg_end - lay.seg_start) : 0;
      if (nextScope === "layer") {
        // Schicht-Abspielen: wenn am Ende dieser Schicht, am Anfang dieser Schicht neu starten
        if (this.state.moveIdx >= maxMove) {
          this.state.moveIdx = 0;
          this.state.moveFrac = 0;
        }
      } else {
        // Gesamt-Abspielen: wenn ganz am Ende des gesamten Drucks, bei Schicht 0 starten
        if (this.state.layerIdx >= layers.length - 1 && this.state.moveIdx >= maxMove) {
          this.state.layerIdx = 0;
          this.state.moveIdx = 0;
          this.state.moveFrac = 0;
        }
      }
      this._lastFrameMs = performance.now();
    }
    this.state.playing = next;
    this._applyVisuals();
    this._notify();
  }

  setSpeed(speed) {
    this.state.speed = Math.max(0.25, Number(speed) || 2);
    this._notify();
  }

  setColorMode(mode) {
    this.state.colorMode = mode === "tool" ? "tool" : "type";
    if (this.material) {
      this.material.uniforms.uColorMode.value = this.state.colorMode === "tool" ? 1 : 0;
    }
    this._notify();
  }

  setOnlyCurrentLayer(flag) {
    this.state.onlyCurrentLayer = !!flag;
    if (this.material) {
      this.material.uniforms.uOnlyCurrentLayer.value = this.state.onlyCurrentLayer ? 1.0 : 0.0;
    }
    this._applyVisuals();
    this._notify();
  }

  setShowPrinthead(flag) {
    this.state.showPrinthead = !!flag;
    this._applyVisuals();
    this._notify();
  }

  setTypeVisible(typeId, visible) {
    if (typeId < 0 || typeId >= MAX_SLOTS) return;
    this.state.typeVisible[typeId] = visible ? 1 : 0;
    if (this.material) {
      this.material.uniforms.uTypeVisible.value = this.state.typeVisible.slice();
    }
    this._notify();
  }

  tick(nowMs) {
    if (!this.state.playing || !this.data) return false;
    const dt = Math.min(0.1, Math.max(0, (nowMs - (this._lastFrameMs || nowMs)) / 1000));
    this._lastFrameMs = nowMs;
    if (dt <= 0) return false;

    const layers = this.data.meta.layers || [];
    const lay = this.getCurrentLayerMeta();
    if (!lay) {
      this.state.playing = false;
      return false;
    }

    // Weg-Geschwindigkeit in mm/s: bei 1x ca. 65 mm/s realitätsnah, mit speed skaliert
    let distBudget = 65.0 * this.state.speed * dt;
    const pos = this.data.positions;
    let layerIdx = this.state.layerIdx;
    let moveIdx = this.state.moveIdx;
    let frac = this.state.moveFrac;

    let guard = 0;
    while (distBudget > 0 && guard++ < 8000) {
      const curLay = layers[layerIdx];
      const maxMove = Math.max(0, curLay.seg_end - curLay.seg_start);
      if (moveIdx >= maxMove) {
        if (this.state.playScope === "global" && layerIdx + 1 < layers.length) {
          layerIdx += 1;
          moveIdx = 0;
          frac = 0;
          continue;
        } else {
          this.state.playing = false;
          frac = 0;
          break;
        }
      }
      const segAbs = curLay.seg_start + moveIdx;
      const base = segAbs * 6;
      const dx = pos[base + 3] - pos[base];
      const dy = pos[base + 4] - pos[base + 1];
      const dz = pos[base + 5] - pos[base + 2];
      const segLen = Math.max(0.05, Math.hypot(dx, dy, dz));
      const remLen = segLen * (1.0 - frac);
      if (distBudget >= remLen) {
        distBudget -= remLen;
        moveIdx += 1;
        frac = 0;
      } else {
        frac += distBudget / segLen;
        distBudget = 0;
      }
    }

    this.state.layerIdx = layerIdx;
    this.state.moveIdx = moveIdx;
    this.state.moveFrac = frac;
    this._applyVisuals();
    this._notify();
    return true;
  }

  getNozzleInfo() {
    if (!this.data || !this.data.segCount) return null;
    const lay = this.getCurrentLayerMeta();
    if (!lay) return null;
    const pos = this.data.positions;
    const types = this.data.types;
    const tools = this.data.tools;
    const maxMove = Math.max(0, lay.seg_end - lay.seg_start);

    let segAbs;
    let x, y, z;
    if (this.state.moveIdx === 0 && this.state.moveFrac === 0) {
      segAbs = Math.min(lay.seg_start, this.data.segCount - 1);
      const b = segAbs * 6;
      x = pos[b];
      y = pos[b + 1];
      z = pos[b + 2];
    } else if (this.state.moveIdx < maxMove && this.state.moveFrac > 0) {
      segAbs = lay.seg_start + this.state.moveIdx;
      const b = segAbs * 6;
      const f = this.state.moveFrac;
      x = pos[b] + (pos[b + 3] - pos[b]) * f;
      y = pos[b + 1] + (pos[b + 4] - pos[b + 1]) * f;
      z = pos[b + 2] + (pos[b + 5] - pos[b + 2]) * f;
    } else {
      segAbs = Math.max(0, Math.min(lay.seg_start + this.state.moveIdx - 1, this.data.segCount - 1));
      const b = segAbs * 6;
      x = pos[b + 3];
      y = pos[b + 4];
      z = pos[b + 5];
    }

    const typeId = types[segAbs * 2];
    const toolId = tools[segAbs * 2];
    const td = (this.data.meta.types || [])[typeId];
    return {
      x,
      y,
      z,
      typeId,
      typeLabel: td?.label || "Unbekannt",
      typeColor: td?.color || "#94a3b8",
      toolId,
      extruding: typeId !== 12,
    };
  }

  _applyVisuals() {
    if (!this.data || !this.geometry || !this.material) return;
    const lay = this.getCurrentLayerMeta();
    if (!lay) return;

    const visibleSegs = Math.min(this.data.segCount, lay.seg_start + this.state.moveIdx);
    if (this.state.onlyCurrentLayer) {
      const startSeg = Math.min(this.data.segCount, lay.seg_start);
      const countSeg = Math.max(0, visibleSegs - startSeg);
      this.geometry.setDrawRange(startSeg * 2, countSeg * 2);
    } else {
      this.geometry.setDrawRange(0, visibleSegs * 2);
    }
    this.material.uniforms.uCurrentLayer.value = this.state.layerIdx;

    const nozzle = this.getNozzleInfo();
    if (nozzle && this.state.showPrinthead) {
      this.printhead.visible = true;
      this.printhead.position.set(nozzle.x, nozzle.y, nozzle.z);
      const tipGlow = this.printhead.userData.tipGlow;
      const tipMat = this.printhead.userData.tipMat;
      if (tipGlow && tipMat) {
        tipGlow.visible = nozzle.extruding;
        if (nozzle.extruding) {
          tipMat.color.set(nozzle.typeColor);
        }
      }
    } else {
      this.printhead.visible = false;
    }
  }

  _notify() {
    if (this.cb.onStateChange) {
      this.cb.onStateChange(this.getSnapshot());
    }
  }

  getSnapshot() {
    if (!this.data) return null;
    const layers = this.data.meta.layers || [];
    const lay = this.getCurrentLayerMeta();
    const maxMove = lay ? Math.max(0, lay.seg_end - lay.seg_start) : 0;
    const totalSegs = this.data.segCount || 0;
    const globalMoveIdx = lay ? Math.min(totalSegs, lay.seg_start + this.state.moveIdx) : 0;
    return {
      meta: this.data.meta,
      layerIdx: this.state.layerIdx,
      layerCount: layers.length,
      layer: lay,
      moveIdx: this.state.moveIdx,
      maxMove,
      globalMoveIdx,
      totalSegs,
      progressPct: totalSegs > 0 ? (globalMoveIdx / totalSegs) * 100 : 0,
      playing: this.state.playing,
      playScope: this.state.playScope,
      speed: this.state.speed,
      colorMode: this.state.colorMode,
      onlyCurrentLayer: this.state.onlyCurrentLayer,
      showPrinthead: this.state.showPrinthead,
      typeVisible: this.state.typeVisible,
      nozzle: this.getNozzleInfo(),
    };
  }
}

"""Mehrteilige 3MF im Bambu/Orca-Projektformat: EIN Objekt mit mehreren Teilkörpern,
jeder Teilkörper mit eigenem Filament (Extruder-Nummer, 1-basiert).

Aufbau (wie Bambu Studio / OrcaSlicer / Creality Print es schreiben):
  [Content_Types].xml, _rels/.rels
  3D/3dmodel.model                 Elternobjekt mit <components> → p:path Objects/object_1.model
  3D/_rels/3dmodel.model.rels
  3D/Objects/object_1.model        die Netze der Teilkörper
  Metadata/model_settings.config   Objekt/Teile mit Metadaten name und extruder
"""

from __future__ import annotations

import re
import uuid
import zipfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

import numpy as np

from .meshcheck import weld

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS_BBS = "http://schemas.bambulab.com/package/2021"
IDENT = "1 0 0 0 1 0 0 0 1 0 0 0"


def _mesh_xml(obj_id: int, tris: np.ndarray) -> str:
    verts, faces = weld(tris, decimals=5)
    v = "".join(f'<vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in verts)
    t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return (f'<object id="{obj_id}" p:UUID="{uuid.uuid4()}" type="model"><mesh>'
            f"<vertices>{v}</vertices><triangles>{t}</triangles></mesh></object>")


def _format_transform(dx: float = 0.0, dy: float = 0.0, dz: float = 0.0) -> str:
    if abs(dx) < 1e-9 and abs(dy) < 1e-9 and abs(dz) < 1e-9:
        return IDENT
    return f"1 0 0 0 1 0 0 0 1 {dx:.5f} {dy:.5f} {dz:.5f}"


def write_multiobject_3mf(path: str | Path, objects: list[dict],
                          center_objects: bool | None = None) -> Path:
    """Mehrere getrennte Objekte im Bambu/Orca-3MF-Projektformat schreiben.

    objects: Liste von Dicts:
      {
        "name": str,
        "extruder": int (optional, 1-basiert; Standard aus erstem Teil),
        "settings": dict[str, Any] (optional, Slicer-Overrides auf Objektebene),
        "parts": [
          {
            "name": str,
            "tris": np.ndarray (N, 3, 3) in Bettkoordinaten,
            "extruder": int (1-basiert),
            "settings": dict[str, Any] (optional, Slicer-Overrides auf Part-Ebene),
            "subtype": str (optional, Standard "normal_part"),
          },
          ...
        ],
      }

    Bei mehreren Objekten (`len(objects) > 1`, oder `center_objects=True`) wird jedes Objekt
    um seine eigene Bounding-Box-Mitte lokalisiert und per `<build><item transform=…>` sowie
    `<assemble_item>` exakt an seine Bettposition gestellt, damit Slicer (OrcaSlicer, Creality
    Print) sie für „Nach Objekt drucken“ und individuelle Einstellungen als getrennte Objekte
    erkennen.
    """
    if not objects:
        raise ValueError("write_multiobject_3mf benötigt mindestens ein Objekt")
    path = Path(path)
    do_center = (len(objects) > 1) if center_objects is None else bool(center_objects)

    mesh_xml_parts: list[str] = []
    main_objects_xml: list[str] = []
    build_items_xml: list[str] = []
    settings_objects_xml: list[str] = []
    plate_instances_xml: list[str] = []
    assemble_items_xml: list[str] = []

    next_mesh_id = 1
    # Eltern-Objekt-IDs starten nach allen Mesh-IDs (eindeutig im 3MF-Paket)
    total_parts = sum(len(obj.get("parts") or []) for obj in objects)
    next_parent_id = total_parts + 1

    for obj_idx, obj in enumerate(objects):
        parts_in = obj.get("parts") or []
        if not parts_in:
            raise ValueError(f"Objekt '{obj.get('name') or obj_idx}' hat keine Teilkörper")
        obj_name = str(obj.get("name") or parts_in[0].get("name") or f"Objekt {obj_idx + 1}")
        obj_settings = obj.get("settings") or {}
        first_ext = int(obj.get("extruder") or parts_in[0].get("extruder") or 1)
        parent_id = next_parent_id
        next_parent_id += 1

        if do_center:
            all_pts = np.concatenate([np.asarray(p["tris"], dtype=np.float64).reshape(-1, 3) for p in parts_in], axis=0)
            pmin = all_pts.min(axis=0)
            pmax = all_pts.max(axis=0)
            cx, cy, cz = (0.5 * (pmin + pmax)).tolist()
        else:
            cx, cy, cz = 0.0, 0.0, 0.0
        tf = _format_transform(cx, cy, cz)

        comps_xml: list[str] = []
        parts_cfg_xml: list[str] = []
        for p in parts_in:
            mesh_id = next_mesh_id
            next_mesh_id += 1
            tris = np.asarray(p["tris"], dtype=np.float64)
            if do_center:
                tris = tris - np.array([cx, cy, cz], dtype=np.float64)
            mesh_xml_parts.append(_mesh_xml(mesh_id, tris))
            comps_xml.append(
                f'<component p:path="/3D/Objects/object_1.model" objectid="{mesh_id}" '
                f'p:UUID="{uuid.uuid4()}" transform="{IDENT}"/>'
            )
            p_name = str(p.get("name") or f"Teil {mesh_id}")
            p_ext = int(p.get("extruder") or first_ext)
            p_sub = str(p.get("subtype") or "normal_part")
            p_settings = p.get("settings") or {}
            parts_cfg_xml.append(
                f'<part id="{mesh_id}" subtype={quoteattr(p_sub)}>'
                f'<metadata key="name" value={quoteattr(p_name)}/>'
                f'<metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>'
                f'<metadata key="extruder" value="{p_ext}"/>'
                + "".join(f'<metadata key={quoteattr(str(k))} value={quoteattr(str(v))}/>'
                          for k, v in p_settings.items())
                + '</part>'
            )

        main_objects_xml.append(
            f'<object id="{parent_id}" p:UUID="{uuid.uuid4()}" type="model">'
            f'<components>{"".join(comps_xml)}</components></object>'
        )
        build_items_xml.append(
            f'<item objectid="{parent_id}" p:UUID="{uuid.uuid4()}" transform="{tf}" printable="1"/>'
        )
        obj_meta_xml = "".join(
            f'<metadata key={quoteattr(str(k))} value={quoteattr(str(v))}/>'
            for k, v in obj_settings.items()
        )
        settings_objects_xml.append(
            f'<object id="{parent_id}">'
            f'<metadata key="name" value={quoteattr(obj_name)}/>'
            f'<metadata key="extruder" value="{first_ext}"/>'
            f'{obj_meta_xml}{"".join(parts_cfg_xml)}</object>'
        )
        plate_instances_xml.append(
            f'<model_instance><metadata key="object_id" value="{parent_id}"/>'
            f'<metadata key="instance_id" value="0"/>'
            f'<metadata key="identify_id" value="{obj_idx + 1}"/></model_instance>'
        )
        if do_center:
            assemble_items_xml.append(
                f'<assemble_item object_id="{parent_id}" instance_id="0" '
                f'transform="{tf}" offset="0 0 0" />'
            )

    title = str(objects[0].get("name") or "teil") if len(objects) == 1 else f"{len(objects)} Objekte"
    objects_model = (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<model unit="millimeter" xml:lang="en-US" xmlns="{NS_CORE}" xmlns:BambuStudio="{NS_BBS}" '
        f'xmlns:p="{NS_PROD}" requiredextensions="p"><metadata name="BambuStudio:3mfVersion">1</metadata>'
        f'<resources>{"".join(mesh_xml_parts)}</resources><build/></model>'
    )
    main_model = (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<model unit="millimeter" xml:lang="en-US" xmlns="{NS_CORE}" xmlns:BambuStudio="{NS_BBS}" '
        f'xmlns:p="{NS_PROD}" requiredextensions="p">'
        f'<metadata name="Application">BambuStudio-01.09.00.70</metadata>'
        f'<metadata name="BambuStudio:3mfVersion">1</metadata>'
        f'<metadata name="Title">{quoteattr(title)[1:-1]}</metadata>'
        f'<resources>{"".join(main_objects_xml)}</resources>'
        f'<build p:UUID="{uuid.uuid4()}">{"".join(build_items_xml)}</build></model>'
    )
    assemble_xml = f'<assemble>{"".join(assemble_items_xml)}</assemble>' if assemble_items_xml else ""
    model_settings = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>'
        f'{"".join(settings_objects_xml)}'
        '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value=""/>'
        '<metadata key="locked" value="false"/>'
        f'{"".join(plate_instances_xml)}'
        f'</plate>{assemble_xml}</config>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        '<Default Extension="config" ContentType="text/xml"/></Types>')
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
    model_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/Objects/object_1.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", main_model)
        z.writestr("3D/_rels/3dmodel.model.rels", model_rels)
        z.writestr("3D/Objects/object_1.model", objects_model)
        z.writestr("Metadata/model_settings.config", model_settings)
    return path


def write_multipart_3mf(path: str | Path, bodies: list[tuple[str, np.ndarray, int]],
                        object_name: str = "teil", settings: dict[str, dict] | None = None) -> Path:
    """bodies: [(name, Dreiecke (n,3,3) in Bettkoordinaten, extruder 1-basiert), …]
    settings: {name: {Slicer-Schlüssel: Wert}} – Prozess-Einstellungen nur für diesen Teilkörper."""
    settings = settings or {}
    parts = [
        {"name": name, "tris": tris, "extruder": int(ext), "settings": settings.get(name, {})}
        for name, tris, ext in bodies
    ]
    return write_multiobject_3mf(
        path,
        [{"name": object_name, "extruder": int(bodies[0][2]), "parts": parts}],
        center_objects=False,
    )


def embed_project_settings(path: str | Path, settings: dict, app_version: str = "7.3.1") -> Path:
    """Metadata/project_settings.config (aufgelöste Drucker-/Prozess-/Filamenteinstellungen) und
    Metadata/creality.config in die 3MF schreiben.

    Creality Print 7.3 beim CLI-Slicen:
    - stürzt bei einer 3MF ohne project_settings.config ab (0xC0000005) und lehnt
      --load-settings/--load-filaments bei 3MF-Projekten ab – die Einstellungen müssen also hinein;
    - ignoriert die Extruder-Zuordnung der Teile, wenn die Datei nicht als Creality-Datei erkannt wird
      (Log: "role filament migration: is_creality=false") – darum creality.config und Application."""
    import json
    path = Path(path)
    skip = {"Metadata/project_settings.config", "Metadata/creality.config"}
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist() if n not in skip}
    files["Metadata/project_settings.config"] = json.dumps(settings, indent=4, ensure_ascii=False).encode("utf-8")
    files["Metadata/creality.config"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>'
        '<metadata key="Company" value="Creality"/><metadata key="Application" value="Creality_Print"/>'
        f'<metadata key="AppVersion" value="{app_version}"/><metadata key="AppStage" value="Release"/>'
        '<metadata key="FileVersion" value="1.0"/><metadata key="FileType" value="Undefined"/></config>'
    ).encode("utf-8")
    main = files["3D/3dmodel.model"].decode("utf-8")
    main = re.sub(r'(<metadata name="Application">)[^<]*(</metadata>)', rf"\g<1>Creality_Print V{app_version}\g<2>",
                  main, count=1)
    files["3D/3dmodel.model"] = main.encode("utf-8")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)
    return path


def read_parts(path: str | Path) -> list[dict]:
    """Zum Testen: Teile mit Extruder und Dreieckszahl aus einer geschriebenen 3MF lesen."""
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(path) as z:
        cfg = ET.fromstring(z.read("Metadata/model_settings.config"))
        objs = ET.fromstring(z.read("3D/Objects/object_1.model"))
    ns = {"m": NS_CORE}
    tri_count = {o.get("id"): len(o.findall(".//m:triangle", ns)) for o in objs.findall(".//m:object", ns)}
    out = []
    for part in cfg.iter("part"):
        md = {m.get("key"): m.get("value") for m in part.findall("metadata")}
        settings = {k: v for k, v in md.items() if k not in ("name", "matrix", "extruder")}
        out.append({"id": part.get("id"), "name": md.get("name"), "extruder": int(md.get("extruder")),
                    "subtype": part.get("subtype", "normal_part"), "settings": settings,
                    "triangles": tri_count.get(part.get("id"))})
    return out


def read_objects(path: str | Path) -> list[dict]:
    """Zum Testen: Getrennte Objekte samt Einstellungen und Teilkörpern aus einer 3MF lesen."""
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(path) as z:
        cfg = ET.fromstring(z.read("Metadata/model_settings.config"))
        objs = ET.fromstring(z.read("3D/Objects/object_1.model"))
        main = ET.fromstring(z.read("3D/3dmodel.model"))
    ns = {"m": NS_CORE}
    tri_count = {o.get("id"): len(o.findall(".//m:triangle", ns)) for o in objs.findall(".//m:object", ns)}
    transforms = {it.get("objectid"): it.get("transform", IDENT) for it in main.findall("m:build/m:item", ns)}
    result = []
    for obj in cfg.findall("object"):
        oid = obj.get("id")
        omd = {m.get("key"): m.get("value") for m in obj.findall("metadata")}
        oset = {k: v for k, v in omd.items() if k not in ("name", "extruder")}
        parts = []
        for part in obj.findall("part"):
            pmd = {m.get("key"): m.get("value") for m in part.findall("metadata")}
            pset = {k: v for k, v in pmd.items() if k not in ("name", "matrix", "extruder")}
            parts.append({
                "id": part.get("id"), "name": pmd.get("name"),
                "extruder": int(pmd.get("extruder") or omd.get("extruder") or 1),
                "subtype": part.get("subtype", "normal_part"),
                "settings": pset, "triangles": tri_count.get(part.get("id")),
            })
        result.append({
            "id": oid, "name": omd.get("name"), "extruder": int(omd.get("extruder") or 1),
            "transform": transforms.get(oid, IDENT), "settings": oset, "parts": parts,
        })
    return result

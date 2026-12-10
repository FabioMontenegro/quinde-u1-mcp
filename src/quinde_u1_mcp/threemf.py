"""Lectura de proyectos 3MF de Bambu Studio / OrcaSlicer / Snapmaker Orca."""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from lxml import etree

from . import paint

NS = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
P = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"


# The Snapmaker Orca CLI only honours plate/instance data of 3MFs it recognises as its own projects; with any
# other Application it moves objects to plates of its own (and --slice 1 can silently drop them).
ORCA_APPLICATION = "Snapmaker_Orca-2.4.1"


def parse_transform(s: Optional[str]) -> np.ndarray:
    """Matriz 4x4 a partir del formato 3MF (12 números, columnas)."""
    m = np.eye(4)
    if not s:
        return m
    a = [float(x) for x in s.split()]
    m[:3, 0] = a[0:3]
    m[:3, 1] = a[3:6]
    m[:3, 2] = a[6:9]
    m[:3, 3] = a[9:12]
    return m


def format_transform(m: np.ndarray) -> str:
    vals = list(m[:3, 0]) + list(m[:3, 1]) + list(m[:3, 2]) + list(m[:3, 3])
    return " ".join("%.9g" % v for v in vals)


@dataclass
class Part:
    id: str
    name: str
    subtype: str
    extruder: Optional[int]
    metadata: Dict[str, str] = field(default_factory=dict)


@dataclass
class Component:
    path: str  # archivo .model ("" = el propio 3dmodel.model)
    objectid: str
    transform: np.ndarray


@dataclass
class Obj:
    id: str
    name: str
    extruder: int
    parts: List[Part]
    components: List[Component]
    metadata: Dict[str, str]


@dataclass
class Item:
    objectid: str
    transform: np.ndarray
    raw: str  # texto original del <item>


class Project:
    """Proyecto 3MF cargado en memoria (archivos crudos + estructura)."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        with zipfile.ZipFile(self.path) as z:
            self.files: Dict[str, bytes] = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
        self.model_xml = self.files["3D/3dmodel.model"].decode("utf-8")
        self.settings: dict = json.loads(self.files.get("Metadata/project_settings.config", b"{}") or b"{}")
        self._parse()
        self._mesh_cache: Dict[Tuple[str, str], Tuple[np.ndarray, np.ndarray]] = {}

    # ------------------------------------------------------------------ parse
    def _parse(self) -> None:
        root = etree.fromstring(self.model_xml.encode("utf-8"))
        self.metadata = {m.get("name"): (m.text or "") for m in root.iterfind("m:metadata", NS)}
        comps: Dict[str, List[Component]] = {}
        self.inline_mesh_ids: set = set()
        for o in root.iterfind("m:resources/m:object", NS):
            cl = []
            for c in o.iterfind("m:components/m:component", NS):
                cl.append(Component(c.get(P + "path", "") or "", c.get("objectid"), parse_transform(c.get("transform"))))
            if o.find("m:mesh", NS) is not None:
                self.inline_mesh_ids.add(o.get("id"))
            comps[o.get("id")] = cl
        self.items: List[Item] = []
        for it in re.finditer(r"<item [^>]*/>", self.model_xml):
            el = etree.fromstring(it.group(0).replace("p:UUID", "UUID"))
            self.items.append(Item(el.get("objectid"), parse_transform(el.get("transform")), it.group(0)))

        ms_raw = self.files.get("Metadata/model_settings.config")
        self.objects: Dict[str, Obj] = {}
        self.plates: List[dict] = []
        if ms_raw:
            ms = etree.fromstring(ms_raw)
            for o in ms.iterfind("object"):
                md = {m.get("key"): m.get("value") for m in o.iterfind("metadata") if m.get("key")}
                parts = []
                for p in o.iterfind("part"):
                    pm = {m.get("key"): m.get("value") for m in p.iterfind("metadata") if m.get("key")}
                    ext = pm.get("extruder")
                    parts.append(Part(p.get("id"), pm.get("name", ""), p.get("subtype", "normal_part"),
                                      int(ext) if ext else None, pm))
                oid = o.get("id")
                self.objects[oid] = Obj(oid, md.get("name", f"objeto {oid}"), int(md.get("extruder", "1") or 1),
                                        parts, comps.get(oid, []), md)
            for pl in ms.iterfind("plate"):
                md = {m.get("key"): m.get("value") for m in pl.iterfind("metadata") if m.get("key")}
                insts = []
                for mi in pl.iterfind("model_instance"):
                    mm = {m.get("key"): m.get("value") for m in mi.iterfind("metadata") if m.get("key")}
                    insts.append((mm.get("object_id"), int(mm.get("instance_id", "0"))))
                self.plates.append({"id": int(md.get("plater_id", len(self.plates) + 1)), "instances": insts, "meta": md})
        # objetos sin model_settings (archivos simples)
        for oid, cl in comps.items():
            if oid not in self.objects and any(i.objectid == oid for i in self.items):
                self.objects[oid] = Obj(oid, f"objeto {oid}", 1, [], cl, {})
        if not self.plates:
            self.plates = [{"id": 1, "instances": [(i.objectid, 0) for i in self.items], "meta": {}}]

    # ----------------------------------------------------------------- meshes
    def _model_file(self, path: str) -> str:
        if not path:
            return "3D/3dmodel.model"
        return path.lstrip("/")

    def mesh(self, path: str, objectid: str) -> Tuple[np.ndarray, np.ndarray]:
        key = (path, objectid)
        if key not in self._mesh_cache:
            self._load_meshes(path)
        return self._mesh_cache.get(key, (np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64)))

    _VERT = re.compile(rb'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"')
    _TRI = re.compile(rb'<triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"')

    def _load_meshes(self, path: str) -> None:
        """Lee todas las mallas de un archivo .model en una sola pasada (rápido en archivos grandes)."""
        data = self.files[self._model_file(path)]
        for m in re.finditer(rb'<object\s+id="([^"]+)"[^>]*>(.*?)</object>', data, re.S):
            oid = m.group(1).decode()
            body = m.group(2)
            if b"<mesh" not in body:
                continue
            vs = self._VERT.findall(body)
            ts = self._TRI.findall(body)
            v = np.array(vs, dtype=float) if vs else np.zeros((0, 3))
            f = np.array(ts, dtype=np.int64) if ts else np.zeros((0, 3), dtype=np.int64)
            self._mesh_cache[(path, oid)] = (v, f)
            if not path:
                self._mesh_cache[("", oid)] = (v, f)

    def object_world_vertices(self, oid: str, item_transform: np.ndarray) -> np.ndarray:
        obj = self.objects[oid]
        pts = []
        for i, c in enumerate(obj.components):
            part = obj.parts[i] if i < len(obj.parts) else None
            if part is not None and part.subtype != "normal_part":
                continue  # bloqueadores, modificadores y piezas negativas no se imprimen
            v, _ = self.mesh(c.path, c.objectid)
            if len(v) == 0:
                continue
            T = item_transform @ c.transform
            pts.append((T @ np.c_[v, np.ones(len(v))].T).T[:, :3])
        if not obj.components and oid in self.inline_mesh_ids:
            v, _ = self.mesh("", oid)
            pts.append((item_transform @ np.c_[v, np.ones(len(v))].T).T[:, :3])
        return np.vstack(pts) if pts else np.zeros((0, 3))

    def model_parts(self, oid: str) -> List[Tuple[Part | None, np.ndarray, np.ndarray]]:
        """Partes de un objeto con su malla en coordenadas del objeto."""
        obj = self.objects[oid]
        out = []
        for i, c in enumerate(obj.components):
            v, f = self.mesh(c.path, c.objectid)
            vv = (c.transform @ np.c_[v, np.ones(len(v))].T).T[:, :3] if len(v) else v
            part = obj.parts[i] if i < len(obj.parts) else None
            out.append((part, vv, f))
        return out

    # --------------------------------------------------------------- análisis
    def plate_of(self, oid: str) -> int:
        for pl in self.plates:
            if any(o == oid for o, _ in pl["instances"]):
                return pl["id"]
        return 1

    def paint_states(self) -> Dict[str, Dict[int, int]]:
        """Conteo de estados de pintura por archivo .model."""
        out: Dict[str, Dict[int, int]] = {}
        for name, data in self.files.items():
            if not name.endswith(".model"):
                continue
            txt = data.decode("utf-8", errors="ignore")
            if "paint_color" not in txt:
                continue
            acc: Dict[int, int] = {}
            for s in re.findall(r'paint_color="([^"]*)"', txt):
                paint.count_states(paint.decode(s), acc)
            out[name] = acc
        return out

    def filaments(self) -> List[dict]:
        cols = self.settings.get("filament_colour", []) or []
        types = self.settings.get("filament_type", []) or []
        ids = self.settings.get("filament_settings_id", []) or []
        return [{"numero": i + 1, "hex": cols[i][:7] if i < len(cols) else None,
                 "tipo": types[i] if i < len(types) else None, "perfil": ids[i] if i < len(ids) else None}
                for i in range(len(cols))]

    def baseline(self) -> List[dict]:
        raw = self.files.get("Metadata/slice_info.config")
        out = []
        if not raw:
            return out
        try:
            root = etree.fromstring(raw)
        except etree.XMLSyntaxError:
            return out
        for pl in root.iterfind("plate"):
            md = {m.get("key"): m.get("value") for m in pl.iterfind("metadata")}
            if md.get("prediction"):
                out.append({"placa": int(md.get("index", 0)), "segundos": int(float(md["prediction"])),
                            "gramos": float(md.get("weight", 0) or 0), "impresora": md.get("printer_model_id")})
        return out

    def license(self) -> dict:
        lic = self.metadata.get("License", "") or ""
        commercial = lic.strip().upper() in {"CC0", "CC-BY", "BY", "CC BY", "BY-SA", "CC-BY-SA"}
        return {
            "licencia": lic or "desconocida",
            "titulo": self.metadata.get("Title", ""),
            "disenador": self.metadata.get("Designer", "") or self.metadata.get("ProfileUserName", ""),
            "permite_venta": commercial,
            "nota": ("La licencia permite uso comercial (revisa atribución)." if commercial else
                     "Esta licencia NO permite vender impresiones sin una licencia comercial del diseñador."),
        }


class _BytesIO:
    """Pequeño adaptador para iterparse sin copiar a disco."""

    def __init__(self, data: bytes):
        import io

        self._b = io.BytesIO(data)

    def read(self, n: int = -1) -> bytes:
        return self._b.read(n)


def hex_to_rgb(h: str) -> Tuple[int, int, int]:
    h = (h or "#000000").lstrip("#")[:6]
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def suggest_color_map(source_hex: List[Optional[str]], heads, source_types: Optional[List[Optional[str]]] = None) -> Dict[int, int]:
    """Sugiere cabezal para cada filamento del diseñador por cercanía de color.

    Con ``source_types`` (materiales reales de la impresora), primero los cabezales del mismo material;
    un filamento sin tipo cuenta como PLA.
    """
    out = {}
    for i, h in enumerate(source_hex):
        if not h:
            continue
        r, g, b = hex_to_rgb(h)
        pool = list(heads)
        if source_types is not None:
            kind = ((source_types[i] if i < len(source_types) else None) or "PLA").upper()
            pool = [hd for hd in heads if (getattr(hd, "material", None) or "PLA").upper() == kind] or pool
        best = min(pool, key=lambda hd: sum((a - c) ** 2 for a, c in zip((r, g, b), hex_to_rgb(hd.hex))))
        out[i + 1] = best.numero
    return out

"""Conversión de un 3MF (MakerWorld / Bambu / Orca) a un proyecto listo para la Snapmaker U1."""

from __future__ import annotations

import copy
import io
import json
import math
import re
import uuid
import zipfile
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
from lxml import etree
from scipy.spatial import ConvexHull
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from . import paint
from .config import Config
from .threemf import ORCA_APPLICATION, Obj, Project, format_transform

BED = (0.5, 0.5, 270.5, 270.5)
PLATE_STRIDE = 324.0  # 270 * 1.2 (Orca: ancho de placa + 20 %)
GAP_PIEZAS = 15.0
GAP_TORRE = 25.0  # con menos, el borde y los soportes chocan con la torre
TOWER_W, TOWER_D = 35.0, 45.0

# Ajustes de proceso del diseñador que vale la pena conservar.
CARRY_KEYS = [
    "layer_height", "wall_loops", "sparse_infill_density", "sparse_infill_pattern",
    "top_shell_layers", "bottom_shell_layers", "enable_support", "support_type",
    "support_on_build_plate_only", "support_threshold_angle", "support_top_z_distance",
    "support_bottom_z_distance", "support_interface_top_layers", "support_interface_bottom_layers",
    "support_interface_spacing", "support_base_pattern", "support_base_pattern_spacing",
    "support_object_xy_distance", "brim_type", "brim_width", "brim_object_gap", "ironing_type",
    "fuzzy_skin", "fuzzy_skin_thickness", "fuzzy_skin_point_distance", "wall_generator",
    "skeleton_infill_density", "skin_infill_density", "tree_support_branch_diameter",
]
SKIP_PREFIX = ("filament", "printer", "print_settings_id", "inherits", "compatible", "wipe_tower",
               "different_settings", "nozzle", "machine", "extruder", "bed_", "curr_bed", "default_",
               "print_compatible", "upward", "version", "from", "name")
FEATURE_FILAMENT_KEYS = ("wall_filament", "sparse_infill_filament", "solid_infill_filament")


def u1_template() -> dict:
    with resources.files("quinde_u1_mcp.resources").joinpath("u1_project_settings.json").open("r", encoding="utf-8") as fh:
        return json.load(fh)


U1_MODEL = "Snapmaker U1"
# Filament keys missing from the PLA template, with the value of its profile ("Snapmaker PLA SnapSpeed @U1").
TEMPLATE_DEFAULTS = {"filament_adhesiveness_category": "100"}


def filament_keys() -> frozenset:
    """Claves de un perfil de filamento de Snapmaker Orca (temperaturas, cama, caudal, ventiladores...).

    Las del cabezal (diámetro de boquilla, retracción, z-hop) no están: esas no se mueven con el filamento.
    """
    with resources.files("quinde_u1_mcp.resources").joinpath("filament_keys.json").open("r", encoding="utf-8") as fh:
        return frozenset(json.load(fh)["keys"])


def _slot_value(values, i: int):
    """Valor del filamento i (desde 0); como Orca, una lista corta repite el primero."""
    return values[i] if i < len(values) else values[0]


def _keep_source_filaments(ps: dict, src: dict, color_map: Dict[int, int]) -> Dict[int, int]:
    """Copia el perfil de cada filamento de un 3MF de la U1 al cabezal que le toca.

    Devuelve {cabezal: filamento de origen}. Si dos filamentos van al mismo cabezal, manda el primero.
    """
    n = len(ps.get("filament_colour") or []) or 4
    n_src = len(src.get("filament_colour") or src.get("filament_settings_id") or [])
    head_src: Dict[int, int] = {}
    for f in range(1, n_src + 1):
        h = color_map.get(f, f)
        if 1 <= h <= n:
            head_src.setdefault(h, f)
    for k in filament_keys():
        values = src.get(k)
        if not isinstance(values, list) or not values:
            continue
        base = ps.get(k)
        if isinstance(base, list) and len(base) == n:
            out = list(base)
        else:  # not in the template: the other heads keep the template's (PLA) value
            out = [TEMPLATE_DEFAULTS.get(k, values[0])] * n
        for h, f in head_src.items():
            out[h - 1] = _slot_value(values, f - 1)
        ps[k] = out
    dsts = src.get("different_settings_to_system")
    if isinstance(dsts, list):
        mine = list(ps.get("different_settings_to_system", [""] * (n + 2)))
        for h, f in head_src.items():
            if f < len(dsts) and h < len(mine):
                mine[h] = dsts[f]
        ps["different_settings_to_system"] = mine
    return head_src


# --------------------------------------------------------------------- geometría
def _hull(points_xy: np.ndarray) -> Polygon:
    if len(points_xy) > 200_000:
        points_xy = points_xy[:: len(points_xy) // 200_000 + 1]
    if len(points_xy) < 3:
        x, y = points_xy[:, 0], points_xy[:, 1]
        return box(x.min(), y.min(), x.max() + 0.1, y.max() + 0.1)
    h = ConvexHull(points_xy)
    return Polygon(points_xy[h.vertices])


def plate_origin(index: int, n_plates: int, stride: Tuple[float, float] = (PLATE_STRIDE, PLATE_STRIDE)) -> Tuple[float, float]:
    """Origen de la placa ``index`` (0-based) igual que Orca (rejilla por columnas)."""
    v = math.sqrt(n_plates)
    cols = int(round(v)) + (1 if v > round(v) else 0)
    cols = max(cols, 1)
    col, row = index % cols, index // cols
    return col * stride[0], -row * stride[1]


def _source_bed(settings: dict) -> Optional[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """Plate spacing of the printer a 3MF was made for, and the shift that puts its bed centre on the U1's.

    From ``printable_area`` (Bambu / Orca: "0x0", "256x0", ...); Orca spaces plates by the bed size + 20 %.
    None when the file does not declare a usable bed.
    """
    area = settings.get("printable_area")
    try:
        pts = [tuple(float(c) for c in str(p).split("x")) for p in area]  # type: ignore[union-attr]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        w, d = max(xs) - min(xs), max(ys) - min(ys)
    except (TypeError, ValueError, IndexError):
        return None
    if len(pts) < 3 or w <= 0 or d <= 0:
        return None
    shift = ((BED[0] + BED[2]) / 2 - (min(xs) + max(xs)) / 2, (BED[1] + BED[3]) / 2 - (min(ys) + max(ys)) / 2)
    return (w * 1.2, d * 1.2), shift


def _shelf_pack(sizes: List[Tuple[float, float]], gap: float) -> Optional[List[Tuple[float, float]]]:
    """Empaqueta rectángulos (ancho, fondo) en filas dentro de la cama. Devuelve centros."""
    W = BED[2] - BED[0] - 2 * 2.0
    D = BED[3] - BED[1] - 2 * 2.0
    order = sorted(range(len(sizes)), key=lambda i: -sizes[i][1])
    pos: Dict[int, Tuple[float, float]] = {}
    x = y = 0.0
    row_d = 0.0
    rows: List[List[int]] = [[]]
    for i in order:
        w, d = sizes[i]
        if w > W or d > D:
            return None
        if x + w > W:
            x, y = 0.0, y + row_d + gap
            row_d = 0.0
            rows.append([])
        if y + d > D:
            return None
        pos[i] = (x + w / 2, y + d / 2)
        rows[-1].append(i)
        x += w + gap
        row_d = max(row_d, d)
    total_d = y + row_d
    # centrar el conjunto
    xs = [pos[i][0] + sizes[i][0] / 2 for i in pos]
    used_w = max(xs) if xs else 0
    ox = BED[0] + 2.0 + (W - used_w) / 2
    oy = BED[1] + 2.0 + (D - total_d) / 2
    return [(pos[i][0] + ox, pos[i][1] + oy) for i in range(len(sizes))]


FOOTPRINT_STEP = 2.0  # mm between candidate positions
FOOTPRINT_SECONDS = 10.0  # give up (and keep today's warning) past this


def _rotate_xy(hull: Polygon, angle: int) -> Polygon:
    """``hull`` turned ``angle`` degrees (a multiple of 90) about the centre of its bounding box, exactly."""
    from shapely import affinity

    if angle == 0:
        return hull
    c, s = {90: (0, 1), 180: (-1, 0), 270: (0, -1)}[angle]
    bx = hull.bounds
    cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
    return affinity.affine_transform(hull, [c, -s, s, c, cx - c * cx + s * cy, cy - s * cx - c * cy])


def _rotate_transform(T: np.ndarray, hull: Polygon, angle: int) -> np.ndarray:
    """``T`` turned ``angle`` degrees about the vertical axis through the centre of the piece's footprint."""
    if angle == 0:
        return T
    c, s = {90: (0, 1), 180: (-1, 0), 270: (0, -1)}[angle]
    bx = hull.bounds
    cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
    R = np.eye(4)
    R[:2, :2] = [[c, -s], [s, c]]
    R[0, 3] = cx - c * cx + s * cy
    R[1, 3] = cy - s * cx - c * cy
    return R @ T


def _footprint_pack(hulls: List[Polygon], gap: float, tower: bool,
                    deadline: Optional[float] = None) -> Optional[List[Tuple[Tuple[float, float], int]]]:
    """Bottom-left greedy packing of the real (convex) footprints, turning them 0/90/180/270°.

    Fallback for when ``_shelf_pack`` cannot fit the bounding boxes. Keeps ``gap`` between footprints and the
    2 mm bed margin; with ``tower``, also keeps a TOWER_W × TOWER_D box at GAP_TORRE from every piece, on the
    grid the prime tower search uses. Returns (centre of the footprint's box, angle) per piece, or None.
    Convex hulls of concave pieces still overlap, so a piece is never nested inside another one's hollow.
    """
    import time

    import shapely
    from shapely import affinity

    deadline = time.monotonic() + FOOTPRINT_SECONDS if deadline is None else deadline
    x0, y0, x1, y1 = BED[0] + 2.0, BED[1] + 2.0, BED[2] - 2.0, BED[3] - 2.0
    placed: List[Tuple[Polygon, bool]] = []  # (footprint in place, is the tower)
    result: List[Optional[Tuple[Tuple[float, float], int]]] = [None] * len(hulls)

    def axis(lo: float, hi: float) -> np.ndarray:
        if hi < lo - 1e-9:
            return np.empty(0)
        return np.unique(np.append(np.arange(lo, hi + 1e-9, FOOTPRINT_STEP), hi))

    def place(shape: Polygon, is_tower: bool, xs: np.ndarray, ys: np.ndarray) -> Optional[Polygon]:
        """First free spot of ``shape`` (its box's lower-left corner from xs × ys, lowest row first)."""
        bx = shape.bounds
        moving = np.asarray(shape.exterior.coords)[:-1] - (bx[0], bx[1])
        forbidden = []
        for other, other_tower in placed:
            need = GAP_TORRE if (is_tower or other_tower) else gap
            ring = np.asarray(other.buffer(need + 0.05, quad_segs=16).exterior.coords)[:-1]
            # translations of the lower-left corner that bring ``shape`` closer than ``need``: Minkowski sum
            forbidden.append(shapely.MultiPoint((ring[:, None, :] - moving[None, :, :]).reshape(-1, 2)).convex_hull)
        gx, gy = np.meshgrid(xs, ys)  # rows by y: lowest y, then lowest x
        gx, gy = gx.ravel(), gy.ravel()
        free = np.ones(gx.shape, dtype=bool)
        for poly in forbidden:
            free &= ~shapely.contains_xy(poly, gx, gy)
        for k in np.flatnonzero(free):
            if time.monotonic() > deadline:
                return None
            cand = affinity.translate(shape, gx[k] - bx[0], gy[k] - bx[1])
            if all(cand.distance(o) >= (GAP_TORRE if (is_tower or t) else gap) - 1e-6 for o, t in placed):
                return cand
        return None

    for i in sorted(range(len(hulls)), key=lambda i: (-hulls[i].area, i)):
        best = None
        for angle in (0, 90, 180, 270):
            if time.monotonic() > deadline:
                return None
            shape = _rotate_xy(hulls[i], angle)
            bx = shape.bounds
            w, d = bx[2] - bx[0], bx[3] - bx[1]
            cand = place(shape, False, axis(x0, x1 - w), axis(y0, y1 - d))
            if cand is not None:
                key = (round(cand.bounds[1], 6), round(cand.bounds[0], 6))
                if best is None or key < best[0]:
                    best = (key, cand, angle)
        if best is None:
            return None
        placed.append((best[1], False))
        cb = best[1].bounds
        result[i] = (((cb[0] + cb[2]) / 2, (cb[1] + cb[3]) / 2), best[2])
    if tower:
        # same grid as the prime tower search in prepare_for_u1, so that search finds this spot
        xs = np.arange(2, BED[2] - TOWER_W - 1, 2.0)
        ys = np.arange(2, BED[3] - TOWER_D - 1, 2.0)
        if place(box(0, 0, TOWER_W, TOWER_D), True, xs, ys) is None:
            return None
    return result  # type: ignore[return-value]


# ------------------------------------------------------------------- principal
def prepare_for_u1(
    src: str | Path,
    out: str | Path,
    cfg: Config,
    color_map: Optional[Dict[int, int]] = None,
    placas: Optional[Iterable[int]] = None,
    mover_a_placa: Optional[Dict[str, int]] = None,
    escala: Optional[float] = None,
    copias: Optional[Dict[str, int]] = None,
    ajustes: Optional[Dict[str, str]] = None,
    ajustes_objeto: Optional[Dict[str, Dict[str, str]]] = None,
    cargado: Optional[List[dict]] = None,
    conservar_posiciones: Optional[bool] = None,
) -> dict:
    """Genera un 3MF para la U1. Ver ``server.preparar_para_u1`` para el detalle de parámetros.

    ``cargado``: filamento de cada cabezal como lo da ``Printer.loaded_filament``; si falta y el 3MF no es de la
    U1, se lee de la impresora.
    ``conservar_posiciones``: deja cada pieza donde está en su placa si todo cabe en la cama (piezas anidadas
    incluidas); por defecto, sí en los 3MF de la U1 y no en los demás.
    """
    proj = Project(src)
    warnings: List[str] = []
    is_u1 = (proj.settings or {}).get("printer_model") == U1_MODEL
    keep_positions = is_u1 if conservar_posiciones is None else bool(conservar_posiciones)
    if keep_positions and (copias or mover_a_placa or (escala and float(escala) != 1.0)):
        warnings.append("conservar_posiciones: con escala, copias o mover_a_placa las piezas se acomodan de nuevo.")
        keep_positions = False

    # --- material real: un 3MF de la U1 ya trae sus perfiles; si no, manda lo cargado en la impresora
    loaded_presets: Dict[int, dict] = {}
    if (proj.settings or {}).get("printer_model") != U1_MODEL:
        if cargado is None:
            cargado = _read_loaded(cfg, warnings)
        if cargado:
            cfg, loaded_presets = _apply_loaded(cfg, cargado, warnings)

    # --- colores
    fil = proj.filaments()
    if color_map is None:
        from .threemf import suggest_color_map

        if loaded_presets:  # real materials from the printer: same material first, then colour
            heads = [h for h in cfg.cabezales if h.numero in loaded_presets]
            color_map = suggest_color_map([f["hex"] for f in fil], heads, [f.get("tipo") for f in fil])
        else:
            color_map = suggest_color_map([f["hex"] for f in fil], cfg.cabezales)
    color_map = {int(k): int(v) for k, v in color_map.items()}
    valid_heads = {h.numero for h in cfg.cabezales}
    for k, v in color_map.items():
        if v not in valid_heads:
            raise ValueError(f"cabezal {v} no existe (filamento {k})")

    def head_for(ext: Optional[int]) -> int:
        if not ext:
            ext = 1
        return color_map.get(int(ext), int(ext) if int(ext) in valid_heads else 1)

    # --- objetos y placas a conservar
    keep_plates = set(int(p) for p in placas) if placas else {pl["id"] for pl in proj.plates}
    plate_items: Dict[int, List[Tuple[str, int]]] = {}
    for pl in proj.plates:
        if pl["id"] in keep_plates:
            plate_items[pl["id"]] = list(pl["instances"])
    if not plate_items:
        raise ValueError("no quedó ninguna placa con piezas")

    # instancias -> transformaciones del archivo (en orden de aparición por objeto)
    item_by_obj: Dict[str, List] = {}
    for it in proj.items:
        item_by_obj.setdefault(it.objectid, []).append(it.transform)

    # renumerar placas 1..n y aplicar movimientos
    new_plates: Dict[int, List[Tuple[str, np.ndarray]]] = {}
    old_plate_of = {new_id: old_id for new_id, old_id in enumerate(sorted(plate_items), start=1)}
    for new_id, old_id in enumerate(sorted(plate_items), start=1):
        lst = []
        for oid, inst in plate_items[old_id]:
            trs = item_by_obj.get(oid, [])
            if inst < len(trs):
                lst.append((oid, trs[inst]))
        new_plates[new_id] = lst

    def find_obj(name: str) -> List[str]:
        n = name.lower()
        exact = [o.id for o in proj.objects.values() if o.name.lower() == n]
        return exact or [o.id for o in proj.objects.values() if n in o.name.lower()]

    if mover_a_placa:
        for name, target in mover_a_placa.items():
            ids = find_obj(name)
            if not ids:
                warnings.append(f"no encontré el objeto '{name}' para moverlo")
                continue
            for pid in list(new_plates):
                moved = [x for x in new_plates[pid] if x[0] in ids]
                new_plates[pid] = [x for x in new_plates[pid] if x[0] not in ids]
                new_plates.setdefault(int(target), []).extend(moved)
        new_plates = {k: v for k, v in new_plates.items() if v}
        old_plate_of = {i + 1: old_plate_of.get(k) for i, k in enumerate(sorted(new_plates))}
        new_plates = {i + 1: new_plates[k] for i, k in enumerate(sorted(new_plates))}

    # copies are independent objects (new id and UUID, same component meshes): the Orca CLI ignores the
    # per-layer color change on extra instances (instance_id > 0) of one object
    clones: Dict[str, str] = {}  # new object id -> source object id
    if copias:
        next_id = _max_object_id(proj) + 1
        for name, n in copias.items():
            ids = find_obj(name)
            for pid, lst in new_plates.items():
                extra = [x for x in lst if x[0] in ids]
                for _ in range(max(int(n) - 1, 0)):
                    for src_oid, T in extra:
                        new_oid = str(next_id)
                        next_id += 1
                        _clone_object(proj, src_oid, new_oid)
                        clones[new_oid] = src_oid
                        lst.append((new_oid, T))

    kept_oids = {oid for lst in new_plates.values() for oid, _ in lst}

    # --- geometría: escala, apoyo en cama, acomodo y torre
    n_plates = len(new_plates)
    placed: Dict[int, List[Tuple[str, np.ndarray, Polygon]]] = {}
    plate_heads: Dict[int, set] = {}
    paint_by_file = proj.paint_states()

    def obj_heads(oid: str) -> set:
        o = proj.objects[oid]
        hs = {head_for(o.extruder)}
        for p in o.parts:
            if p.subtype == "normal_part" and p.extruder:
                hs.add(head_for(p.extruder))
        for c in o.components:
            st = paint_by_file.get(proj._model_file(c.path) if c.path else "3D/3dmodel.model", {})
            hs |= {head_for(s) for s in st if s > 0}
        return hs

    src_plate_index = {p: i for i, p in enumerate(sorted(pl["id"] for pl in proj.plates))}
    # another printer's file: its own plate spacing, and its layout moved to keep its place about the bed centre
    src_bed = None if is_u1 else _source_bed(proj.settings or {})
    src_stride, (shx, shy) = src_bed if src_bed else ((PLATE_STRIDE, PLATE_STRIDE), (0.0, 0.0))
    kept_layout: set = set()  # plates whose pieces stay where the file put them

    for pid, lst in new_plates.items():
        ox, oy = plate_origin(pid - 1, n_plates)
        geoms = []
        for oid, T in lst:
            T = T.copy()
            if escala:
                T[:3, :3] *= float(escala)
            pts = proj.object_world_vertices(oid, T)
            T[2, 3] -= pts[:, 2].min()
            pts[:, 2] -= pts[:, 2].min()
            hull = _hull(pts[:, :2])
            geoms.append((oid, T, hull, float(pts[:, 2].max())))
        sizes = [(g[2].bounds[2] - g[2].bounds[0], g[2].bounds[3] - g[2].bounds[1]) for g in geoms]
        heads = set()
        for oid, *_ in geoms:
            heads |= obj_heads(oid)
        plate_heads[pid] = heads
        need_tower = len(heads) > 1
        centers = None
        if keep_positions and old_plate_of.get(pid) in src_plate_index:
            # the file's own layout, relative to its plate: nested pieces overlap only in their bounding boxes
            sox, soy = plate_origin(src_plate_index[old_plate_of[pid]], len(proj.plates), src_stride)
            sox, soy = sox - shx, soy - shy
            rel = [((g[2].bounds[0] + g[2].bounds[2]) / 2 - sox, (g[2].bounds[1] + g[2].bounds[3]) / 2 - soy) for g in geoms]
            from shapely import affinity

            bed_area = box(*BED).buffer(0.5)
            if all(bed_area.contains(affinity.translate(g[2], -sox, -soy)) for g in geoms):
                centers = rel
                kept_layout.add(pid)
            elif conservar_posiciones:  # only worth a warning when it was asked for explicitly
                warnings.append(f"Placa {pid}: en el archivo hay piezas fuera de la cama de la U1; las acomodo de nuevo.")
        if centers is None and need_tower:
            # reserva espacio para la torre como un rectángulo más
            centers = _shelf_pack(sizes + [(TOWER_W + 2 * (GAP_TORRE - GAP_PIEZAS), TOWER_D + 2 * (GAP_TORRE - GAP_PIEZAS))], GAP_PIEZAS)
            if centers:
                centers = centers[:-1]
        if centers is None:
            centers = _shelf_pack(sizes, GAP_PIEZAS)
        if centers is None:
            # the boxes do not fit: try the real footprints, turned if needed (only here, so shelf layouts never move)
            import time

            deadline = time.monotonic() + FOOTPRINT_SECONDS
            hulls = [g[2] for g in geoms]
            packed = _footprint_pack(hulls, GAP_PIEZAS, True, deadline) if need_tower else None
            if packed is None:
                packed = _footprint_pack(hulls, GAP_PIEZAS, False, deadline)
            if packed is not None:
                turned = []
                for k, (_, angle) in enumerate(packed):
                    if angle:
                        oid, T, hull, zmax = geoms[k]
                        geoms[k] = (oid, _rotate_transform(T, hull, angle), _rotate_xy(hull, angle), zmax)
                        turned.append(f"{proj.objects[oid].name} {angle}°")
                centers = [c for c, _ in packed]
                warnings.append(f"Placa {pid}: las piezas no cabían por su caja envolvente; las acomodé por su huella real"
                                + (f" y giré {', '.join(turned)}." if turned else "."))
        if centers is None:
            warnings.append(f"Placa {pid}: las piezas no caben en la cama de 270 × 270; reduce la escala o separa en más placas.")
            centers = [(135.5, 136.0)] * len(geoms)
        pl = []
        for (oid, T, hull, zmax), (cx, cy) in zip(geoms, centers):
            bx = hull.bounds
            dx = cx - (bx[0] + bx[2]) / 2
            dy = cy - (bx[1] + bx[3]) / 2
            T2 = T.copy()
            T2[0, 3] += dx + ox
            T2[1, 3] += dy + oy
            from shapely import affinity

            pl.append((oid, T2, affinity.translate(hull, dx, dy), zmax))
            if zmax > 270:
                warnings.append(f"{proj.objects[oid].name}: mide {zmax:.0f} mm de alto, más que los 270 mm de la U1.")
        placed[pid] = pl

    towers: Dict[int, Optional[Tuple[float, float]]] = {}
    bed = box(*BED)
    for pid, pl in placed.items():
        if len(plate_heads[pid]) <= 1:
            towers[pid] = None
            continue
        hulls = [h for _, _, h, _ in pl]
        multi = [h for (oid, _, h, _) in pl if len(obj_heads(oid)) > 1] or hulls
        best = None
        roomiest = None  # spot farthest from the pieces, for a reused tower that would sit on one
        for x in np.arange(2, BED[2] - TOWER_W - 1, 2.0):
            for y in np.arange(2, BED[3] - TOWER_D - 1, 2.0):
                t = box(x, y, x + TOWER_W, y + TOWER_D)
                if not bed.contains(t):
                    continue
                dmin = min(t.distance(h) for h in hulls)
                if roomiest is None or dmin > roomiest[0]:
                    roomiest = (dmin, float(x), float(y))
                if dmin < GAP_TORRE:
                    continue
                score = min(t.distance(h) for h in multi)
                if best is None or score < best[0]:
                    best = (score, float(x), float(y))
        src_tower = _source_tower(proj.settings or {}, src_plate_index.get(old_plate_of.get(pid))) if pid in kept_layout else None
        if src_tower is not None:
            src_tower = (src_tower[0] + shx, src_tower[1] + shy)
        if best is None and src_tower is not None:
            t = box(src_tower[0], src_tower[1], src_tower[0] + TOWER_W, src_tower[1] + TOWER_D)
            hit = [proj.objects[oid].name for oid, _, h, _ in pl if t.intersects(h)]
            if not hit:
                warnings.append(f"Placa {pid}: no hay espacio para la torre a {GAP_TORRE:.0f} mm de las piezas; "
                                "dejo la torre donde la puso el archivo.")
                towers[pid] = src_tower
            elif roomiest is not None and roomiest[0] > 0:
                warnings.append(f"Placa {pid}: no hay espacio para la torre a {GAP_TORRE:.0f} mm de las piezas y la "
                                f"del archivo pisaba {', '.join(hit)}; la muevo a ({roomiest[1]:.0f}, {roomiest[2]:.0f}), "
                                f"a {roomiest[0]:.0f} mm de las piezas.")
                towers[pid] = (roomiest[1], roomiest[2])
            else:
                warnings.append(f"Placa {pid}: no hay espacio para la torre de purga y la del archivo pisa "
                                f"{', '.join(hit)}; Orca podría dar un conflicto de trayectorias. Separa las piezas "
                                "o lamina con conservar_posiciones=False.")
                towers[pid] = src_tower
        elif best is None:
            warnings.append(f"Placa {pid}: no hay espacio para la torre de purga a {GAP_TORRE:.0f} mm de las piezas.")
            towers[pid] = (2.0, 2.0)
        else:
            towers[pid] = (best[1], best[2])

    # --- escribir archivos
    files = dict(proj.files)

    # pintura
    pmap = {k: v for k, v in color_map.items() if k != v}
    painted = 0
    if pmap:
        for name in list(files):
            if not name.endswith(".model"):
                continue
            txt = files[name].decode("utf-8")
            if "paint_color" not in txt:
                continue
            cache: Dict[str, str] = {}

            def sub(m):
                s = m.group(1)
                if s not in cache:
                    cache[s] = paint.remap_string(s, pmap)
                return f'paint_color="{cache[s]}"'

            txt2, n = re.subn(r'paint_color="([^"]*)"', sub, txt)
            painted += n
            files[name] = txt2.encode("utf-8")

    # 3dmodel.model: recursos conservados + build nuevo
    model = proj.model_xml
    for oid in list(proj.objects):
        if oid not in kept_oids:
            model = re.sub(r'\s*<object id="%s"[^>]*>.*?</object>' % re.escape(oid), "", model, count=1, flags=re.S)
    if clones:
        blocks = [_clone_object_xml(proj.model_xml, src, new) for new, src in clones.items()]
        model = model.replace("</resources>", "".join(blocks) + "\n </resources>", 1)
    items_xml = []
    inst_counter: Dict[str, int] = {}
    plate_instances: Dict[int, List[Tuple[str, int]]] = {}
    for pid, pl in placed.items():
        for oid, T, _, _ in pl:
            n = inst_counter.get(oid, 0)
            inst_counter[oid] = n + 1
            plate_instances.setdefault(pid, []).append((oid, n))
            items_xml.append(f'  <item objectid="{oid}" p:UUID="{uuid.uuid4()}" transform="{format_transform(T)}" printable="1" />')
    model = re.sub(r"<build[^>]*>.*?</build>", "<build p:UUID=\"%s\">\n%s\n </build>" % (uuid.uuid4(), "\n".join(items_xml)), model, count=1, flags=re.S)
    # The Snapmaker Orca CLI honours plates and instances only in 3MFs it recognises as its own projects.
    app = f'<metadata name="Application">{ORCA_APPLICATION}</metadata>'
    if re.search(r'<metadata name="Application">', model):
        model = re.sub(r'<metadata name="Application">[^<]*</metadata>', app, model)
    else:
        model = re.sub(r"(<model\b[^>]*>)", lambda m: m.group(1) + "\n " + app, model, count=1)
    if 'xmlns:p="' not in model[:2000]:
        model = re.sub(r"<model\b", '<model xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"', model, count=1)
    files["3D/3dmodel.model"] = model.encode("utf-8")

    # archivos .model que siguen referenciados
    used_paths = {proj._model_file(c.path) for oid in kept_oids for c in proj.objects[oid].components if c.path}
    for name in list(files):
        if name.startswith("3D/Objects/") and name.endswith(".model") and name not in used_paths:
            del files[name]
    rels = "".join(f' <Relationship Target="/{p}" Id="rel-{i}" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
                   for i, p in enumerate(sorted(used_paths), start=1))
    files["3D/_rels/3dmodel.model.rels"] = ('<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n' + rels + "</Relationships>\n").encode("utf-8")

    # model_settings.config
    files["Metadata/model_settings.config"] = _model_settings(proj, kept_oids, plate_instances, placed, head_for, ajustes_objeto or {}, find_obj, warnings, clones)
    for name in list(files):
        # every per-plate thumbnail, including plate_N_small.png: a stale one makes the CLI slice a plate N
        if re.match(r"Metadata/(plate|top|pick|plate_no_light)_\d+(_small)?\.(png|json|gcode)", name) or name.endswith(".gcode.md5"):
            del files[name]

    if "Metadata/custom_gcode_per_layer.xml" in files:
        files["Metadata/custom_gcode_per_layer.xml"] = _custom_gcode_per_layer(
            files["Metadata/custom_gcode_per_layer.xml"], old_plate_of, head_for, cfg)

    # project_settings.config
    small = _all_small(placed)
    first_layer = _first_layer_height(proj, placed, files.get("Metadata/custom_gcode_per_layer.xml", b""),
                                      ajustes or {}, warnings)
    ps, changed = _project_settings(proj, cfg, towers, ajustes or {}, small=small, color_map=color_map,
                                    loaded_presets=loaded_presets, first_layer=first_layer)
    files["Metadata/project_settings.config"] = json.dumps(ps, indent=4).encode("utf-8")
    files["Metadata/slice_info.config"] = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <header>\n    <header_item key="X-BBL-Client-Type" value="slicer"/>\n'
        b'    <header_item key="X-BBL-Client-Version" value="02.02.01"/>\n  </header>\n</config>\n')
    files["Metadata/filament_sequence.json"] = json.dumps(
        {f"plate_{p}": {"nozzle_sequence": [], "optimal_assignment": [], "sequence": []} for p in placed}).encode("utf-8")
    for name in ("Metadata/cut_information.xml", "Metadata/filament_settings_1.config"):
        files.pop(name, None)
    # the variable layer height profile is a list of absolute heights for the old size: scaled, it stops short
    # of the new top or puts its fine layers in the wrong place, so Orca has to rebuild it
    if escala and float(escala) != 1.0 and files.pop("Metadata/layer_heights_profile.txt", None) is not None:
        warnings.append("Escala: quité la altura de capa variable del archivo porque era para el tamaño original; "
                        "si la quieres, vuelve a generarla en Orca.")

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    order = sorted(files, key=lambda n: (n != "[Content_Types].xml", n))
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n in order:
            z.writestr(n, files[n])

    report = {
        "archivo": str(out),
        "placas": [
            {
                "placa": pid,
                "placa_original": old_plate_of.get(pid),  # None for a plate created by mover_a_placa
                "objetos": [proj.objects[o].name for o, _, _, _ in pl],
                "cabezales": sorted(plate_heads[pid]),
                "torre_purga": towers[pid],
                "alto_mm": round(max(z for *_, z in pl), 1),
            }
            for pid, pl in placed.items()
        ],
        "mapa_colores": {f"filamento {k}": f"cabezal {v} ({cfg.head(v).color})" for k, v in sorted(color_map.items())},
        "perfiles_filamento": _profiles_report(ps, sorted(set().union(*plate_heads.values()) if plate_heads else set())),
        "triangulos_pintados_reasignados": painted,
        "ajustes_cambiados": changed,
        "licencia": proj.license(),
        "avisos": warnings,
    }
    return report


def _source_tower(settings: dict, index: Optional[int]) -> Optional[Tuple[float, float]]:
    """Posición de la torre que el 3MF guardó para esa placa (wipe_tower_x/y, relativas a la placa)."""
    xs, ys = settings.get("wipe_tower_x"), settings.get("wipe_tower_y")
    if index is None or not isinstance(xs, list) or not isinstance(ys, list) or index >= min(len(xs), len(ys)):
        return None
    try:
        return float(xs[index]), float(ys[index])
    except (TypeError, ValueError):
        return None


def _read_loaded(cfg: Config, warnings: List[str]) -> Optional[List[dict]]:
    if not cfg.impresora_ip:  # no printer configured: config.toml is the only source, nothing to warn about
        return None
    try:
        from .moonraker import Printer

        return Printer(cfg, timeout=5).loaded_filament()
    except Exception as e:  # offline, no IP configured, firmware without print_task_config...
        warnings.append(f"No pude leer los filamentos de la U1 ({e}): uso los perfiles del config.toml.")
        return None


def _apply_loaded(cfg: Config, cargado: List[dict], warnings: List[str]):
    """Cabezales con el color y material reales, y el perfil de sistema de cada cabezal cargado."""
    from .presets import preset_for, resolve_preset

    by_head = {int(d["cabezal"]): d for d in cargado
               if d.get("cargado") and (d.get("tipo") or "NONE").upper() != "NONE"}
    heads, presets = [], {}
    for h in cfg.cabezales:
        d = by_head.get(h.numero)
        if not d:
            heads.append(h)
            continue
        color = d.get("color") or h.hex
        heads.append(replace(h, hex=color, material=d["tipo"], color=f"{d['tipo']} {color}"))
        name = preset_for(cfg.orca_exe, d.get("marca"), d["tipo"], d.get("subtipo"))
        if not name:
            warnings.append(f"Cabezal {h.numero}: no encontré un perfil de Snapmaker Orca para {d['tipo']}; "
                            "uso el del config.toml.")
            continue
        presets[h.numero] = {**resolve_preset(cfg.orca_exe, name), "filament_settings_id": [name]}
    return replace(cfg, cabezales=heads), presets


def _apply_presets(ps: dict, presets: Dict[int, dict]) -> None:
    """Pone el perfil de sistema de cada cabezal cargado en su posición de filamento."""
    n = len(ps.get("filament_colour") or []) or 4
    keys = filament_keys()
    for h, preset in presets.items():
        if not 1 <= h <= n:
            continue
        for k, v in preset.items():
            if k not in keys:
                continue
            value = v[0] if isinstance(v, list) and v else v
            if isinstance(value, list):
                continue
            base = ps.get(k)
            out = list(base) if isinstance(base, list) and len(base) == n else [TEMPLATE_DEFAULTS.get(k, value)] * n
            out[h - 1] = value
            ps[k] = out
    dsts = list(ps.get("different_settings_to_system", [""] * (n + 2)))
    for h in presets:
        if h < len(dsts):
            dsts[h] = ""  # a system profile, unmodified
    ps["different_settings_to_system"] = dsts


def _profiles_report(ps: dict, heads: List[int]) -> Dict[str, str]:
    """Perfil y material con que se laminará cada cabezal usado, para revisarlo antes de imprimir."""
    ids, types = ps.get("filament_settings_id") or [], ps.get("filament_type") or []
    out = {}
    for h in heads:
        if 1 <= h <= len(ids):
            out[f"cabezal {h}"] = f"{ids[h - 1]} ({types[h - 1] if h - 1 < len(types) else '?'})"
    return out


def _custom_gcode_per_layer(data: bytes, old_plate_of: Dict[int, Optional[int]], head_for, cfg: Config) -> bytes:
    """Cambios de filamento por altura (y demás G-code por capa) llevados a los cabezales y placas nuevas."""
    import xml.etree.ElementTree as ET

    new_of = {old: new for new, old in old_plate_of.items() if old is not None}
    root = ET.fromstring(data)
    for plate in list(root.findall("plate")):
        info = plate.find("plate_info")
        new_id = new_of.get(int(info.get("id", "0"))) if info is not None else None
        if new_id is None:
            root.remove(plate)
            continue
        info.set("id", str(new_id))
        for layer in plate.findall("layer"):
            if layer.get("type") == "2" and layer.get("extruder"):  # tool change at this height
                h = head_for(int(layer.get("extruder")))
                layer.set("extruder", str(h))
                layer.set("color", cfg.head(h).hex)
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")


def _max_object_id(proj: Project) -> int:
    """Highest numeric object id used in 3dmodel.model or model_settings.config."""
    ids = set(re.findall(r'<object\s+id="(\d+)"', proj.model_xml))
    ids |= {i for i in proj.objects if i.isdigit()}
    return max((int(i) for i in ids), default=0)


def _clone_object(proj: Project, src_oid: str, new_oid: str) -> None:
    """Registers ``new_oid`` in ``proj`` as an independent object with the same parts and component meshes."""
    o = proj.objects[src_oid]
    proj.objects[new_oid] = Obj(new_oid, o.name, o.extruder, list(o.parts), list(o.components), dict(o.metadata))
    if src_oid in proj.inline_mesh_ids:
        proj.inline_mesh_ids.add(new_oid)
        proj._mesh_cache[("", new_oid)] = proj.mesh("", src_oid)


def _clone_object_xml(model_xml: str, src_oid: str, new_oid: str) -> str:
    """Copy of the ``<object>`` block of ``src_oid`` with a new id and new UUIDs (same components)."""
    m = re.search(r'(\s*)<object id="%s"[^>]*>.*?</object>' % re.escape(src_oid), model_xml, flags=re.S)
    if m is None:
        raise ValueError(f"no encontré el objeto {src_oid} en 3dmodel.model para copiarlo")
    block = m.group(0)
    block = re.sub(r'(<object id=")%s"' % re.escape(src_oid), r'\g<1>%s"' % new_oid, block, count=1)
    return re.sub(r'p:UUID="[^"]*"', lambda _: f'p:UUID="{uuid.uuid4()}"', block)


def _model_settings(proj, kept_oids, plate_instances, placed, head_for, ajustes_objeto, find_obj, warnings,
                    clones: Optional[Dict[str, str]] = None) -> bytes:
    raw = proj.files.get("Metadata/model_settings.config")
    root = etree.fromstring(raw) if raw else etree.Element("config")
    for child in list(root):
        if child.tag in ("plate", "assemble"):
            root.remove(child)
    existing = {o.get("id"): o for o in root.iterfind("object")}
    for oid, el in existing.items():
        if oid not in kept_oids:
            root.remove(el)
    # copies: duplicated <object> block (parts, extruders, per-object settings) with the new id
    for new_oid, src_oid in (clones or {}).items():
        if src_oid in existing:
            el = copy.deepcopy(existing[src_oid])
            el.set("id", new_oid)
            existing[src_oid].getparent().append(el)
            existing[new_oid] = el
    for oid in kept_oids:
        if oid not in existing:
            el = etree.SubElement(root, "object", id=oid)
            etree.SubElement(el, "metadata", key="name", value=proj.objects[oid].name)
            etree.SubElement(el, "metadata", key="extruder", value="1")
            existing[oid] = el
    # extrusores
    for oid in kept_oids:
        el = existing[oid]
        for md in el.iterfind("metadata"):
            if md.get("key") == "extruder":
                md.set("value", str(head_for(int(md.get("value") or 1))))
        for part in el.iterfind("part"):
            for md in part.iterfind("metadata"):
                if md.get("key") == "extruder":
                    md.set("value", str(head_for(int(md.get("value") or 1))))
    # ajustes por objeto
    for name, kv in ajustes_objeto.items():
        ids = [i for i in find_obj(name) if i in kept_oids]
        if not ids:
            warnings.append(f"ajustes_objeto: no encontré '{name}'")
        for oid in ids:
            el = existing[oid]
            current = {md.get("key"): md for md in el.iterfind("metadata")}
            for k, v in kv.items():
                if k in current:
                    current[k].set("value", str(v))
                else:
                    md = etree.Element("metadata", key=k, value=str(v))
                    first_part = el.find("part")
                    if first_part is not None:
                        first_part.addprevious(md)
                    else:
                        el.append(md)
    # placas
    for pid in sorted(plate_instances):
        pl = etree.SubElement(root, "plate")
        for k, v in (("plater_id", str(pid)), ("plater_name", ""), ("locked", "false")):
            etree.SubElement(pl, "metadata", key=k, value=v)
        for i, (oid, inst) in enumerate(plate_instances[pid]):
            mi = etree.SubElement(pl, "model_instance")
            etree.SubElement(mi, "metadata", key="object_id", value=oid)
            etree.SubElement(mi, "metadata", key="instance_id", value=str(inst))
            etree.SubElement(mi, "metadata", key="identify_id", value=str(1000 + 10 * pid + i))
    asm = etree.SubElement(root, "assemble")
    counter: Dict[str, int] = {}
    for pid in sorted(placed):
        for oid, T, _, _ in placed[pid]:
            n = counter.get(oid, 0)
            counter[oid] = n + 1
            etree.SubElement(asm, "assemble_item", object_id=oid, instance_id=str(n), transform=format_transform(T), offset="0 0 0")
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)


# Piezas "pequeñas" (figuras de gachapón de 40 mm): todas caben en SMALL_MM × SMALL_MM y SMALL_MM de alto.
SMALL_MM = 60.0
SMALL_TOWER = {"prime_tower_width": "20", "prime_volume": "15", "prime_tower_brim_width": "3"}


def _all_small(placed) -> bool:
    """True si todas las piezas de todas las placas caben en SMALL_MM en planta y en alto."""
    sizes = [(h.bounds[2] - h.bounds[0], h.bounds[3] - h.bounds[1], z) for pl in placed.values() for _, _, h, z in pl]
    return bool(sizes) and all(max(w, d, z) <= SMALL_MM for w, d, z in sizes)


U1_FIRST_LAYER = "0.25"
# Below this height a thicker first layer drops the last partial layer (1.4: a 4.4 mm piece came out 4.25 mm).
THIN_MM = 10.0
FIRST_LAYER_RANGE = (0.1, 0.35)


def _first_layer_height(proj: Project, placed, custom_gcode: bytes, ajustes: Dict[str, str], warnings: List[str]) -> str:
    """First layer height for the U1: the designer's when a piece is thin or a change happens at a height.

    Any other first layer moves every layer and the height of filament changes (1.4). Otherwise 0.25 mm,
    with a warning when the designer had set another value.
    """
    raw = (proj.settings or {}).get("initial_layer_print_height")
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    try:
        designer = float(str(raw)) if raw is not None else None
    except ValueError:
        designer = None
    if designer is None or not FIRST_LAYER_RANGE[0] <= designer <= FIRST_LAYER_RANGE[1]:
        return U1_FIRST_LAYER
    heights = [z for pl in placed.values() for *_, z in pl]
    if (heights and min(heights) < THIN_MM) or b"<layer" in custom_gcode:
        return str(raw)
    if designer != float(U1_FIRST_LAYER) and "initial_layer_print_height" not in ajustes:
        warnings.append(f"La primera capa pasa de {raw} mm (del archivo) a {U1_FIRST_LAYER} mm, la de la U1; "
                        "las capas y la altura de cada cambio de filamento se corren.")
    return U1_FIRST_LAYER


def _project_settings(proj: Project, cfg: Config, towers, ajustes: Dict[str, str], small: bool = False,
                      color_map: Optional[Dict[int, int]] = None, loaded_presets: Optional[Dict[int, dict]] = None,
                      first_layer: str = U1_FIRST_LAYER):
    ps = u1_template()
    src = proj.settings or {}
    changed: Dict[str, str] = {}

    def setv(k, v):
        if k in ps and isinstance(ps[k], list) and not isinstance(v, list):
            v = [str(v)] * len(ps[k]) if len(ps[k]) > 1 else [str(v)]
        ps[k] = v
        changed[k] = v

    # 1) ajustes de proceso del diseñador
    designer_diff = set()
    dd = src.get("different_settings_to_system")
    if isinstance(dd, list) and dd:
        designer_diff = {k for k in (dd[0] or "").split(";") if k}
    # fixed order (CARRY_KEYS, then the designer's sorted): a set's order changes with the hash seed
    for k in CARRY_KEYS + sorted(designer_diff - set(CARRY_KEYS)):
        if k in src and k in ps and not k.startswith(SKIP_PREFIX) and src[k] != ps[k]:
            setv(k, src[k])
    # 2) política U1 (lecciones aprendidas)
    lh = float(str(ps.get("layer_height", "0.2")))
    if lh < 0.08 or lh > 0.32:
        setv("layer_height", "0.2")
    setv("initial_layer_print_height", first_layer)
    setv("seam_position", "back")
    if ps.get("enable_support") in ("1", 1, True):
        if float(str(ps.get("support_top_z_distance", "0.2"))) > 0.24:
            setv("support_top_z_distance", "0.2")
            setv("support_bottom_z_distance", "0.2")
        setv("support_interface_top_layers", str(max(int(str(ps.get("support_interface_top_layers", "2"))), 3)))
        setv("support_interface_spacing", "0.2")
    for k in FEATURE_FILAMENT_KEYS:
        ps[k] = "1"  # 0 es inválido en Snapmaker Orca
    ps["support_filament"] = "0"
    ps["support_interface_filament"] = "0"
    # Falda: los 3MF de Bambu suelen traer 3 vueltas que rodean pieza + torre (2026-11-05, figura de 40 mm). Fuera.
    setv("skirt_loops", "0")
    # 3) torre por placa
    any_tower = any(t for t in towers.values())
    setv("enable_prime_tower", "1" if any_tower else "0")
    if any_tower:
        # Torre rectangular como el dragón de fábrica (Orca 2.0.32). El Orca nuevo trae "rib" (nervios de 8 mm,
        # espaciado 120 %): en una figura de 40 mm la torre pesó 31,8 g para 4,9 g de figura.
        setv("wipe_tower_wall_type", "rectangle")
        setv("wipe_tower_extra_spacing", "100%")
        if small:
            for k, v in SMALL_TOWER.items():
                setv(k, v)
    ps["wipe_tower_x"] = [str(int(t[0])) if t else "15" for _, t in sorted(towers.items())]
    ps["wipe_tower_y"] = [str(int(t[1])) if t else "220" for _, t in sorted(towers.items())]
    # 4) filamentos según cabezales
    heads = sorted(cfg.cabezales, key=lambda h: h.numero)
    n = len(ps.get("filament_colour", [])) or 4
    ps["filament_colour"] = [(heads[i].hex + "FF") if i < len(heads) else "#FFFFFFFF" for i in range(n)]
    # A U1 project already carries the right profile per filament (e.g. a user "PETG Elegoo U1"): keep it.
    from_src = _keep_source_filaments(ps, src, color_map or {}) if src.get("printer_model") == U1_MODEL else {}
    # Otherwise each head with filament loaded in the printer gets the system profile for that material.
    if loaded_presets:
        _apply_presets(ps, loaded_presets)
        from_src = {**from_src, **{h: h for h in loaded_presets}}
    # Snapmaker Orca 2.4.1 builds the prime-tower categories from the stored values only: a list shorter than the
    # filament count silently drops tool changes and prints everything with one head (Snapmaker/OrcaSlicer#1130).
    cats = [str(c) for c in (ps.get("filament_adhesiveness_category") or [])][:n]
    ps["filament_adhesiveness_category"] = cats + [cats[0] if cats else "100"] * (n - len(cats))
    if "nozzle_temperature" in ps:
        temps = list(ps["nozzle_temperature"])
        for i, h in enumerate(heads[: len(temps)]):
            if i + 1 not in from_src:
                temps[i] = str(h.temperatura)
        ps["nozzle_temperature"] = temps
    # 5) ajustes pedidos por el usuario (ganan siempre)
    for k, v in ajustes.items():
        setv(k, v)
    # different_settings_to_system
    dsts = list(ps.get("different_settings_to_system", [""] * 6))
    proc = set(k for k in (dsts[0] or "").split(";") if k) | set(changed)
    dsts[0] = ";".join(sorted(proc))
    for i, h in enumerate(heads):
        idx = i + 1
        if idx < len(dsts):
            extra = set() if idx in from_src else {"nozzle_temperature"}
            dsts[idx] = ";".join(sorted(set(k for k in (dsts[idx] or "").split(";") if k) | extra))
    ps["different_settings_to_system"] = dsts
    return ps, changed

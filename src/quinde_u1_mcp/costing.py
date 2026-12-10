"""Costeo por pieza y precio sugerido."""

from __future__ import annotations

from typing import Dict, List, Optional

from .config import Config


def cost_breakdown(cfg: Config, segundos: float, gramos_por_cabezal: Dict[int, float], unidades: int = 1,
                   mano_obra_extra: float = 0.0, multiplicador: Optional[float] = None,
                   materiales: Optional[Dict[int, str]] = None) -> dict:
    """Costo de una tanda y por unidad.

    ``gramos_por_cabezal``: {numero_cabezal: gramos} (incluye soportes y torre).
    ``unidades``: piezas que salen de esa tanda (para repartir el costo).
    ``materiales``: {numero_cabezal: "PETG"}; cada cabezal se cobra al precio de su material en
    ``[precios_kg]`` y, si no está, al ``precio_kg`` del cabezal.
    """
    c = cfg.costos
    horas = segundos / 3600.0
    material = 0.0
    detalle_material = []
    for head, g in sorted(gramos_por_cabezal.items()):
        if g <= 0:
            continue
        h = cfg.head(int(head))
        kind = ((materiales or {}).get(int(head)) or "").upper() or None
        precio_kg = cfg.precios_kg.get(kind, h.precio_kg) if kind else h.precio_kg
        costo = g / 1000.0 * precio_kg
        material += costo
        fila = {"cabezal": int(head), "color": h.color, "gramos": round(g, 1), "costo": round(costo)}
        if kind in cfg.precios_kg:  # only priced materials add fields: without [precios_kg] the rows stay as before
            fila.update(material=kind, precio_kg=precio_kg)
        detalle_material.append(fila)
    energia = horas * c.potencia_w / 1000.0 * c.kwh_precio
    desgaste = horas * c.desgaste_hora
    base = material + energia + desgaste
    fallos = base * c.tasa_fallo
    tanda = base + fallos
    u = max(int(unidades), 1)
    por_unidad = tanda / u + c.mano_obra_fija + c.empaque + mano_obra_extra
    mult = multiplicador if multiplicador is not None else c.multiplicador
    precio = por_unidad * mult
    if c.comision_plataforma:
        precio = precio / (1 - c.comision_plataforma)
    return {
        "moneda": c.moneda,
        "unidades_por_tanda": u,
        "horas_tanda": round(horas, 2),
        "horas_por_unidad": round(horas / u, 2),
        "material": detalle_material,
        "costo_material_tanda": round(material),
        "costo_energia_tanda": round(energia),
        "costo_desgaste_tanda": round(desgaste),
        "margen_fallos_tanda": round(fallos),
        "costo_tanda": round(tanda),
        "costo_por_unidad": round(por_unidad),
        "precio_sugerido": int(round(precio, -2)),
        "supuestos": {
            "kwh": c.kwh_precio, "potencia_w": c.potencia_w, "desgaste_hora": c.desgaste_hora,
            "tasa_fallo": c.tasa_fallo, "mano_obra_fija": c.mano_obra_fija, "empaque": c.empaque,
            "multiplicador": mult, "comision_plataforma": c.comision_plataforma,
        },
    }


def grams_by_head_from_slice(placa: dict) -> Dict[int, float]:
    g = placa.get("gramos_por_filamento") or []
    return {i + 1: float(x) for i, x in enumerate(g) if x}


def materials_from_slice(placa: dict) -> Dict[int, str]:
    """{cabezal: material} según el ``filament_type`` del G-code (el filamento i va en el cabezal i + 1)."""
    return {i + 1: t for i, t in enumerate(placa.get("tipos_filamento") or []) if t}


def compare_batches(results: List[dict]) -> List[dict]:
    """Resume varias tandas (1 vs N copias) por costo y horas por unidad."""
    return [{"unidades": r["unidades_por_tanda"], "horas_por_unidad": r["horas_por_unidad"],
             "costo_por_unidad": r["costo_por_unidad"], "precio_sugerido": r["precio_sugerido"]} for r in results]

"""Revisión antes de imprimir: compara lo que pide un G-code con el filamento cargado en la U1
y arma los comandos de preparación del firmware (mapa de cabezales y preferencias)."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional

HEADS = 4
# Distancia RGB a partir de la cual el color cargado se considera otro color. Los perfiles de Snapmaker
# y los colores que guarda la pantalla difieren unos 50 puntos para el mismo carrete.
COLOR_TOLERANCE = 80


def normalize_map(mapa: Optional[Dict]) -> Dict[int, int]:
    """{filamento del G-code (1..32): cabezal físico (1..4)}; acepta claves en texto (JSON)."""
    out: Dict[int, int] = {}
    for k, v in (mapa or {}).items():
        fil, head = int(k), int(v)
        if not 1 <= fil <= 32:
            raise ValueError(f"filamento {fil} fuera de rango (1-32)")
        if not 1 <= head <= HEADS:
            raise ValueError(f"cabezal {head} no existe (1-{HEADS})")
        out[fil] = head
    return out


def _rgb(hex_color: str) -> tuple:
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _color_distance(a: str, b: str) -> float:
    return sum((x - y) ** 2 for x, y in zip(_rgb(a), _rgb(b))) ** 0.5


def check_loaded(info: dict, heads: List[dict], mapa: Optional[Dict] = None) -> dict:
    """Compara los filamentos que usa el G-code (``parse_gcode``) con lo cargado (``Printer.loaded_filament``).

    Bloquea si un cabezal usado no tiene filamento o el material no coincide; avisa si el color es otro."""
    mapa = normalize_map(mapa)
    by_head = {h["cabezal"]: h for h in heads}
    colors = info.get("colores_filamento") or []
    types = info.get("tipos_filamento") or []
    blockers: List[str] = []
    warnings: List[str] = []
    assignment = []
    used = info.get("cabezales_usados") or []
    if not used:
        warnings.append("No pude saber qué filamentos usa el G-code; no revisé el filamento cargado.")
    for fil in used:
        head = mapa.get(fil, fil)
        loaded = by_head.get(head)
        want_color = colors[fil - 1] if fil - 1 < len(colors) else None
        want_type = types[fil - 1] if fil - 1 < len(types) else None
        row = {"filamento": fil, "cabezal": head, "color_archivo": want_color,
               "color_cargado": loaded.get("color") if loaded else None,
               "tipo_archivo": want_type, "tipo_cargado": loaded.get("tipo") if loaded else None}
        assignment.append(row)
        if head > HEADS:
            blockers.append(f"El filamento {fil} no tiene cabezal: asígnalo con mapa_cabezales (1-{HEADS}).")
            continue
        if not loaded or not loaded.get("cargado"):
            blockers.append(f"El filamento {fil} va al cabezal {head}, que está sin filamento.")
            continue
        have_type = (loaded.get("tipo") or "").strip()
        if want_type and have_type.upper() in ("", "NONE"):  # firmware default when the screen has no material
            warnings.append(f"La U1 no sabe qué material tiene el cabezal {head}; el filamento {fil} es {want_type}. "
                            "Revísalo en la pantalla antes de imprimir.")
        elif want_type and want_type.upper() != have_type.upper():
            blockers.append(f"El filamento {fil} es {want_type}, pero el cabezal {head} tiene {have_type}.")
        if want_color and loaded.get("color") and _color_distance(want_color, loaded["color"]) > COLOR_TOLERANCE:
            warnings.append(f"El filamento {fil} es de color {want_color} y el cabezal {head} tiene {loaded['color']}: "
                            "saldrá con el color cargado.")
    return {"ok": not blockers, "bloqueantes": blockers, "avisos": warnings, "asignacion": assignment}


def setup_script(used: Iterable[int], mapa: Optional[Dict] = None, nivelar_cama: bool = False,
                 calibrar_flujo: bool = False, timelapse: bool = True, apagar_luz: bool = True) -> str:
    """Comandos del firmware de la U1 que se envían justo antes de iniciar (como lo hace Snapmaker Orca).

    Los números son 1..N para el usuario; el firmware usa índices desde 0."""
    mapa = normalize_map(mapa)
    used = sorted(set(used))
    unmapped = [f for f in used if mapa.get(f, f) > HEADS]
    if unmapped:
        raise ValueError(f"filamentos sin cabezal: {unmapped}; asígnalos con mapa_cabezales")
    lines = [f"SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER={f - 1} MAP_EXTRUDER={mapa.get(f, f) - 1}" for f in used]
    heads = sorted({mapa.get(f, f) - 1 for f in used})
    if heads:
        lines.append("SET_PRINT_USED_EXTRUDERS EXTRUDERS=" + ",".join(map(str, heads)))
    lines.append(f"SET_PRINT_PREFERENCES BED_LEVEL={int(nivelar_cama)} FLOW_CALIBRATE={int(calibrar_flujo)} "
                 f"TIME_LAPSE_CAMERA={int(timelapse)} END_LED_TURN_OFF={int(apagar_luz)}")
    # END_LED_TURN_OFF is a stored preference: PRINT_END turns the chamber light off when it is set
    # (only on a normal finish; the firmware's cancel macro leaves the light on).
    return "\n".join(lines)

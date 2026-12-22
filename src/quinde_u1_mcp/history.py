"""Totales del historial de impresiones, ya calculados, para quien no puede sumar (p. ej. un asistente de voz)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

TOP_FILES = 12


def _hours(seconds: float) -> float:
    return round(seconds / 3600, 1)


def _epoch(value, end: bool = False) -> Optional[float]:
    """Fecha ISO ("2026-12-01", "2026-12-01T18:30") o epoch (número o texto) a epoch. Una fecha sin hora
    usada como ``hasta`` incluye el día completo."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"Fecha no válida: {value!r}. Usa ISO (2026-12-01) o epoch.") from e
    if end and len(text) == 10:  # date only: up to the end of that day
        dt += timedelta(days=1) - timedelta(milliseconds=1)
    return dt.timestamp()


def _date(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else None


def _file_row(name: str, rows: list) -> dict:
    return {"archivo": name, "veces": len(rows),
            "horas_imprimiendo": _hours(sum(r["segundos_imprimiendo"] for r in rows)),
            "horas_reales": _hours(sum(r["segundos_reales"] for r in rows)),
            "gramos_gcode": round(sum(r["gramos_gcode"] or 0 for r in rows), 1)}


def summarize_history(jobs: list, archivo: Optional[str] = None, desde=None, hasta=None,
                      estado: Optional[str] = None, tiempo_en_curso_s: Optional[int] = None) -> dict:
    """Resume las filas de ``Printer.history`` (las mismas de historial_u1) en un dict pequeño.

    ``tiempo_en_curso_s`` es el ``tiempo_imprimiendo_s`` de ``Printer.status``: Moonraker deja en 0 el
    tiempo imprimiendo de un trabajo ``in_progress`` hasta que termina.
    """
    t0, t1 = _epoch(desde), _epoch(hasta, end=True)
    needle = (archivo or "").strip().lower()
    wanted = (estado or "").strip().lower()
    rows = []
    for j in jobs:
        start = j.get("inicio")
        if needle and needle not in (j.get("archivo") or "").lower():
            continue
        if wanted and (j.get("estado") or "").lower() != wanted:
            continue
        if (t0 is not None or t1 is not None) and start is None:
            continue
        if (t0 is not None and start < t0) or (t1 is not None and start > t1):
            continue
        rows.append(dict(j))

    out: dict = {}
    current = next((r for r in rows if r.get("estado") == "in_progress"), None)  # history is newest first
    if current is not None:
        out["incluye_impresion_en_curso"] = True
        if tiempo_en_curso_s:
            current["segundos_imprimiendo"] = max(current["segundos_imprimiendo"], int(tiempo_en_curso_s))
            out["en_curso"] = {"archivo": current.get("archivo"),
                               "horas_imprimiendo": _hours(current["segundos_imprimiendo"])}

    by_state: dict = {}
    by_file: dict = {}
    for r in rows:
        by_state[r.get("estado")] = by_state.get(r.get("estado"), 0) + 1
        by_file.setdefault(r.get("archivo") or "(sin nombre)", []).append(r)
    files = sorted(by_file.items(), key=lambda kv: (-sum(r["segundos_imprimiendo"] for r in kv[1]), kv[0]))

    starts = [r["inicio"] for r in rows if r.get("inicio")]
    ends = [r.get("fin") or r.get("inicio") for r in rows if r.get("fin") or r.get("inicio")]
    summary = {
        "impresiones": len(rows),
        "por_estado": by_state,
        "horas_imprimiendo": _hours(sum(r["segundos_imprimiendo"] for r in rows)),
        "horas_reales": _hours(sum(r["segundos_reales"] for r in rows)),
        "filamento_m_real": round(sum(r.get("filamento_mm_real") or 0 for r in rows) / 1000, 1),
        "gramos_gcode": round(sum(r.get("gramos_gcode") or 0 for r in rows), 1),
        "primera_fecha": _date(min(starts)) if starts else None,
        "ultima_fecha": _date(max(ends)) if ends else None,
        "por_archivo": [_file_row(name, rs) for name, rs in files[:TOP_FILES]],
    }
    rest = files[TOP_FILES:]
    if rest:
        other = _file_row("", [r for _, rs in rest for r in rs])
        del other["archivo"]
        summary["otros"] = {"archivos": len(rest), **other}
    filters = {k: v for k, v in (("archivo", archivo), ("desde", desde), ("hasta", hasta), ("estado", estado)) if v}
    if filters:
        summary["filtros"] = filters
    summary.update(out)
    return summary

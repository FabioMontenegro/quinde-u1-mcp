"""Recuperar impresiones interrumpidas: leer los logs de la U1, ubicar dónde se cortó un G-code y generar
el G-code de la parte que faltó (bajada a la cama) para imprimirla aparte y pegarla."""

from __future__ import annotations

import re
from bisect import bisect_right
from itertools import groupby
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional

ERROR_RE = re.compile(r"(?i)\b(error|failed|exception|shutdown|malfunction)\b|\"coded\"")
# Routine U1 firmware lines that contain those words but are not problems: missing optional state files and
# periodic feeder status dictionaries.
NOISE_RE = re.compile(r"bg read failed|\[feed\] current state")


def filter_log(text: str, lines: int = 150, search: Optional[str] = None, only_errors: bool = False) -> List[str]:
    """Últimas ``lines`` líneas del log que contienen ``search`` (sin distinguir mayúsculas) y/o parecen errores."""
    out = [l for l in text.splitlines() if l.strip()]
    if search:
        out = [l for l in out if search.lower() in l.lower()]
    if only_errors:
        # Indented lines are the printer config the log repeats at each start (macro bodies), not events.
        out = [l for l in out if ERROR_RE.search(l) and not NOISE_RE.search(l) and not l[:1].isspace()]
    return out[-lines:] if lines else out


def _code(raw: str) -> str:
    # The firmware pads some fields with spaces ("0002-0523-   3-0042"); the screen shows 0002-0523-0003-0042.
    return "-".join(p.strip().zfill(4) for p in raw.split("-"))


def parse_power_loss(log_text: str) -> Optional[Dict]:
    """Datos del último intento de recuperación tras un corte de luz en un klippy.log de la U1, o None."""
    lines = log_text.splitlines()
    starts = [i for i, l in enumerate(lines) if "power_loss start print, filename:" in l]
    if not starts:
        return None
    s = starts[-1]

    def last_before(key: str) -> Optional[str]:
        for l in reversed(lines[max(0, s - 200):s]):
            if f":{key}: " in l or l.startswith(f"{key}: "):
                return l.split(f"{key}: ", 1)[1].strip()
        return None

    info = {
        "evento": "recuperacion_tras_corte",
        "hora_utc": lines[s][:18],
        "archivo": Path(lines[s].split("filename:", 1)[1].strip()).name,
        "linea": int(last_before("current_line") or 0) or None,
        "byte": int(last_before("last_file_pos") or 0) or None,
        "herramienta": last_before("extruder_id"),
        "fallo": None,
    }
    for l in lines[s:]:
        if "Failed to restore pl_print, error:" in l:
            msg = re.search(r'"msg":\s*"([^"]+)"', l)
            code = re.search(r'"coded":\s*"([^"]+)"', l)
            info["fallo"] = (msg.group(1) if msg else l.split("error:", 1)[1].strip())
            if code:
                info["fallo"] += f" (código {_code(code.group(1))})"
            break
        if "Start printer at" in l:  # rebooted before any verdict
            break
    return info


def same_file(name: Optional[str], wanted: str) -> bool:
    """True when a G-code file name matches what the user asked for (case and .gcode ignored)."""
    if not name:
        return False
    a, b = Path(name).name.lower(), Path(wanted).name.lower()
    return a == b or a.removesuffix(".gcode") == b.removesuffix(".gcode")


def parse_print_exit(log_text: str, archivo: Optional[str] = None) -> Optional[Dict]:
    """Última vez que el firmware salió de una impresión (detenida por un error o cancelada, o terminada), o None.
    Con ``archivo``, la última salida de ese archivo."""
    lines = log_text.splitlines()
    exits = [i for i, l in enumerate(lines) if "Exiting SD card print, lines=" in l]
    for e in reversed(exits):
        finished = next((l.split("print, file: ", 1)[1].strip() for l in lines[max(0, e - 3):e]
                         if "Finished SD card print, file: " in l), None)
        path = finished or next((l.split("file: ", 1)[1].strip() for l in lines[e + 1:e + 4] if ":file: " in l), None)
        name = Path(path).name if path else None
        if archivo and not same_file(name, archivo):
            continue
        m = re.search(r"lines=(\d+).*file_position=(\d+)", lines[e])
        reason = None
        for l in reversed(lines[max(0, e - 40):e]):
            r = re.search(r"Raising exception: id:(\d+) index:(\d+) code:(\d+).*message: (.+)$", l)
            if r:
                reason = f"{r.group(4).strip()} (error {r.group(1)}-{r.group(2)}-{r.group(3)})"
                break
        return {"evento": "impresion_terminada" if finished else "impresion_detenida", "hora_utc": lines[e][:18],
                "archivo": name, "linea": int(m.group(1)) if m else None, "byte": int(m.group(2)) if m else None,
                "herramienta": None, "fallo": reason}
    return None


def locate_offset(path: str | Path, offset: int) -> Dict:
    """Línea, capa, Z y herramienta activa en una posición (byte) de un G-code de Orca."""
    pos = 0
    layer = 0
    z = None
    tool = None
    found = None
    with open(path, "rb") as fh:
        for n, raw in enumerate(fh, start=1):
            line = raw.decode("utf-8", "ignore").rstrip("\r\n")
            if found is None and pos <= offset < pos + len(raw):
                found = {"linea": n, "linea_texto": line.strip(), "capa": layer, "z": z, "herramienta_activa": tool}
            if line.startswith(";LAYER_CHANGE"):
                layer += 1
            elif line.startswith(";Z:") and found is None:
                z = float(line[3:])
            elif found is None and line[:1] == "T" and line[1:2].isdigit():
                tool = line.split()[0]
            pos += len(raw)
    if found is None:
        raise ValueError(f"el byte {offset} está fuera del archivo ({pos} bytes)")
    found["capas_totales"] = layer
    found["avance_%"] = round(100 * offset / pos, 1)
    return found


def top_part(src: str | Path, dst: str | Path, from_layer: int, *, excluir_objetos: Optional[List[str]] = None,
             temperatura: Optional[int] = None, velocidad_pct: Optional[int] = None,
             max_volumetrico: Optional[float] = None) -> Dict:
    """Escribe en ``dst`` las capas ``from_layer``.. de ``src`` bajadas a la cama, con el inicio original.

    - El modelo y la torre de purga bajan cada uno lo suyo: con ``wipe_tower_no_sparse_layers`` la torre se salta
      capas y queda más abajo que el modelo. Su primera capa en la parte queda en la cama; si ya empezaba ahí
      (primer cambio de cabezal después del corte), no se mueve. La torre se reconoce por ``;TYPE:Prime tower``.
    - Antes de escribir se comprueba la altura de cada extrusión. Si la torre no se puede ubicar con seguridad,
      lanza ``ValueError`` y no escribe nada.
    - Las subidas relativas (G91) de los cambios de cabezal no se tocan.
    - La nueva primera capa va sin ventiladores, con aceleración 500 y al 50 % de velocidad; en la siguiente se
      restauran ventiladores, aceleración y temperaturas que estaban vigentes.
    - ``excluir_objetos``: nombres de objetos del G-code (EXCLUDE_OBJECT_DEFINE/START) que no se imprimen; se
      inserta ``EXCLUDE_OBJECT NAME=...`` antes de la nueva primera capa. Un nombre desconocido es un error.
    - ``temperatura``: desde la segunda capa, la boquilla activa pasa a esa temperatura y los calentamientos
      posteriores a la temperatura de impresión (precalentamientos de cambio de cabezal) también; los
      enfriamientos de los cabezales en espera no se tocan.
    - ``velocidad_pct``: factor M220 desde la segunda capa (en vez de 100 %). Si una torre que se bajó empieza
      después, su primera capa va más lenta (como mucho a este factor) y luego se restaura.
    - ``max_volumetrico`` (mm³/s): baja el factor M220 de cada tramo para que el caudal pico ordenado por el
      G-code (E, distancia y F de cada movimiento) no lo supere.
    """
    lines = Path(src).read_text(encoding="utf-8", errors="ignore").split("\n")
    starts = [i for i, l in enumerate(lines) if l.startswith(";LAYER_CHANGE")]
    if not 2 <= from_layer <= len(starts):
        raise ValueError(f"desde_capa debe estar entre 2 y {len(starts)}")
    if temperatura is not None and not 150 <= temperatura <= 300:  # same cap as ajustar_impresion
        raise ValueError("temperatura debe estar entre 150 y 300 °C")
    if velocidad_pct is not None and not 10 <= velocidad_pct <= 300:
        raise ValueError("velocidad_pct debe estar entre 10 y 300")
    if max_volumetrico is not None and not max_volumetrico > 0:
        raise ValueError("max_volumetrico debe ser mayor que 0 mm³/s")
    excluded = _resolve_objects(lines, excluir_objetos) if excluir_objetos else []
    cut = starts[from_layer - 1]
    cut_z = float(lines[cut + 1].split(":")[1])
    height = float(lines[cut + 2].split(":")[1])
    shift = round(cut_z - height, 4)
    new_total = len(starts) - from_layer + 1
    _, before = _extrusions(lines[:cut])
    moves, _ = _extrusions(lines[cut:], before)
    tower_shift, tower_z = _tower_frame(lines[cut:], moves, shift)
    # First bed layer of a lowered tower, printed slowly. Level with the model in the first layer, it keeps its speed.
    slow_layer, slow_start, slow_end = None, -1, -1
    if tower_shift:
        first = next(m for m in moves if m.tower)
        if first.layer > 1 or tower_shift != shift:
            slow_layer, slow_start = first.layer, first.line
            slow_end = max(m.line for m in moves if m.tower and m.layer == first.layer)

    p_cut, r_cut = 0, None
    state: Dict[str, str] = {}
    tool: Optional[str] = None
    for l in lines[:cut]:
        s = l.split(";")[0].strip()
        m = re.match(r"M73 P(\d+) R(\d+)", s)
        if m:
            p_cut, r_cut = int(m.group(1)), int(m.group(2))
        if l[:1] == ";" or not s:
            continue
        if _TOOL_RE.match(s):
            tool = s.split()[0]
        elif s.startswith("M106"):
            p = re.search(r"\bP(\d+)", s)
            state["fan" + (p.group(1) if p else "")] = s
        elif s.startswith("SET_VELOCITY_LIMIT"):
            state["accel"] = s
        elif re.match(r"M104 .*T\d", s):
            state["temp" + re.search(r"T(\d)", s).group(1)] = s

    first_pct, rest_pct = 50, (100 if velocidad_pct is None else velocidad_pct)
    peaks = (0.0, 0.0)
    if max_volumetrico is not None:
        peaks = _peak_flows(lines, cut, {n.upper() for n in excluded})
        if peaks[0]:
            first_pct = min(first_pct, max(1, int(100 * max_volumetrico / peaks[0])))
        if peaks[1]:
            rest_pct = min(rest_pct, max(1, int(100 * max_volumetrico / peaks[1])))
    # Print temperature of each head in the part: the hottest target set for it (standby/cooldown are lower).
    hot: Dict[str, float] = {}
    if temperatura is not None:
        t = tool
        for l in lines[cut:]:
            s = l.split(";")[0].strip()
            if _TOOL_RE.match(s):
                t = s.split()[0]
            target = _heater_target(s, t)
            if target:
                hot[target[0]] = max(hot.get(target[0], 0.0), target[1])
    heated: set = set()

    z_re = re.compile(r"(\bZ)(-?\d*\.?\d+)")
    out = lines[:starts[0]]
    if excluded:
        out += ["; quinde-u1-mcp: objects excluded on request"] + [f"EXCLUDE_OBJECT NAME={n}" for n in excluded]
    body = len(out)
    absolute, layer_no, layer_z, prev_z = True, 0, cut_z, shift
    first_fans: Dict[str, str] = {}
    object_open = False
    slow_pct = first_pct if slow_layer == 1 else min(first_pct, rest_pct)
    slow_done, saved = slow_layer is None, False  # saved: between M220 B and M220 R
    zs: List[float] = []
    for idx, l in enumerate(lines[cut:]):
        s = l.split(";")[0].strip()
        if s in ("M220 B", "M220 R"):
            saved = s == "M220 B"
        if idx == slow_start and slow_layer > 1:
            out += ["; quinde-u1-mcp: first tower layer on the bed, gentle for adhesion", f"M220 S{slow_pct}"]
        if not slow_done and layer_no >= slow_layer and re.match(r"M220 S\d", s):
            l = f"M220 S{slow_pct}"  # the tool change resets the speed before purging on the tower
        if _TOOL_RE.match(s):
            tool = s.split()[0]
        if l.startswith(";LAYER_CHANGE"):
            layer_no += 1
            if layer_no == 2:
                restore = {**{k: v for k, v in state.items() if k != "accel"}, **first_fans}
                out += ["; quinde-u1-mcp: restore normal settings after the new first layer", f"M220 S{rest_pct}"]
                out += [restore[k] for k in sorted(restore)]
                if "accel" in state:
                    out.append(state["accel"])
                if temperatura is not None:
                    out.append(f"M104 S{temperatura} T{tool[1:]}" if tool else f"M104 S{temperatura}")
                    heated.add(tool or "activo")
        if temperatura is not None and layer_no >= 2:
            target = _heater_target(s, tool)
            if target and target[1] >= 170 and target[1] == hot.get(target[0]):
                l = re.sub(r"\bS\d+(?:\.\d+)?", f"S{temperatura}", l, count=1)
                heated.add(target[0])
        if s == "G91":
            absolute = False
        elif s == "G90":
            absolute = True
        if l.startswith(";Z:"):
            prev_z, layer_z = (layer_z if layer_no > 1 else shift), float(l[3:])
            l = ";Z:%s" % _num(layer_z - shift)
        elif l.startswith(";HEIGHT:") and layer_no == 1:
            out += [l, "; quinde-u1-mcp: new first layer (original layer %d), gentle for adhesion" % from_layer,
                    "SET_VELOCITY_LIMIT ACCEL=500 ACCEL_TO_DECEL=250", f"M220 S{first_pct}"]
            continue
        elif re.fullmatch(r";-?\d+\.?\d*", l) and idx and lines[cut + idx - 1].startswith((";BEFORE_LAYER", ";AFTER_LAYER")):
            l = ";" + _num(float(l[1:]) - shift)
        elif re.match(r"^G[0-3] ", s) and "Z" in s and absolute:
            in_tower = idx in tower_z
            if not in_tower and float(z_re.search(s).group(2)) < prev_z - 0.05:
                raise ValueError(f"capa {from_layer + layer_no - 1}: hay un movimiento por debajo de la capa anterior "
                                 "fuera de las visitas a la torre de purga (¿torre sin etiqueta, impresión por objeto "
                                 "o alturas de capa distintas?); no genero la parte")

            def lower(m):
                z = float(m.group(2))
                if in_tower:
                    return m.group(1) + _num(z - tower_shift) if tower_shift else m.group(0)
                nz = z - shift
                if layer_no == 1:
                    nz = max(nz, height)  # travel ramps start at the previous layer, now the bed
                zs.append(nz)
                return m.group(1) + _num(nz)

            l = z_re.sub(lower, l, count=1)
        elif s.startswith("SET_PRINT_STATS_INFO"):
            l = re.sub(r"TOTAL_LAYER=\d+", f"TOTAL_LAYER={new_total}", l)
            l = re.sub(r"CURRENT_LAYER=(\d+)", lambda m: f"CURRENT_LAYER={int(m.group(1)) - from_layer + 1}", l)
        elif s.startswith("M73 P"):
            m = re.match(r"M73 P(\d+) R(\d+)", s)
            if m:
                p = round((int(m.group(1)) - p_cut) * 100 / max(1, 100 - p_cut))
                l = f"M73 P{max(0, min(100, p))} R{m.group(2)}"
        if s.startswith("EXCLUDE_OBJECT_START"):
            object_open = True
        if layer_no == 1:
            if s.startswith("EXCLUDE_OBJECT_END") and not object_open:
                out.append("; quinde-u1-mcp: removed orphan " + s)  # closes an object opened in a skipped layer
                continue
            if s.startswith("M106"):
                p = re.search(r"\bP(\d+)", s)
                first_fans["fan" + (p.group(1) if p else "")] = s
                out.append("; quinde-u1-mcp: fan held off on first layer: " + s)
                continue
            if s.startswith("SET_VELOCITY_LIMIT"):
                state["accel"] = s
                out.append("; quinde-u1-mcp: first layer accel: " + s)
                continue
        out.append(l)
        if not slow_done and idx >= slow_start:
            if idx >= slow_end and not saved:
                slow_done = True
                if slow_layer > 1:
                    out += ["; quinde-u1-mcp: restore normal speed after the first tower layer", f"M220 S{rest_pct}"]
                elif layer_no > 1:
                    out.append(f"M220 S{rest_pct}")  # M220 R came after the normal speed was restored
            elif s == "M220 R" and slow_layer > 1:
                out.append(f"M220 S{slow_pct}")  # it restored the speed saved before the slow layer

    _, start = _extrusions(out[:body])
    printed, _ = _extrusions(out[body:], start._replace(tower=before.tower, height=before.height))
    _check_heights(moves, printed, shift, tower_shift, height)
    text = "\n".join(out)
    text = re.sub(r"(; max_z_height: )[\d.]+", lambda m: m.group(1) + "%.2f" % (layer_z - shift), text)
    text = re.sub(r"SET_PRINT_STATS_INFO TOTAL_LAYER=\d+ CURRENT_LAYER=0",
                  f"SET_PRINT_STATS_INFO TOTAL_LAYER={new_total} CURRENT_LAYER=0", text)
    text = re.sub(r"; total layer number: \d+", f"; total layer number: {new_total}", text)
    text = re.sub(r"; total layers count = \d+", f"; total layers count = {new_total}", text)
    if r_cut is not None:
        text = re.sub(r"^M73 P0 R\d+$", f"M73 P0 R{r_cut}", text, flags=re.M)
        h, m = divmod(r_cut, 60)
        text = re.sub(r"(; estimated printing time \(normal mode\) = ).*", rf"\g<1>{h}h {m}m 0s", text)
    Path(dst).write_text(text, encoding="utf-8", newline="\n")
    _rewrite_filament_totals(dst)
    res = {"archivo": str(dst), "desde_capa": from_layer, "capas": new_total, "desplazamiento_mm": shift,
           "z_minima": min(zs) if zs else None, "z_maxima": max(zs) if zs else None,
           "minutos_estimados": r_cut}
    if tower_shift:
        res["desplazamiento_torre_mm"] = tower_shift
        res["avisos"] = [f"La torre de purga bajó {_num(tower_shift)} mm y su primera capa queda en la cama "
                         "sin falda (brim): revisa el archivo en la vista previa y vigila que se pegue."]
    if excluded:
        res["objetos_excluidos"] = excluded
    if temperatura is not None:
        res["temperatura_c"] = temperatura
        res["cabezales_temperatura"] = sorted(heated)
    if velocidad_pct is not None or max_volumetrico is not None:
        res["velocidad_pct"] = rest_pct
    if max_volumetrico is not None:
        res["velocidad_primera_capa_pct"] = first_pct
        res["max_volumetrico_mm3s"] = max_volumetrico
        res["flujo_pico_mm3s"] = round(peaks[1], 2)
    return res


_TOOL_RE = re.compile(r"T\d+$")
_Z_TOL = 0.02  # mm


class _Move(NamedTuple):
    """Extrusión en XY: línea, capa (desde 1), si es de la torre, Z y alto de capa."""
    line: int
    layer: int
    tower: bool
    z: Optional[float]
    height: float


class _State(NamedTuple):
    z: Optional[float] = None
    absolute: bool = True
    tower: bool = False
    height: float = 0.0


def _is_tower(line: str) -> bool:
    return line.startswith(";TYPE:") and line[6:].strip() in ("Prime tower", "Wipe tower")


def _extrusions(lines: List[str], state: _State = _State()) -> tuple:
    """Extrusiones en XY de ``lines`` con su Z real (sigue G90/G91) y el estado al terminar."""
    z, absolute, tower, height = state
    layer = 0
    moves: List[_Move] = []
    for i, l in enumerate(lines):
        if l.startswith(";LAYER_CHANGE"):
            layer += 1
        elif l.startswith(";TYPE:"):
            tower = _is_tower(l)
        elif l.startswith(";HEIGHT:"):
            height = float(l.split(":")[1])
        s = l.split(";")[0].strip()
        if s == "G90":
            absolute = True
        elif s == "G91":
            absolute = False
        elif re.match(r"G[0-3]\b", s):
            m = re.search(r"\bZ(-?\d*\.?\d+)", s)
            if m:
                z = float(m.group(1)) if absolute else (None if z is None else z + float(m.group(1)))
            e = re.search(r"\bE(-?\d*\.?\d+)", s)
            if e and float(e.group(1)) > 0 and re.search(r"\b[XY]", s):
                moves.append(_Move(i, layer, tower, z, height))
    return moves, _State(z, absolute, tower, height)


def _tower_frame(lines: List[str], moves: List[_Move], shift: float) -> tuple:
    """Cuánto baja la torre y las líneas con Z absoluta de sus visitas.

    Una visita va desde la última Z absoluta antes de su primera extrusión (la bajada a la torre) hasta la última.
    """
    tower = [m for m in moves if m.tower]
    if not tower:
        return 0.0, set()
    if any(m.z is None for m in tower):
        raise ValueError("no pude ubicar la altura de la torre de purga; no genero la parte")
    tower_shift = round(tower[0].z - tower[0].height, 4)
    if abs(tower_shift) <= _Z_TOL:
        tower_shift = 0.0
    elif abs(tower_shift - shift) <= _Z_TOL:
        tower_shift = shift  # level with the model
    if not 0 <= tower_shift <= shift:
        raise ValueError(f"la torre de purga empieza en Z {_num(tower[0].z)} y no se puede bajar a la cama con "
                         "seguridad; no genero la parte")
    top = tower_shift
    for m in tower:
        if m.z < top - _Z_TOL or m.z - m.height > top + _Z_TOL:
            raise ValueError(f"a la torre de purga le falta apoyo en Z {_num(m.z)}; no genero la parte")
        top = max(top, m.z)

    absolute, z_lines = True, []
    for i, l in enumerate(lines):
        s = l.split(";")[0].strip()
        if s in ("G90", "G91"):
            absolute = s == "G90"
        elif absolute and re.match(r"G[0-3]\b.*\bZ-?\d*\.?\d", s):
            z_lines.append(i)
    if not z_lines or tower[0].line < z_lines[0]:
        raise ValueError("el corte queda en medio de una visita a la torre de purga; no genero la parte (prueba con "
                         "otra capa)")
    frame: set = set()
    last = -1
    for (_, is_tower), group in groupby(moves, key=lambda m: (m.layer, m.tower)):
        visit = list(group)
        first, end = visit[0].line, visit[-1].line
        if is_tower:
            entry = bisect_right(z_lines, first) - 1
            if entry >= 0 and z_lines[entry] > last:
                frame.update(z_lines[entry:bisect_right(z_lines, end)])
        last = end
    return tower_shift, frame


def _check_heights(source: List[_Move], printed: List[_Move], shift: float, tower_shift: float,
                   height: float) -> None:
    """Comprueba que cada extrusión de la parte quedó a su altura; si no, lanza ValueError."""
    if len(source) != len(printed):
        raise ValueError("la parte no tiene las mismas extrusiones que el original; no la genero")
    for a, b in zip(source, printed):
        if a.z is None:
            continue
        want = a.z - (tower_shift if a.tower else shift)
        if a.layer == 1 and not a.tower:
            want = max(want, height)
        if a.tower != b.tower or b.z is None or abs(b.z - want) > _Z_TOL:
            what = "la torre de purga" if a.tower else "el modelo"
            raise ValueError(f"{what} no queda a su altura en la capa {a.layer} de la parte (Z {b.z} en vez de "
                             f"{_num(want)}); no la genero")


def _heater_target(code: str, active: Optional[str]) -> Optional[tuple]:
    """(cabezal, °C) de un M104/M109; sin T se refiere al cabezal activo."""
    if not re.match(r"M10[49]\b", code):
        return None
    s = re.search(r"\bS(\d+(?:\.\d+)?)", code)
    t = re.search(r"\bT(\d+)", code)
    head = "T" + t.group(1) if t else active
    return (head, float(s.group(1))) if s and head else None


def _resolve_objects(lines: List[str], wanted: List[str]) -> List[str]:
    """Nombres del G-code (como aparecen en él) que corresponden a ``wanted``, sin distinguir mayúsculas."""
    names: List[str] = []
    for l in lines:
        m = re.match(r"EXCLUDE_OBJECT_(?:DEFINE|START) NAME=(\S+)", l)
        if m and m.group(1) not in names:
            names.append(m.group(1))
    by_upper = {n.upper(): n for n in names}
    unknown = [w for w in wanted if w.upper() not in by_upper]
    if unknown:
        raise ValueError(f"objetos desconocidos: {', '.join(unknown)}; los objetos del G-code son: "
                         f"{', '.join(names) or 'ninguno (el G-code no etiqueta objetos)'}")
    out: List[str] = []
    for w in wanted:
        if by_upper[w.upper()] not in out:
            out.append(by_upper[w.upper()])
    return out


def _peak_flows(lines: List[str], cut: int, excluded: set) -> tuple:
    """Caudal volumétrico pico (mm³/s) ordenado al 100 % en la primera capa de la parte y en el resto.

    Usa E, la distancia XY (arcos G2/G3 por su longitud) y F de cada movimiento que extruye; omite los
    objetos excluidos. Es el caudal pedido: la impresora nunca va más rápido que F, así que es una cota superior.
    """
    import math

    diam = [1.75]
    for l in lines[:400]:
        m = re.match(r"; filament_diameter\s*[:=]\s*(.+)", l)
        if m:
            diam = [float(v) for v in m.group(1).split(",")]
            break
    x = y = 0.0
    e_abs, f, absolute, rel_e = 0.0, 0.0, True, False
    tool, obj, layer = 0, None, 0
    peaks = [0.0, 0.0]
    for i, l in enumerate(lines):
        if l.startswith(";LAYER_CHANGE") and i >= cut:
            layer += 1
        s = l.split(";")[0].strip()
        if not s:
            continue
        if s == "G90":
            absolute = True
        elif s == "G91":
            absolute = False
        elif s.startswith("M83"):
            rel_e = True
        elif s.startswith("M82"):
            rel_e = False
        elif _TOOL_RE.match(s):
            tool = int(s[1:])
        elif s.startswith("EXCLUDE_OBJECT_START"):
            obj = s.split("NAME=", 1)[-1].split()[0].upper()
        elif s.startswith("EXCLUDE_OBJECT_END"):
            obj = None
        elif s.startswith("G92"):
            m = re.search(r"\bE(-?\d*\.?\d+)", s)
            if m:
                e_abs = float(m.group(1))
        m = re.match(r"G([0-3])\b", s)
        if not m:
            continue
        p = {k: float(v) for k, v in re.findall(r"\b([XYEFIJ])(-?\d*\.?\d+)", s)}
        f = p.get("F", f)
        nx = (p.get("X", x) if absolute else x + p.get("X", 0.0))
        ny = (p.get("Y", y) if absolute else y + p.get("Y", 0.0))
        e = 0.0
        if "E" in p:
            e = p["E"] if rel_e else p["E"] - e_abs
            e_abs = e_abs + e if rel_e else p["E"]
        if m.group(1) in "23" and ("I" in p or "J" in p):
            cx, cy = x + p.get("I", 0.0), y + p.get("J", 0.0)
            a0, a1 = math.atan2(y - cy, x - cx), math.atan2(ny - cy, nx - cx)
            sweep = (a0 - a1) if m.group(1) == "2" else (a1 - a0)
            if sweep <= 1e-9:
                sweep += 2 * math.pi
            dist = math.hypot(x - cx, y - cy) * sweep
        else:
            dist = math.hypot(nx - x, ny - y)
        x, y = nx, ny
        if i < cut or layer == 0 or e <= 0 or dist <= 0 or f <= 0 or obj in excluded:
            continue
        d = diam[tool] if tool < len(diam) else diam[0]
        flow = e * math.pi * (d / 2) ** 2 * (f / 60) / dist
        k = 0 if layer == 1 else 1
        peaks[k] = max(peaks[k], flow)
    return peaks[0], peaks[1]


def _num(x: float) -> str:
    return ("%.3f" % x).rstrip("0").rstrip(".") or "0"


def _rewrite_filament_totals(path: str | Path, heads: int = 4) -> None:
    """Ajusta los gramos de la cabecera a lo que el archivo realmente extruye."""
    import math

    from .slicer import breakdown_gcode

    d = breakdown_gcode(path)
    grams = [0.0] * heads
    for name, groups in d["gramos_por_cabezal"].items():
        i = int(name.split()[1]) - 1
        if 0 <= i < heads:
            grams[i] = sum(groups.values())
    area = math.pi * (1.75 / 2) ** 2
    mm = [g * 1000 / (area * 1.24) for g in grams]
    fmt = lambda xs: ", ".join("%.2f" % x for x in xs)  # noqa: E731
    text = Path(path).read_text(encoding="utf-8")
    text = re.sub(r"(; filament used \[g\] = ).*", lambda m: m.group(1) + fmt(grams), text)
    text = re.sub(r"(; filament used \[mm\] = ).*", lambda m: m.group(1) + fmt(mm), text)
    text = re.sub(r"(; filament used \[cm3\] = ).*", lambda m: m.group(1) + fmt([x * area / 1000 for x in mm]), text)
    text = re.sub(r"(; total filament used \[g\] = ).*", lambda m: m.group(1) + "%.2f" % sum(grams), text)
    Path(path).write_text(text, encoding="utf-8", newline="\n")

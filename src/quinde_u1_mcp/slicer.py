"""Laminado con la CLI de Snapmaker Orca (exacto) o PrusaSlicer (estimación) y lectura del G-code."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from .config import Config

_TIME_RE = re.compile(r"(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?")


def parse_duration(s: str) -> int:
    s = s.strip()
    m = _TIME_RE.fullmatch(s.replace(" ", "")) or _TIME_RE.search(s)
    if not m:
        return 0
    d, h, mi, se = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def fmt_duration(sec: float) -> str:
    sec = int(round(sec))
    h, r = divmod(sec, 3600)
    m, _ = divmod(r, 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"


def _floats(s: str) -> List[float]:
    out = []
    for x in s.split(","):
        x = x.strip()
        try:
            out.append(float(x))
        except ValueError:
            pass
    return out


def parse_gcode(path: str | Path) -> dict:
    """Extrae tiempo, filamento por cabezal y cambios de herramienta de un G-code de Orca/Prusa."""
    info: Dict[str, object] = {"archivo": str(path)}
    toolchanges = 0
    layers = 0
    max_z = 0.0
    tools_seen: set = set()
    active_tool: Optional[int] = None
    real_changes = 0  # T<n> that switch tools; the first select (start sequence) is not a change
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if line.startswith(";"):
                l = line[1:].strip()
                if l.startswith("estimated printing time (normal mode)"):
                    info["segundos"] = parse_duration(l.split("=", 1)[1])
                elif l.startswith("model printing time:"):
                    m = re.search(r"total estimated time:\s*(.+)$", l)
                    if m:
                        info["segundos"] = parse_duration(m.group(1))
                elif l.startswith("filament used [g]"):
                    info["gramos_por_filamento"] = _floats(l.split("=", 1)[1])
                elif l.startswith("filament used [mm]"):
                    info["mm_por_filamento"] = _floats(l.split("=", 1)[1])
                elif l.startswith("total filament used [g]") or l.startswith("total filament weight [g]"):
                    try:
                        info["gramos_total"] = float(l.split("=", 1)[1].split(",")[0])
                    except ValueError:
                        pass
                elif l.startswith("filament_colour ="):
                    info["colores_filamento"] = [("#" + c.strip().lstrip("#")[:6]).upper() if c.strip() else None
                                                 for c in l.split("=", 1)[1].split(";")]
                elif l.startswith("filament_type ="):
                    info["tipos_filamento"] = [t.strip() for t in l.split("=", 1)[1].split(";")]
                elif l.startswith("total filament change"):
                    try:
                        info["cambios_reportados"] = int(l.split("=", 1)[1])
                    except ValueError:
                        pass
                elif l.startswith("CP TOOLCHANGE START"):
                    toolchanges += 1
                elif l.startswith("LAYER_CHANGE") or l.startswith("CHANGE_LAYER"):
                    layers += 1
                elif l.startswith("Z:") or l.startswith("Z_HEIGHT:"):
                    try:
                        max_z = max(max_z, float(l.split(":", 1)[1]))
                    except ValueError:
                        pass
            elif line[:1] == "T" and line[1:2].isdigit():
                t = int(re.match(r"T(\d+)", line).group(1))
                tools_seen.add(t)
                if active_tool is not None and t != active_tool:
                    real_changes += 1
                active_tool = t
    g = info.get("gramos_por_filamento") or []
    if "gramos_total" not in info and g:
        info["gramos_total"] = round(sum(g), 2)
    # Orca's own total is preferred over the CP TOOLCHANGE blocks (it writes one more than it reports),
    # but it leaves out the changes from custom_gcode_per_layer, so the real T<n> switches win when larger.
    info["cambios_de_cabezal"] = max(info.pop("cambios_reportados", toolchanges), real_changes)
    info["capas"] = layers
    info["alto_mm"] = round(max_z, 2)
    info["cabezales_usados"] = sorted(t + 1 for t in tools_seen) if tools_seen else [i + 1 for i, x in enumerate(g) if x > 0]
    if "segundos" in info:
        info["tiempo"] = fmt_duration(info["segundos"])  # type: ignore[arg-type]
    return info


CLI_ERRORS = {
    -1: "error de entorno de Snapmaker Orca", -2: "parámetros inválidos", -3: "no encontró el archivo",
    -5: "error en el archivo de configuración", -6: "error en los datos del 3MF",
    -15: "el 3MF no admite cambiar de impresora", -16: "impresora no soportada", -17: "proceso incompatible con la impresora",
    -18: "valores inválidos en el 3MF", -24: "versión del 3MF no soportada",
    -50: "no hay objetos imprimibles", -51: "error de validación (revisa el proyecto en Snapmaker Orca)",
    -52: "hay objetos parcialmente fuera de la cama", -61: "el filamento no es compatible con el tipo de cama",
    -62: "diferencia de temperatura entre filamentos demasiado grande", -64: "colisión de objetos al imprimir por capa",
    -100: "error de laminado (capas vacías o trayectorias superpuestas)",
    -101: "conflicto de trayectorias, normalmente la torre de purga demasiado cerca de una pieza",
    -1073741819: ("la CLI de Snapmaker Orca se cerró con un error interno (0xC0000005). En 2.4.0 falla con cualquier "
                  "3MF (Snapmaker/OrcaSlicer#935); en 2.4.1-alpha los modelos de varios colores fallan al planear la "
                  "torre de purga. Lamina en la interfaz y usa costear con el G-code exportado"),
}
# Validation errors worth one retry with --no_check. Not -52 (objects off the bed): skipping that check
# could produce moves outside the plate.
RETRY_NO_CHECK = (-51, -100, -101)


def _exit_code(rc: int) -> int:
    if rc > (1 << 31):  # Windows devuelve el código negativo como entero sin signo de 32 bits
        return rc - (1 << 32)
    if 127 < rc < 256:  # Linux/macOS: 8 bits
        return rc - 256
    return rc


def _run_orca(exe: str, project: Path, plate: int, outdir: Path, timeout: int, no_check: bool):
    # GUI-saved 3MFs declare a newer version than the CLI engine (Snapmaker/OrcaSlicer#839).
    cmd = [exe, "--allow-newer-file", "--slice", str(plate), "--outputdir", str(outdir)]
    if no_check:
        cmd.append("--no_check")
    cmd.append(str(project))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return proc, sorted(outdir.glob("plate_*.gcode"))


CLI_CRASH = -1073741819  # 0xC0000005
NO_TOWER_REASON = "estimación sin torre de purga"


def _project_plates(project: Path) -> List[int]:
    """Plate ids of a 3MF, or [] when it cannot be read (the CLI then reports the problem)."""
    try:
        from .threemf import Project

        return [pl["id"] for pl in Project(project).plates]
    except Exception:
        return []


def _single_plate_copy(cfg: Config, src: Path, plate: int, dst: Path, ajustes: Optional[Dict[str, str]] = None) -> dict:
    """3MF with only ``plate`` of ``src``, renumbered as plate 1. Heads stay as they are (identity map)."""
    from .prepare import prepare_for_u1

    identity = {h.numero: h.numero for h in cfg.cabezales}
    return prepare_for_u1(src, dst, cfg, color_map=identity, placas=[plate], ajustes=ajustes)


def _layer_change_heads(project: Path) -> set:
    """Heads named by the per-layer tool changes (custom_gcode_per_layer) of a 3MF."""
    import xml.etree.ElementTree as ET
    import zipfile

    try:
        with zipfile.ZipFile(project) as z:
            root = ET.fromstring(z.read("Metadata/custom_gcode_per_layer.xml"))
    except Exception:
        return set()
    return {int(ly.get("extruder")) for ly in root.iter("layer")
            if ly.get("type") == "2" and (ly.get("extruder") or "").isdigit()}


def _failure(proc, code: int, outdir: Path) -> dict:
    tail = ((proc.stdout or "")[-1200:] + "\n" + (proc.stderr or "")[-1200:]).strip()
    return {"ok": False, "motor": "snapmaker-orca", "codigo_salida": code,
            "motivo": CLI_ERRORS.get(code, "Snapmaker Orca terminó sin generar G-code"),
            "sugerencia": ("Abre el 3MF en Snapmaker Orca y lamínalo: la advertencia que muestre es la causa. "
                           "Si Snapmaker Orca está abierto, ciérralo y vuelve a intentar."),
            "salida": tail, "carpeta": str(outdir)}


def _collect(gcodes: List[Path], project: Path, avisos: List[str]) -> List[dict]:
    placas = []
    for g in gcodes:
        m = re.search(r"plate_(\d+)", g.name)
        plate_no = int(m.group(1)) if m else 1
        try:  # the CLI writes no thumbnails, so the U1 would show its default picture
            from .thumbnail import add_thumbnails

            add_thumbnails(g, project, plate_no)
        except Exception as e:  # a missing picture must never fail the slice
            avisos.append(f"No pude generar la miniatura de la placa {plate_no}: {e}")
        info = parse_gcode(g)
        info["placa"] = int(m.group(1)) if m else None
        placas.append(info)
    return placas


def _retry_without_tower(cfg: Config, exe: str, project: Path, plate: int, outdir: Path, timeout: int,
                         no_check: bool, avisos: List[str]) -> Optional[List[dict]]:
    """After a CLI crash on a multi-head plate, slice a copy without prime tower. None if it does not apply."""
    work = Path(tempfile.mkdtemp(prefix="quinde_u1_mcp_sin_torre_", dir=cfg.work_dir))
    copy = work / f"{project.stem}-sin-torre.3mf"
    try:
        rep = _single_plate_copy(cfg, project, plate, copy, ajustes={"enable_prime_tower": "0"})
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        return None
    heads = set(rep["placas"][0]["cabezales"]) if rep.get("placas") else set()
    heads |= _layer_change_heads(copy)
    if len(heads) <= 1:
        shutil.rmtree(work, ignore_errors=True)
        return None
    proc, gcodes = _run_orca(exe, copy, 1, outdir, timeout, no_check)
    if not gcodes:
        avisos.append(f"Placa {plate}: tampoco se pudo laminar sin torre de purga "
                      f"(código {_exit_code(proc.returncode)}).")
        shutil.rmtree(work, ignore_errors=True)
        return None
    avisos.append(f"Placa {plate}: la CLI de Snapmaker Orca se cerró (0xC0000005) al planear la torre de purga de "
                  f"{len(heads)} cabezales; se laminó una copia sin torre. El tiempo y los gramos son una estimación "
                  "que no incluye el filamento de la torre: lamina en la interfaz para el valor exacto.")
    placas = _collect(gcodes, copy, avisos)
    shutil.rmtree(work, ignore_errors=True)
    for p in placas:
        p.update({"placa": plate, "exacto": False, "motivo": NO_TOWER_REASON})
    return placas


def _slice_one(cfg: Config, exe: str, project: Path, plate: int, outdir: Path, timeout: int, no_check: bool,
               avisos: List[str], plate_ids: List[int]):
    """One CLI run (with its retries). Returns (placas, None) or ([], failure dict)."""
    proc, gcodes = _run_orca(exe, project, plate, outdir, timeout, no_check)
    code = _exit_code(proc.returncode)
    if not gcodes and not no_check and code in RETRY_NO_CHECK:
        avisos.append(f"Snapmaker Orca rechazó el laminado ({code}: {CLI_ERRORS.get(code, 'desconocido')}); "
                      "se reintentó con --no_check. Revisa esa advertencia en la interfaz antes de imprimir.")
        retry, gcodes = _run_orca(exe, project, plate, outdir, timeout, True)
        if gcodes or _exit_code(retry.returncode) != -2:
            proc, code = retry, _exit_code(retry.returncode)
        else:  # CLI 2.4.x has no --no_check (-2): keep the original failure, which says what is wrong
            avisos.append("Esta versión de Snapmaker Orca no acepta --no_check; se informa el error original.")
    if not gcodes and code == CLI_CRASH and (plate or plate_ids):
        placas = _retry_without_tower(cfg, exe, project, plate or plate_ids[0], outdir, timeout, no_check, avisos)
        if placas:
            return placas, None
    if not gcodes:
        return [], _failure(proc, code, outdir)
    return _collect(gcodes, project, avisos), None


def _slice_split(cfg: Config, exe: str, project: Path, plate: int, plate_ids: List[int], outdir: Path, timeout: int,
                 no_check: bool, avisos: List[str]) -> dict:
    """Multi-plate project: one temporary single-plate 3MF per plate (the CLI only slices plate 1 reliably)."""
    if plate and plate not in plate_ids:
        return {"ok": False, "motor": "snapmaker-orca",
                "motivo": f"el proyecto no tiene la placa {plate} (placas: {', '.join(map(str, plate_ids))})",
                "carpeta": str(outdir)}
    targets = [plate] if plate else plate_ids
    work = Path(tempfile.mkdtemp(prefix="quinde_u1_mcp_placas_", dir=cfg.work_dir))
    placas: List[dict] = []
    fallidas: List[dict] = []
    first_error: Optional[dict] = None
    for n in targets:
        src = work / f"placa_{n}.3mf"
        try:
            rep = _single_plate_copy(cfg, project, n, src)
        except Exception as e:
            fallidas.append({"placa": n, "motivo": f"no pude separar la placa: {e}"})
            continue
        avisos.extend(f"Placa {n}: {a}" for a in rep.get("avisos", []))
        sub = work / f"salida_{n}"
        sub.mkdir()
        got, err = _slice_one(cfg, exe, src, 1, sub, timeout, no_check, avisos, [1])
        if err:
            first_error = first_error or err
            fallidas.append({"placa": n, "codigo_salida": err["codigo_salida"], "motivo": err["motivo"]})
            continue
        if len(got) != 1:
            avisos.append(f"Placa {n}: Snapmaker Orca generó {len(got)} G-codes en vez de uno.")
        for info in got:
            final = outdir / f"plate_{n}.gcode"
            shutil.move(info["archivo"], final)
            info["archivo"] = str(final)
            info["placa"] = n
            placas.append(info)
    shutil.rmtree(work, ignore_errors=True)
    if not placas:
        res = dict(first_error) if first_error else {"ok": False, "motor": "snapmaker-orca",
                                                      "motivo": "no se pudo laminar ninguna placa"}
        res.update({"carpeta": str(outdir), "placas_fallidas": fallidas})
        return res
    if not plate and len(placas) != len(plate_ids):
        avisos.append(f"Se pidieron las {len(plate_ids)} placas y salieron {len(placas)} G-codes.")
    res = {"ok": True, "placas": placas}
    if fallidas:
        res["placas_fallidas"] = fallidas
        avisos.append("No se laminaron las placas " + ", ".join(str(f["placa"]) for f in fallidas) + ".")
    return res


# Values Bambu Studio saves that the Snapmaker Orca CLI rejects, with the fix prepare_for_u1 also applies.
CLI_REJECTED = {"wall_filament": ("0", "1"), "sparse_infill_filament": ("0", "1"),
                "solid_infill_filament": ("0", "1"), "tree_support_wall_count": ("-1", "0")}


def _printer_model(project: Path) -> Optional[str]:
    try:
        with zipfile.ZipFile(project) as z:
            return json.loads(z.read("Metadata/project_settings.config")).get("printer_model")
    except (KeyError, ValueError, zipfile.BadZipFile):
        return None


def _fix_cli_rejected_values(cfg: Config, project: Path, avisos: List[str]) -> Path:
    """If the project carries values the CLI rejects, slice a fixed copy (the original is not touched)."""
    try:
        with zipfile.ZipFile(project) as z:
            ps = json.loads(z.read("Metadata/project_settings.config"))
    except (KeyError, ValueError, zipfile.BadZipFile):
        return project
    fixed = {k: (ps[k], new) for k, (bad, new) in CLI_REJECTED.items() if str(ps.get(k)) == bad}
    if not fixed:
        return project
    for k, (_, new) in fixed.items():
        ps[k] = new
    dst = Path(tempfile.mkdtemp(prefix="quinde_u1_mcp_fix_", dir=cfg.work_dir)) / project.name
    with zipfile.ZipFile(project) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for it in zin.infolist():
            data = json.dumps(ps, indent=4).encode("utf-8") if it.filename == "Metadata/project_settings.config" else zin.read(it.filename)
            zout.writestr(it, data)
    avisos.append("Corregí valores que Snapmaker Orca rechaza: "
                  + ", ".join(f"{k} {old} → {new}" for k, (old, new) in fixed.items()) + " (en una copia; el archivo no cambia).")
    return dst


def slice_orca(cfg: Config, project: str | Path, plate: int = 0, outdir: Optional[str | Path] = None,
               timeout: int = 1800, no_check: bool = False) -> dict:
    """Lamina con Snapmaker Orca. ``plate`` 0 = todas. Devuelve los datos de cada placa.

    La CLI es más estricta que la interfaz: ante conflictos de trayectorias o capas vacías se cierra
    sin G-code. En ese caso se reintenta una vez con ``--no_check`` y se informa el motivo.

    En proyectos de varias placas, si se pide una placa distinta de la 1 o todas (0), cada placa se
    separa en un 3MF temporal de una sola placa y se lamina por separado: la CLI solo lamina bien la
    placa 1. Si la CLI se cierra (0xC0000005) en una placa de varios cabezales, se lamina una copia
    sin torre de purga y esa placa queda con ``exacto: false``.
    """
    exe = cfg.orca_exe
    if not exe or not Path(exe).exists():
        raise FileNotFoundError(
            "No encontré snapmaker-orca.exe. Configura [impresora].orca_exe en config.toml.")
    outdir = Path(outdir) if outdir else Path(tempfile.mkdtemp(prefix="quinde_u1_mcp_", dir=cfg.work_dir))
    outdir.mkdir(parents=True, exist_ok=True)
    for g in outdir.glob("plate_*.gcode"):
        g.unlink()
    project = Path(project).resolve()
    t0 = time.time()
    avisos: List[str] = []
    asked_plate = plate
    model = _printer_model(project)
    if model and model != "Snapmaker U1":  # another printer's profile: slice what the U1 would print
        from .prepare import prepare_for_u1

        prepared = Path(tempfile.mkdtemp(prefix="quinde_u1_mcp_auto_", dir=cfg.work_dir)) / f"{project.stem}-U1.3mf"
        rep = prepare_for_u1(project, prepared, cfg, placas=[plate] if plate else None)
        avisos.append(f"El 3MF era para {model}: lo preparé con preparar_para_u1 antes de "
                      f"laminar ({prepared}).")
        avisos.extend(rep.get("avisos", []))
        project, plate = prepared, (1 if plate else 0)
    plate_ids = _project_plates(project)
    if len(plate_ids) > 1 and plate != 1:
        res = _slice_split(cfg, exe, project, plate, plate_ids, outdir, timeout, no_check, avisos)
        if not res["ok"]:
            return res
        placas = res.pop("placas")
    else:
        fixed = _fix_cli_rejected_values(cfg, project, avisos)
        try:
            placas, err = _slice_one(cfg, exe, fixed, plate, outdir, timeout, no_check, avisos, plate_ids)
        finally:
            if fixed != project:  # the fixed copy lives in its own temp folder
                shutil.rmtree(fixed.parent, ignore_errors=True)
        if err:
            if avisos:
                err = {**err, "avisos": [*err.get("avisos", []), *avisos]}
            return err
        res = {}
    if asked_plate and asked_plate != plate:  # a prepared single plate keeps the number that was asked for
        for p in placas:
            p["placa"] = asked_plate
    out = {"ok": True, "motor": "snapmaker-orca", "exacto": all(p.get("exacto", True) for p in placas),
           "segundos_laminado": round(time.time() - t0, 1), "carpeta": str(outdir), "avisos": avisos, "placas": placas}
    out.update({k: v for k, v in res.items() if k != "ok"})
    return out


def breakdown_gcode(path: str | Path, density: float = 1.24, diameter: float = 1.75,
                    until_byte: Optional[int] = None) -> dict:
    """Desglosa el filamento de un G-code por cabezal y tipo de línea: pieza, soportes, torre y purga.

    Suma la extrusión con signo (retracciones incluidas) para que el total coincida con el que reporta el laminador.
    Con ``until_byte`` cuenta solo lo anterior a esa posición del archivo (lo impreso antes de un corte).
    """
    import collections
    import math

    area = math.pi * (diameter / 2) ** 2
    mm = collections.defaultdict(float)
    tool, feat, relative = None, "Otro", True
    e_re = re.compile(r" E(-?[\d.]+)")
    pos = 0
    with open(path, "rb") as fh:
        for raw in fh:
            if until_byte is not None and pos >= until_byte:
                break
            pos += len(raw)
            line = raw.decode("utf-8", "ignore")
            if line[0] == ";":
                if line.startswith("; FEATURE:") or line.startswith(";TYPE:"):
                    feat = line.split(":", 1)[1].strip()
                continue
            s = line.split(";", 1)[0].strip()
            if not s:
                continue
            if s == "M83":
                relative = True
            elif s == "M82":
                relative = False
            elif s[0] == "T" and s[1:2].isdigit():
                tool = int(re.match(r"T(\d+)", s).group(1))
            elif s[:2] in ("G0", "G1", "G2", "G3") and " E" in s and relative and tool is not None:
                m = e_re.search(s)
                if m:
                    mm[(tool, feat)] += float(m.group(1))

    def grams(x: float) -> float:
        return round(x * area * density / 1000.0, 2)

    def group(f: str) -> str:
        fl = f.lower()
        if "prime tower" in fl or "wipe tower" in fl:
            return "torre_purga"
        if "support" in fl:
            return "soportes"
        if fl in ("custom", "otro") or "purge" in fl or "skirt" in fl or "brim" in fl:
            return "purga_falda_borde"
        return "pieza"

    por_grupo = collections.defaultdict(float)
    por_cabezal = collections.defaultdict(lambda: collections.defaultdict(float))
    por_tipo = collections.defaultdict(float)
    for (t, f), v in mm.items():
        por_grupo[group(f)] += v
        por_cabezal[t + 1][group(f)] += v
        por_tipo[f] += v
    total = sum(mm.values())
    desperdicio = total - por_grupo.get("pieza", 0.0)
    return {
        "gramos_total": grams(total),
        "gramos_por_grupo": {k: grams(v) for k, v in sorted(por_grupo.items(), key=lambda x: -x[1])},
        "gramos_por_cabezal": {f"cabezal {h}": {k: grams(v) for k, v in d.items()} for h, d in sorted(por_cabezal.items())},
        "gramos_por_tipo_de_linea": {k: grams(v) for k, v in sorted(por_tipo.items(), key=lambda x: -x[1])},
        "porcentaje_desperdicio": round(100 * desperdicio / total, 1) if total else 0.0,
    }


PRUSA_U1_INI = """bed_shape = 0x0,270x0,270x270,0x270
max_print_height = 270
gcode_flavor = klipper
nozzle_diameter = 0.4
filament_diameter = 1.75
machine_limits_usage = time_estimate_only
machine_max_acceleration_x = 20000
machine_max_acceleration_y = 20000
machine_max_acceleration_extruding = 20000
machine_max_acceleration_travel = 20000
machine_max_feedrate_x = 500
machine_max_feedrate_y = 500
temperature = 220
bed_temperature = 65
max_volumetric_speed = 20
retract_length = 1.5
retract_lift = 0.4
first_layer_height = 0.25
perimeter_generator = arachne
fill_pattern = gyroid
perimeter_speed = 300
external_perimeter_speed = 200
infill_speed = 270
solid_infill_speed = 250
top_solid_infill_speed = 200
support_material_speed = 150
bridge_speed = 50
travel_speed = 500
first_layer_speed = 50
default_acceleration = 10000
external_perimeter_acceleration = 5000
top_solid_infill_acceleration = 2000
travel_acceleration = 10000
first_layer_acceleration = 500
cooling = 1
slowdown_below_layer_time = 4
min_print_speed = 20
support_material_style = organic
support_material_threshold = 30
"""


def estimate_prusa(cfg: Config, stl_paths: List[str], layer_height: float = 0.2, perimeters: int = 2,
                   infill: str = "15%", supports: bool = True, timeout: int = 1800) -> dict:
    """Estimación aproximada (±5 % en piezas de un color) cuando no hay Snapmaker Orca."""
    exe = cfg.prusa_exe or shutil.which("prusa-slicer")
    if not exe:
        raise FileNotFoundError("No hay PrusaSlicer instalado para estimar.")
    work = Path(tempfile.mkdtemp(prefix="quinde_u1_mcp_prusa_", dir=cfg.work_dir))
    ini = work / "u1.ini"
    ini.write_text(PRUSA_U1_INI + f"layer_height = {layer_height}\nperimeters = {perimeters}\nfill_density = {infill}\n"
                   f"support_material = {1 if supports else 0}\n", encoding="utf-8")
    total_s, total_mm, parts = 0, 0.0, []
    for stl in stl_paths:  # la CLI genera un G-code por STL
        out = work / (Path(stl).stem + ".gcode")
        subprocess.run([exe, "--export-gcode", "--load", str(ini), "-o", str(out), stl],
                       capture_output=True, text=True, timeout=timeout)
        info = parse_gcode(out)
        total_s += info.get("segundos", 0)
        mm = sum(info.get("mm_por_filamento", []) or [0])
        total_mm += mm
        parts.append({"pieza": Path(stl).stem, "tiempo": info.get("tiempo"), "mm": round(mm)})
    grams = total_mm * 2.405 / 1000 * 1.24  # PLA 1.75 mm, 1.24 g/cm³
    return {"motor": "prusaslicer", "exacto": False, "segundos": total_s, "tiempo": fmt_duration(total_s),
            "gramos_total": round(grams, 1), "piezas": parts,
            "nota": "Estimación sin cambios de cabezal; lamina en Snapmaker Orca para el valor exacto."}

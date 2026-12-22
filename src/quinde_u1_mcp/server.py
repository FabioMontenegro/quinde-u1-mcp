"""Servidor MCP para preparar, laminar, costear e imprimir modelos en la Snapmaker U1."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from . import __version__
from .catalog import Catalog
from .config import EXAMPLE_CONFIG, config_path, load_config
from .costing import cost_breakdown, grams_by_head_from_slice, materials_from_slice
from .prepare import prepare_for_u1
from .slicer import breakdown_gcode, estimate_prusa, parse_gcode, slice_orca
from .stl_io import write_stl
from .threemf import Project, suggest_color_map

try:  # SDK MCP 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # SDK MCP 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore

INSTRUCTIONS = """Herramientas para producir modelos 3D en una Snapmaker U1 (4 cabezales).
Flujo recomendado: inspeccionar_3mf -> (confirmar colores con el usuario) -> preparar_para_u1 -> laminar
-> costear / comparar_tandas -> catalogo_guardar -> enviar_a_u1.
Reglas: confirma con el usuario antes de iniciar, pausar o cancelar una impresión (son acciones físicas).
Avisa siempre la licencia del modelo: la mayoría de modelos de MakerWorld no permiten vender impresiones,
y los personajes de marcas (Ghibli, Simpsons, etc.) no deben venderse sin permiso."""

mcp = _Server("quinde-u1-mcp", instructions=INSTRUCTIONS)

try:  # SDK MCP 2.x
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # SDK MCP 1.x
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore


class UserValueError(ToolError, ValueError):
    """Error previsto: el SDK lo muestra al modelo y quien llama directo puede seguir capturando ValueError."""


class UserFileError(ToolError, FileNotFoundError):
    """Archivo inexistente, visible para el modelo y capturable como FileNotFoundError."""


class PrinterOfflineError(ToolError, ConnectionError):
    """La impresora no responde."""


def tool(fn):
    """Registra una herramienta y deja que el modelo lea los errores previstos.

    El SDK solo pasa al modelo el texto de un ``ToolError``; cualquier otra excepción llega como
    "Error executing tool". Los errores previstos (archivo inexistente, valor inválido, impresora sin
    conexión) se convierten aquí; un fallo inesperado sigue oculto.
    """
    import functools

    import httpx

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except FileNotFoundError as e:
            raise UserFileError(f"No encontré el archivo: {e.filename or e}") from e
        except httpx.ReadTimeout as e:  # connected, but no answer: the order may have arrived
            raise PrinterOfflineError("La impresora no respondió a tiempo; la orden pudo haber llegado. Revisa el "
                                      "estado (estado_u1) antes de repetirla.") from e
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            cfg = _cfg()
            raise PrinterOfflineError(f"Impresora sin conexión: no responde en {cfg.impresora_ip}:{cfg.moonraker_puerto} "
                                      "(¿está apagada o fuera de la red?).") from e
        except ValueError as e:
            raise UserValueError(str(e)) from e

    return mcp.tool()(wrapper)

_last_slice: Dict[str, dict] = {}


def _cfg():
    return load_config()


def _out_path(src: str, suffix: str) -> Path:
    cfg = _cfg()
    p = Path(src)
    return cfg.work_dir / f"{p.stem}{suffix}.3mf"


_write_stl = write_stl  # binary STL writer


# ------------------------------------------------------------------ herramientas
@tool
def configuracion(crear_ejemplo: bool = False) -> dict:
    """Muestra la configuración activa (cabezales, costos, IP, Snapmaker Orca). `precios_kg` es el precio por
    kilo de cada material: `costear` lo usa antes que el `precio_kg` del cabezal, que queda de respaldo
    para los materiales sin precio. Con crear_ejemplo=True
    escribe un config.toml de ejemplo si no existe."""
    path = config_path()
    if crear_ejemplo and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    cfg = _cfg()
    return {
        "version": __version__,
        "archivo_config": str(path),
        "existe": path.exists(),
        "snapmaker_orca": cfg.orca_exe or "NO ENCONTRADO (laminado exacto no disponible)",
        "prusaslicer": cfg.prusa_exe or "no instalado",
        "impresora": f"{cfg.impresora_ip}:{cfg.moonraker_puerto}" if cfg.impresora_ip else "sin IP configurada",
        "carpeta_trabajo": str(cfg.work_dir),
        "cabezales": [h.__dict__ for h in cfg.cabezales],
        "costos": cfg.costos.__dict__,
        "precios_kg": cfg.precios_kg,
        "notificaciones_telegram": bool(cfg.notificaciones.telegram_token and cfg.notificaciones.telegram_chat_id),
    }


FILAMENT_PARAMETERS = (
    ("perfil", "filament_settings_id"), ("tipo", "filament_type"),
    ("temperatura_primera_capa", "nozzle_temperature_initial_layer"), ("temperatura", "nozzle_temperature"),
    ("cama_primera_capa", "hot_plate_temp_initial_layer"), ("cama", "hot_plate_temp"),
    ("max_volumetrico_mm3_s", "filament_max_volumetric_speed"),
    ("ventilador_min_%", "fan_min_speed"), ("ventilador_max_%", "fan_max_speed"),
)


BED_KEYS = {"Cool Plate": "cool_plate_temp", "Engineering Plate": "eng_plate_temp", "High Temp Plate": "hot_plate_temp",
            "Textured PEI Plate": "textured_plate_temp", "Textured Cool Plate": "textured_cool_plate_temp",
            "Supertack Plate": "supertack_plate_temp"}


def _filament_parameters(settings: dict, n: int) -> List[dict]:
    """Lo que hay que revisar de cada filamento antes de imprimir; None si el 3MF no lo trae.

    La cama es la de la placa elegida en el 3MF (curr_bed_type); sin placa, la PEI lisa."""
    bed = BED_KEYS.get(str(settings.get("curr_bed_type") or ""), "hot_plate_temp")
    keys = {"cama_primera_capa": f"{bed}_initial_layer", "cama": bed}

    def at(key, i):
        v = settings.get(key)
        if isinstance(v, list):
            return v[i] if i < len(v) else (v[0] if v else None)
        return v

    return [{"filamento": i + 1, **{name: at(keys.get(name, key), i) for name, key in FILAMENT_PARAMETERS}}
            for i in range(n)]


@tool
def inspeccionar_3mf(ruta: str) -> dict:
    """Analiza un 3MF: placas, objetos y partes con su filamento, medidas, colores del diseñador,
    pintura multicolor, tiempo original, licencia y un mapa de colores sugerido hacia los cabezales."""
    cfg = _cfg()
    p = Project(ruta)
    fil = p.filaments()
    placas = []
    item_by_obj: Dict[str, list] = {}
    for it in p.items:
        item_by_obj.setdefault(it.objectid, []).append(it.transform)
    for pl in p.plates:
        objs = []
        for oid, inst in pl["instances"]:
            o = p.objects.get(oid)
            if not o:
                continue
            trs = item_by_obj.get(oid, [])
            size = None
            if inst < len(trs):
                v = p.object_world_vertices(oid, trs[inst])
                if len(v):
                    size = [round(float(x), 1) for x in (v.max(0) - v.min(0))]
            objs.append({
                "id": oid, "nombre": o.name, "filamento": o.extruder, "medidas_mm": size,
                "partes": [{"nombre": pt.name, "tipo": pt.subtype, "filamento": pt.extruder} for pt in o.parts],
                "ajustes_objeto": {k: v for k, v in o.metadata.items() if k not in ("name", "extruder")},
            })
        placas.append({"placa": pl["id"], "objetos": objs})
    s = p.settings
    avisos = []
    multi = [pl["placa"] for pl in placas if any(len({pt["filamento"] for pt in o["partes"] if pt["filamento"]}) > 1 for o in pl["objetos"])]
    mono = [pl["placa"] for pl in placas if pl["placa"] not in multi and pl["objetos"]]
    if multi and len(mono) >= 2:
        avisos.append(
            f"El archivo parece traer dos versiones del mismo modelo: multicolor ensamblada (placa {', '.join(map(str, multi))}) "
            f"y por piezas de un color (placas {', '.join(map(str, mono))}). Los totales de tiempo y gramos de MakerWorld "
            "suman ambas versiones e incluyen la purga de una impresora de una sola boquilla; no los uses para costear.")
    return {
        "avisos": avisos,
        "titulo": p.metadata.get("Title"),
        "impresora_original": s.get("printer_model"),
        "licencia": p.license(),
        "filamentos_disenador": fil,
        "parametros_filamento": _filament_parameters(s, len(fil)),
        "pintura_por_archivo": p.paint_states(),
        "mapa_colores_sugerido": suggest_color_map([f["hex"] for f in fil], cfg.cabezales),
        "cabezales_u1": {h.numero: h.color for h in cfg.cabezales},
        "placas": placas,
        "tiempo_original": p.baseline(),
        "proceso_original": {k: s.get(k) for k in ("layer_height", "wall_loops", "sparse_infill_density",
                                                    "enable_support", "support_type", "brim_type")},
    }


@tool
def preparar_para_u1(
    ruta: str,
    salida: Optional[str] = None,
    mapa_colores: Optional[Dict[str, int]] = None,
    placas: Optional[List[int]] = None,
    mover_a_placa: Optional[Dict[str, int]] = None,
    escala: Optional[float] = None,
    copias: Optional[Dict[str, int]] = None,
    ajustes: Optional[Dict[str, str]] = None,
    ajustes_objeto: Optional[Dict[str, Dict[str, str]]] = None,
    conservar_posiciones: Optional[bool] = None,
) -> dict:
    """Convierte un 3MF a un proyecto de Snapmaker U1.

    - mapa_colores: {"filamento del diseñador": cabezal}, p. ej. {"1": 4, "3": 3, "4": 1}. Si se omite,
      se sugiere por cercanía de color. Reasigna objetos, partes y pintura.
    - placas: placas del original a conservar (p. ej. [1] para quedarse con la versión multicolor).
    - mover_a_placa: {"nombre de objeto": placa} para separar piezas (p. ej. {"Patas": 2}). Las placas
      conservadas se renumeran 1..n (placas=[3, 5, 7] queda 1, 2, 3) y mover_a_placa usa esa numeración
      nueva; cada placa del reporte trae su placa_original.
    - escala: factor uniforme (0.9 = 90 %), aplicado a todas las piezas para que sigan encajando. Si el
      archivo trae altura de capa variable, se quita (era para el tamaño original) y se avisa.
    - copias: {"nombre de objeto": n} para imprimir n unidades en la misma placa.
    - ajustes: ajustes de proceso de Orca (p. ej. {"layer_height": "0.2", "wall_loops": "3"}).
    - ajustes_objeto: {"nombre": {"wall_loops": "3", "flush_into_infill": "1"}}.
    - conservar_posiciones: deja las piezas donde están en su placa si todo cabe (sirve para piezas
      anidadas). Por defecto sí en 3MF de la U1 y no en los demás; con escala, copias o mover_a_placa
      siempre se acomodan de nuevo. En un 3MF de otra impresora que declara su cama (printable_area), las
      posiciones se leen con esa cama y se centran en la de la U1.
    Acomoda las piezas en la cama de 270 × 270, pone la torre de purga a 25 mm o más y aplica
    las reglas aprendidas (costura trasera, soportes con interfaz, filamentos por característica en 1).
    La primera capa queda en 0,25 mm, salvo que alguna pieza mida menos de 10 mm de alto o haya cambios de
    filamento por altura: entonces se conserva la del archivo. Si se cambia la del archivo, se avisa."""
    cfg = _cfg()
    out = Path(salida) if salida else _out_path(ruta, "-U1")
    cmap = {int(k): int(v) for k, v in mapa_colores.items()} if mapa_colores else None
    return prepare_for_u1(ruta, out, cfg, color_map=cmap, placas=placas, mover_a_placa=mover_a_placa,
                          escala=escala, copias=copias, ajustes=ajustes, ajustes_objeto=ajustes_objeto,
                          conservar_posiciones=conservar_posiciones)


@tool
def laminar(ruta: str, placa: int = 0) -> dict:
    """Lamina un 3MF con Snapmaker Orca (tiempo y gramos exactos por placa y cabezal, cambios de cabezal).
    placa=0 lamina todas. Si Snapmaker Orca no está, estima con PrusaSlicer (sin cambios de cabezal).
    Un 3MF de otra impresora (p. ej. Bambu Lab P1S) se prepara antes con preparar_para_u1 y se avisa.

    En proyectos de varias placas, con placa=0 o una placa distinta de la 1, separa cada placa en un 3MF
    temporal y la lamina por separado; `placas[]` conserva los números de placa originales y
    `placas_fallidas` lista las que no salieron. Si la CLI se cierra (0xC0000005) en una placa de varios
    cabezales, la lamina sin torre de purga: esa placa trae `exacto: false` y
    `motivo: "estimación sin torre de purga"`, y el resultado general `exacto: false`."""
    cfg = _cfg()
    try:
        res = slice_orca(cfg, ruta, plate=placa)
        if not res.get("ok", True):
            return res
    except FileNotFoundError:
        p = Project(ruta)
        work = cfg.work_dir / (Path(ruta).stem + "_stl")
        work.mkdir(parents=True, exist_ok=True)
        stls = []
        counts: Dict[str, int] = {}
        for it in p.items:
            for part, v, f in p.model_parts(it.objectid):
                if part is not None and part.subtype != "normal_part":
                    continue
                vw = (it.transform @ np.c_[v, np.ones(len(v))].T).T[:, :3]
                n = counts.get(it.objectid, 0)
                counts[it.objectid] = n + 1
                fp = work / f"obj{it.objectid}_{n}.stl"
                _write_stl(fp, vw, f)
                stls.append(str(fp))
        s = p.settings
        res = estimate_prusa(cfg, stls, layer_height=float(s.get("layer_height", 0.2)),
                             perimeters=int(s.get("wall_loops", 2)), infill=str(s.get("sparse_infill_density", "15%")),
                             supports=str(s.get("enable_support", "0")) == "1")
    _last_slice[str(Path(ruta).resolve())] = res
    return res


@tool
def desglose_gcode(ruta_gcode: str) -> dict:
    """Desglosa el filamento de un G-code por cabezal en pieza, soportes, torre de purga y purga/borde,
    con el porcentaje de desperdicio. Sirve para comparar con lo que pesa la pieza en la báscula."""
    info = parse_gcode(ruta_gcode)
    d = breakdown_gcode(ruta_gcode)
    d["tiempo_estimado"] = info.get("tiempo")
    d["segundos_estimados"] = info.get("segundos")
    d["cambios_de_cabezal"] = info.get("cambios_de_cabezal")
    d["gramos_reportados_por_laminador"] = info.get("gramos_total")
    return d


@tool
def costear(ruta_gcode: Optional[str] = None, segundos: Optional[float] = None,
            gramos_por_cabezal: Optional[Dict[str, float]] = None, unidades: int = 1,
            mano_obra_extra: float = 0.0, multiplicador: Optional[float] = None) -> dict:
    """Costo de la tanda y por unidad, con precio sugerido. Usa un G-code laminado (ruta_gcode) o
    datos manuales (segundos + gramos_por_cabezal {"4": 120.5, "1": 12}). 'unidades' = piezas de la tanda."""
    cfg = _cfg()
    materiales = None
    if ruta_gcode:
        info = parse_gcode(ruta_gcode)
        segundos = info.get("segundos", 0)
        gpc = grams_by_head_from_slice(info)
        materiales = materials_from_slice(info)
    else:
        gpc = {int(k): float(v) for k, v in (gramos_por_cabezal or {}).items()}
    if not segundos:
        raise ValueError("Falta el tiempo (segundos) o un G-code válido.")
    return cost_breakdown(cfg, float(segundos), gpc, unidades=unidades, mano_obra_extra=mano_obra_extra,
                          multiplicador=multiplicador, materiales=materiales)


@tool
def comparar_tandas(ruta: str, objeto: str, cantidades: List[int] = [1, 2, 4],
                    mapa_colores: Optional[Dict[str, int]] = None, escala: Optional[float] = None) -> dict:
    """Prepara y lamina el mismo modelo con distintas cantidades por tanda y compara horas y costo
    por unidad (requiere Snapmaker Orca para valores exactos)."""
    cfg = _cfg()
    filas = []
    for n in cantidades:
        out = _out_path(ruta, f"-U1-x{n}")
        rep = prepare_for_u1(ruta, out, cfg, color_map={int(k): int(v) for k, v in (mapa_colores or {}).items()} or None,
                             escala=escala, copias={objeto: n})
        if any("no caben" in a for a in rep["avisos"]):
            filas.append({"unidades": n, "error": "no caben en la cama"})
            continue
        sl = slice_orca(cfg, out, plate=1)
        if not sl.get("ok", True):
            filas.append({"unidades": n, "error": sl.get("motivo"), "salida": sl.get("salida")})
            continue
        pl = sl["placas"][0]
        c = cost_breakdown(cfg, pl["segundos"], grams_by_head_from_slice(pl), unidades=n,
                           materiales=materials_from_slice(pl))
        fila = {"unidades": n, "tiempo_tanda": pl.get("tiempo"), "horas_por_unidad": c["horas_por_unidad"],
                "gramos_tanda": pl.get("gramos_total"), "cambios_cabezal": pl.get("cambios_de_cabezal"),
                "costo_por_unidad": c["costo_por_unidad"], "precio_sugerido": c["precio_sugerido"],
                "archivo": str(out), "gcode": pl["archivo"]}
        if pl.get("exacto") is False:  # sliced again without the prime tower: the cost is an estimate
            fila.update(exacto=False, motivo=pl.get("motivo"))
        filas.append(fila)
    return {"moneda": cfg.costos.moneda, "comparacion": filas}


@tool
def estado_u1() -> dict:
    """Estado actual de la U1: imprimiendo/en espera, archivo, progreso, tiempo y cama."""
    from .moonraker import Printer

    return Printer(_cfg()).status()


@tool
def archivos_u1(detalle: Optional[str] = None) -> list | dict:
    """Lista los últimos G-code guardados en la U1. Con detalle="archivo.gcode" devuelve sus metadatos
    (tiempo estimado, gramos por cabezal, laminador, altura)."""
    from .moonraker import Printer

    pr = Printer(_cfg())
    return pr.metadata(detalle) if detalle else pr.list_files()


@tool
def historial_u1(limite: int = 20) -> list:
    """Historial de impresiones de la U1 con la duración REAL, el tiempo estimado y su desvío, y el filamento
    usado según la impresora. Úsalo para costear con el tiempo real (costear con segundos=segundos_reales)."""
    from .moonraker import Printer

    return Printer(_cfg()).history(limite)


HISTORY_ALL = 10000  # enough for the whole Moonraker history


@tool
def resumen_u1(archivo: Optional[str] = None, desde: Optional[str | float] = None, hasta: Optional[str | float] = None,
               estado: Optional[str] = None) -> dict:
    """Totales del historial de impresiones de la U1, ya calculados (solo lectura). Úsala para totales, sumas
    o promedios del historial en vez de sumar historial_u1: cuántas impresiones, cuántas horas, cuánto filamento.
    archivo: texto que contiene el nombre, sin distinguir mayúsculas ("barco" junta barcos.gcode y barco-solo.gcode).
    desde / hasta: fecha ISO (2026-12-01; "hasta" incluye ese día) o epoch. estado: p. ej. "completed".
    Devuelve impresiones por estado, horas imprimiendo, horas reales, metros de filamento según la impresora,
    gramos según el G-code, por_archivo (los 12 con más horas; el resto suma en "otros") y la primera y última
    fecha. Horas con 1 decimal. Si hay una impresión en curso, suma su tiempo actual y lo indica."""
    from .history import summarize_history
    from .moonraker import Printer

    pr = Printer(_cfg())
    jobs = pr.history(HISTORY_ALL)
    in_progress = any(j.get("estado") == "in_progress" for j in jobs)
    current = pr.status().get("tiempo_imprimiendo_s") if in_progress else None
    return summarize_history(jobs, archivo=archivo, desde=desde, hasta=hasta, estado=estado,
                             tiempo_en_curso_s=current)


LOGS = {"klippy": "klippylogs/klippy.log", "klippy.1": "klippylogs/klippy.log.1", "moonraker": "moonraker.log"}


@tool
def logs_u1(archivo: str = "klippy", lineas: int = 150, buscar: Optional[str] = None,
            solo_errores: bool = False) -> dict:
    """Lee el final de un log de la U1 (solo lectura). archivo: 'klippy' (actual), 'klippy.1' (anterior, se rota
    al reiniciar) o 'moonraker'. buscar filtra por texto; solo_errores deja errores, fallos y excepciones.
    Las horas del log están en UTC."""
    from .moonraker import Printer
    from .recovery import filter_log

    if archivo not in LOGS:
        raise ValueError(f"archivo debe ser uno de {sorted(LOGS)}")
    text = Printer(_cfg()).read_log(LOGS[archivo])
    return {"archivo": LOGS[archivo], "lineas": filter_log(text, max(1, min(lineas, 500)), buscar, solo_errores)}


@tool
def donde_se_detuvo(archivo: Optional[str] = None) -> dict:
    """Tras una impresión que se detuvo (pausa del firmware por un error, cancelada, o corte de luz con
    recuperación): busca en los logs dónde quedó (archivo, línea, capa, altura Z, cabezal), cuánto filamento se
    usó y cuánto falta, la causa y si el firmware todavía puede reanudarla. Descarga el G-code a la carpeta de
    trabajo. Sin ``archivo`` mira la última impresión; con ``archivo`` (nombre del G-code en la U1) busca la
    última vez que ese archivo se detuvo. Solo lectura en la impresora."""
    import httpx

    from .moonraker import Printer
    from .recovery import locate_offset, parse_power_loss, parse_print_exit, same_file

    cfg = _cfg()
    pr = Printer(cfg)
    pl = None
    for path in (LOGS["klippy"], LOGS["klippy.1"]):
        try:
            text = pr.read_log(path)
        except httpx.HTTPError:
            continue
        found = [e for e in (parse_power_loss(text), parse_print_exit(text, archivo)) if e and e.get("byte")
                 and (not archivo or same_file(e.get("archivo"), archivo))]
        if found:
            pl = max(found, key=lambda e: e["hora_utc"])  # the most recent event in this log
            pl["log"] = path
            break
    if not pl:
        if archivo:
            return {"ok": False, "mensaje": f"No encontré en los logs recientes una impresión de {archivo} que se "
                                            "haya detenido."}
        return {"ok": False, "mensaje": "No encontré una impresión detenida ni una recuperación por corte en los "
                                        "logs recientes."}
    if pl["evento"] == "impresion_terminada":
        return {"ok": False, "archivo": pl["archivo"], "hora_utc": pl["hora_utc"],
                "mensaje": f"La última impresión ({pl['archivo']}) terminó bien. Si buscas otra que se detuvo, "
                           "pásame su nombre en archivo."}
    if not pl["archivo"]:
        return {"ok": False, "hora_utc": pl["hora_utc"],
                "mensaje": "El log no dice qué archivo se estaba imprimiendo; pásame su nombre en archivo."}
    local = pr.download_gcode(pl["archivo"], cfg.work_dir / "recuperacion" / pl["archivo"])
    loc = locate_offset(local, pl["byte"])
    if loc["avance_%"] >= 99.9:
        return {"ok": False, "archivo": pl["archivo"], "mensaje": "La última impresión registrada llegó al final."}
    done = breakdown_gcode(local, until_byte=pl["byte"])["gramos_total"]
    total = breakdown_gcode(local)["gramos_total"]
    try:
        q = pr._get("/printer/objects/query", virtual_sdcard="pl_env_valid")
        firmware = bool(q.get("status", {}).get("virtual_sdcard", {}).get("pl_env_valid"))
    except httpx.HTTPError:
        firmware = None
    return {
        "ok": True, "evento": pl["evento"], "archivo": pl["archivo"], "gcode_local": str(local), "log": pl["log"],
        "hora_utc": pl["hora_utc"], "linea": loc["linea"], "linea_texto": loc["linea_texto"],
        "capa": loc["capa"], "capas_totales": loc["capas_totales"], "z_mm": loc["z"],
        "herramienta_activa": loc["herramienta_activa"], "avance_%": loc["avance_%"],
        "gramos_impresos": round(done, 2), "gramos_restantes": round(total - done, 2),
        "fallo": pl["fallo"], "recuperacion_del_firmware_disponible": firmware,
        "siguiente_paso": {
            "generar_parte_superior": {"ruta_gcode": str(local), "desde_capa": loc["capa"]},
            "nota": "Si el firmware todavía la ofrece, reanuda desde la pantalla. Si no, imprime la parte que falta "
                    "aparte con generar_parte_superior y pégala.",
        },
    }


@tool
def generar_parte_superior(ruta_gcode: str, desde_capa: int, subir: bool = False,
                           excluir_objetos: Optional[List[str]] = None, temperatura: Optional[int] = None,
                           velocidad_pct: Optional[int] = None, max_volumetrico: Optional[float] = None) -> dict:
    """Genera un G-code con las capas desde_capa.. de un G-code de Orca, bajadas a la cama, para imprimir aparte
    la parte que faltó tras un corte y pegarla. Conserva el inicio original (la cama debe estar vacía), baja
    la torre de purga aparte para que también empiece en la cama y hace suave la nueva primera capa. Antes de
    escribir comprueba la altura de cada extrusión; si la torre no se puede ubicar con seguridad, no genera el
    archivo y dice por qué (un archivo anterior con el mismo nombre no se toca: no lo uses). Muestra siempre los
    avisos. subir=True lo sube a la U1 sin iniciarlo.
    - excluir_objetos: nombres de objetos del G-code que no se imprimen (p. ej. la mitad que ya salió bien).
    - temperatura: °C desde la segunda capa nueva (el cabezal activo y cada cabezal cuando el G-code lo calienta).
    - velocidad_pct: velocidad (M220) desde la segunda capa nueva; la primera va al 50 %. Si una torre que se bajó
      empieza después, su primera capa va más lenta, nunca por encima de este valor.
    - max_volumetrico: tope de mm³/s; baja la velocidad lo necesario según el pico del G-code."""
    from . import recovery

    cfg = _cfg()
    src = Path(ruta_gcode)
    dst = cfg.work_dir / f"{src.stem}_desde_capa{desde_capa}.gcode"
    res = recovery.top_part(src, dst, desde_capa, excluir_objetos=excluir_objetos, temperatura=temperatura,
                            velocidad_pct=velocidad_pct, max_volumetrico=max_volumetrico)
    avisos = res.setdefault("avisos", [])
    if temperatura is not None and not res.get("cabezales_temperatura"):
        avisos.append("La parte tiene una sola capa: no apliqué la temperatura ni la velocidad pedidas.")
    info = parse_gcode(dst)
    res.update({"ok": True, "tiempo_estimado": info.get("tiempo"), "gramos": info.get("gramos_total"),
                "cabezales_usados": info.get("cabezales_usados"), "lijar_base_a_mm": res["desplazamiento_mm"],
                "pasos": ["Retira la parte ya impresa y limpia la cama: el inicio escanea y mide la cama entera.",
                          f"Lija la cara superior de la parte impresa hasta {res['desplazamiento_mm']} mm.",
                          "Revisa el archivo en la vista previa: la pieza y la torre de purga deben empezar en la cama.",
                          "Imprime este archivo, mira la primera capa y luego pega ambas partes."]})
    if subir:
        from .moonraker import Printer

        res["subido"] = Printer(cfg).upload(dst)
    return res


PRINT_OPTIONS = {
    "nivelar_cama": {"pregunta": "¿Nivelar la cama antes de imprimir?", "sugerido": True},
    "calibrar_flujo": {"pregunta": "¿Calibrar el flujo? (recomendado con un filamento nuevo)", "sugerido": False},
    "timelapse": {"pregunta": "¿Grabar timelapse?", "sugerido": True},
}


ESPERA_CAPA_MAX_S = 60  # a tool call that blocks for minutes looks hung to the client


@tool
def ajustar_impresion(cabezal: Optional[int] = None, temperatura: Optional[int] = None,
                      velocidad_pct: Optional[int] = None, flujo_pct: Optional[int] = None, esperar_capa: int = 2,
                      confirmado: bool = False, espera_max_s: int = 30) -> dict:
    """Ajusta la impresión en curso: temperatura de un cabezal (necesita cabezal), velocidad (M220) y flujo
    (M221, afecta al cabezal activo). Espera a que la impresión llegue a esperar_capa (por defecto la 2, para no
    tocar la primera capa) como mucho espera_max_s segundos (30 por defecto, tope 60); si aún no llega, no envía
    nada y responde ok=False con un mensaje para volver a pedirlo más tarde. Es una acción física: pregúntale
    antes al usuario y llama con confirmado=True."""
    from .moonraker import Printer

    if not confirmado:
        return {"ok": False, "mensaje": "Esto cambia una impresión en curso: confírmalo con el usuario y vuelve a "
                                        "llamar con confirmado=True."}
    try:
        res = Printer(_cfg()).adjust_print(cabezal=cabezal, temperatura=temperatura, velocidad_pct=velocidad_pct,
                                           flujo_pct=flujo_pct, esperar_capa=esperar_capa,
                                           timeout_s=max(0, min(espera_max_s, ESPERA_CAPA_MAX_S)))
    except TimeoutError as e:  # the layer has not come yet: nothing was sent, ask again later
        return {"ok": False, "mensaje": f"La impresión todavía no llega a la capa {esperar_capa}; vuelve a pedirlo "
                                        f"en unos minutos. ({e})"}
    except RuntimeError as e:  # nothing printing: nothing was sent
        raise UserValueError(str(e)) from e
    return {"ok": True, **res}


@tool
def filamento_u1() -> list:
    """Filamento cargado en cada cabezal de la U1 (material, subtipo, marca, color), según su pantalla."""
    from .moonraker import Printer

    return Printer(_cfg()).loaded_filament()


@tool
def deteccion_extrusion_u1(activar: bool = True, sensibilidad: Optional[str] = None) -> dict:
    """Enciende (activar=True) o apaga la detección de fallo de extrusión de la U1: pausa si el filamento se enreda
    o deja de avanzar. sensibilidad: low, medium o high (si se omite, se conserva la actual). Queda guardado en la
    impresora y funciona también con una impresión en curso. Devuelve el estado que quedó en la U1."""
    from .moonraker import ENTANGLE_SENSITIVITIES, Printer

    if sensibilidad is not None and sensibilidad not in ENTANGLE_SENSITIVITIES:
        raise UserValueError(f"Sensibilidad '{sensibilidad}' no válida: usa low, medium o high.")
    return {"ok": True, **Printer(_cfg()).set_extrusion_detection(activar, sensibilidad)}


@tool
def revisar_antes_de_imprimir(ruta_gcode: str, mapa_cabezales: Optional[Dict[str, int]] = None) -> dict:
    """Compara los filamentos que usa un G-code con lo cargado en la U1. Bloquea si un cabezal usado está vacío
    o el material no coincide, y avisa si el color es otro. mapa_cabezales={"1": 3} imprime el filamento 1
    del G-code con el cabezal 3, sin volver a laminar."""
    from .moonraker import Printer
    from .preflight import check_loaded

    return check_loaded(parse_gcode(ruta_gcode), Printer(_cfg()).loaded_filament(), mapa_cabezales)


@tool
def enviar_a_u1(ruta_gcode: str, iniciar: bool = False, confirmado: bool = False, nombre: Optional[str] = None,
                mapa_cabezales: Optional[Dict[str, int]] = None, nivelar_cama: Optional[bool] = None,
                calibrar_flujo: Optional[bool] = None, timelapse: Optional[bool] = None,
                apagar_luz: bool = True) -> dict:
    """Sube un G-code a la U1. Con iniciar=True también arranca la impresión, pero SOLO si confirmado=True.
    Antes de iniciar, pregúntale al usuario en un solo mensaje: confirmar la impresión (cama limpia, puerta) y las
    casillas de la ventana de envío de Snapmaker Orca: nivelar_cama (sugerido sí), calibrar_flujo (sugerido no;
    sí con un filamento nuevo) y timelapse (sugerido sí). Si falta alguna, la herramienta no imprime y devuelve
    las preguntas. Al iniciar revisa el filamento cargado (no arranca si un cabezal usado está vacío o el material
    no coincide) y aplica mapa_cabezales ({"1": 3} = filamento 1 del G-code en el cabezal 3).
    apagar_luz (por defecto sí) apaga la luz de la cámara cuando la impresión termina."""
    from .moonraker import Printer
    from .preflight import check_loaded, setup_script

    if iniciar and not confirmado:
        return {"ok": False, "mensaje": "Para iniciar la impresión necesito confirmado=True, después de preguntar al usuario."}
    pr = Printer(_cfg())
    if not iniciar:
        return {"ok": True, "subido": pr.upload(ruta_gcode, name=nombre), "iniciada": False}
    state = pr.status().get("estado")
    if state in ("printing", "paused"):
        return {"ok": False, "iniciada": False, "mensaje": f"La U1 está en '{state}'; espera a que termine para iniciar otra."}
    info = parse_gcode(ruta_gcode)
    check = check_loaded(info, pr.loaded_filament(), mapa_cabezales)
    if not check["ok"]:
        return {"ok": False, "iniciada": False, "mensaje": "No inicié la impresión: revisa el filamento cargado.", **check}
    chosen = {"nivelar_cama": nivelar_cama, "calibrar_flujo": calibrar_flujo, "timelapse": timelapse}
    missing = [PRINT_OPTIONS[k] | {"opcion": k} for k, v in chosen.items() if v is None]
    if missing:
        return {"ok": False, "iniciada": False, "avisos": check["avisos"], "preguntar_al_usuario": missing,
                "mensaje": "Antes de iniciar, pregúntale al usuario estas opciones (como la ventana de envío de "
                           "Snapmaker Orca) y vuelve a llamar con sus respuestas."}
    script = setup_script(info.get("cabezales_usados") or [], mapa_cabezales, nivelar_cama, calibrar_flujo, timelapse,
                          apagar_luz)
    subido = pr.upload(ruta_gcode, name=nombre)
    name = (subido.get("item") or {}).get("path") or nombre or Path(ruta_gcode).name
    pr.prepare_print(script)
    pr.start(name)
    return {"ok": True, "subido": subido, "iniciada": True, "preparacion": script.splitlines(),
            "avisos": check["avisos"], "asignacion": check["asignacion"]}


@tool
def control_impresion(accion: str, confirmado: bool = False) -> dict:
    """Pausa, reanuda o cancela la impresión actual. accion: 'pausar' | 'reanudar' | 'cancelar'.
    Requiere confirmado=True tras preguntar al usuario."""
    from .moonraker import Printer

    if not confirmado:
        return {"ok": False, "mensaje": "Confirma con el usuario y vuelve a llamar con confirmado=True."}
    pr = Printer(_cfg())
    fn = {"pausar": pr.pause, "reanudar": pr.resume, "cancelar": pr.cancel}.get(accion)
    if not fn:
        raise ValueError("accion debe ser pausar, reanudar o cancelar")
    return {"ok": True, "resultado": fn()}


def _catalog() -> Catalog:
    return Catalog(_cfg().work_dir / "catalogo.sqlite")


@tool
def catalogo_guardar(nombre: str, archivo_3mf: Optional[str] = None, url_origen: Optional[str] = None,
                     licencia: Optional[str] = None, permite_venta: Optional[bool] = None,
                     colores: Optional[Dict[str, str]] = None, escala: Optional[float] = None,
                     unidades_por_tanda: Optional[int] = None, segundos_tanda: Optional[int] = None,
                     gramos_tanda: Optional[float] = None, cambios_cabezal: Optional[int] = None,
                     costo_por_unidad: Optional[float] = None, precio_sugerido: Optional[float] = None,
                     precio_venta: Optional[float] = None, notas: Optional[str] = None) -> dict:
    """Guarda o actualiza un producto en el catálogo (por nombre)."""
    cfg = _cfg()
    return _catalog().save(nombre, archivo_3mf=archivo_3mf, url_origen=url_origen, licencia=licencia,
                           permite_venta=None if permite_venta is None else int(permite_venta), colores=colores,
                           escala=escala, unidades_por_tanda=unidades_por_tanda, segundos_tanda=segundos_tanda,
                           gramos_tanda=gramos_tanda, cambios_cabezal=cambios_cabezal,
                           costo_por_unidad=costo_por_unidad, precio_sugerido=precio_sugerido,
                           precio_venta=precio_venta, moneda=cfg.costos.moneda, notas=notas)


@tool
def catalogo_listar(buscar: Optional[str] = None) -> list:
    """Lista los productos del catálogo (opcionalmente filtrando por texto)."""
    return _catalog().list(buscar)


@tool
def catalogo_borrar(id: int) -> dict:
    """Borra un producto del catálogo por id."""
    return {"borrado": _catalog().delete(id)}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

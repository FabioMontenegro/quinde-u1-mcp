"""Comunicación con la U1 por Moonraker (API HTTP de Klipper) en la red local."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

import httpx

from .config import Config

ENTANGLE_SENSITIVITIES = ("low", "medium", "high")  # the firmware accepts exactly these

def _num(v: float) -> str:
    """G-code number: 245.0 -> '245', 92.5 -> '92.5'."""
    return str(int(v)) if float(v).is_integer() else str(v)


class Printer:
    def __init__(self, cfg: Config, timeout: float = 30.0):
        if not cfg.impresora_ip:
            raise ValueError("Configura [impresora].ip en config.toml con la IP de la U1.")
        self.base = f"http://{cfg.impresora_ip}:{cfg.moonraker_puerto}"
        headers = {"X-Api-Key": cfg.moonraker_api_key} if cfg.moonraker_api_key else {}
        self.client = httpx.Client(base_url=self.base, timeout=timeout, headers=headers)

    def _get(self, path: str, **params):
        r = self.client.get(path, params=params)
        r.raise_for_status()
        return r.json().get("result", r.json())

    def _post(self, path: str, **params):
        r = self.client.post(path, params=params)
        r.raise_for_status()
        return r.json().get("result", r.json())

    def status(self) -> dict:
        q = self._get("/printer/objects/query", print_stats="", virtual_sdcard="progress", heater_bed="temperature,target",
                      display_status="progress,message")
        st = q.get("status", {})
        ps = st.get("print_stats", {})
        return {
            "estado": ps.get("state"),  # standby | printing | paused | complete | error | cancelled
            "archivo": ps.get("filename"),
            "progreso_%": round(100 * (st.get("virtual_sdcard", {}).get("progress") or 0), 1),
            "tiempo_imprimiendo_s": int(ps.get("print_duration") or 0),
            "filamento_usado_mm": round(ps.get("filament_used") or 0),
            "cama": st.get("heater_bed"),
            "mensaje": (st.get("display_status") or {}).get("message") or ps.get("message"),
        }

    def list_files(self) -> list:
        res = self._get("/server/files/list", root="gcodes")
        return sorted(({"archivo": f["path"], "tamano_kb": round(f.get("size", 0) / 1024), "modificado": f.get("modified")}
                       for f in res), key=lambda x: -(x["modificado"] or 0))[:30]

    def metadata(self, filename: str) -> dict:
        m = self._get("/server/files/metadata", filename=filename)
        m.pop("thumbnails", None)
        keep = ("filename", "size", "modified", "slicer", "slicer_version", "estimated_time", "layer_height",
                "object_height", "layer_count", "filament_weight_total", "filament_weight", "filament_total",
                "filament_type", "filament_colour", "nozzle_temp")
        return {k: m.get(k) for k in keep if k in m}

    def history(self, limit: int = 20) -> list:
        """Trabajos recientes con su duración REAL y el filamento consumido (historial de Moonraker)."""
        res = self._get("/server/history/list", limit=limit, order="desc")
        out = []
        for j in res.get("jobs", []):
            md = j.get("metadata") or {}
            total = j.get("total_duration") or 0
            # Interrupted jobs (e.g. a power loss) keep a near-zero duration: a deviation would be meaningless.
            measured = j.get("status") == "completed" and total >= 60
            out.append({
                "id": j.get("job_id"), "archivo": j.get("filename"), "estado": j.get("status"),
                "inicio": j.get("start_time"), "fin": j.get("end_time"),
                "segundos_reales": int(total), "segundos_imprimiendo": int(j.get("print_duration") or 0),
                "segundos_estimados": md.get("estimated_time"),
                "desvio_estimado_%": round(100 * (md["estimated_time"] - total) / total, 1) if measured and md.get("estimated_time") else None,
                "filamento_mm_real": round(j.get("filament_used") or 0, 1),
                "filamento_mm_gcode": md.get("filament_total"),
                "gramos_gcode": md.get("filament_weight_total"),
                "gramos_por_cabezal_gcode": md.get("filament_weight"),
            })
        return out

    def upload(self, gcode: str | Path, name: Optional[str] = None, start: bool = False) -> dict:
        path = Path(gcode)
        name = name or path.name
        with path.open("rb") as fh:
            r = self.client.post("/server/files/upload", files={"file": (name, fh, "application/octet-stream")},
                                 data={"root": "gcodes", "print": "true" if start else "false"}, timeout=600)
        r.raise_for_status()
        return r.json().get("result", r.json())

    def read_log(self, path: str) -> str:
        """Texto de un log de la U1 (raíz ``logs``), p. ej. ``klippylogs/klippy.log`` o ``moonraker.log``."""
        r = self.client.get(f"/server/files/logs/{path}", timeout=60)
        r.raise_for_status()
        return r.text

    def camera_files(self) -> list:
        """Archivos de la cámara de la U1 (timelapses: .mp4, _cover.jpg y miniatura .jpg)."""
        return self._get("/server/files/list", root="camera")

    def download(self, root: str, path: str) -> bytes:
        r = self.client.get(f"/server/files/{root}/{path}", timeout=60)
        r.raise_for_status()
        return r.content

    def download_gcode(self, filename: str, dest: str | Path) -> Path:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.client.stream("GET", f"/server/files/gcodes/{filename}", timeout=600) as r:
            r.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in r.iter_bytes():
                    fh.write(chunk)
        return dest

    def print_safety(self) -> dict:
        """Lo que la U1 sabe de fallos de filamento (solo lectura).

        - ``deteccion_extrusion``: si el firmware compara el avance del extrusor con la rueda del alimentador
          (``print_task_config.filament_entangle_detect``) y pausa cuando el filamento no avanza.
        - ``excepciones``: las del firmware (p. ej. código 38 "detect filament tangled!").
        - ``cabezales_sin_filamento``: cabezales usados por la impresión cuyo sensor de presencia está vacío.
        """
        sensors = [f"filament_motion_sensor e{i}_filament" for i in range(4)]
        q = self._get("/printer/objects/query", print_task_config="", exception_manager="exceptions",
                      **{s: "filament_detected" for s in sensors})
        st = q.get("status", {})
        ptc = st.get("print_task_config", {})
        used = ptc.get("extruders_used") or [True] * 4
        empty = [i + 1 for i, s in enumerate(sensors)
                 if i < len(used) and used[i] and st.get(s, {}).get("filament_detected") is False]
        return {"deteccion_extrusion": ptc.get("filament_entangle_detect"),
                "sensibilidad": ptc.get("filament_entangle_sen"),
                "excepciones": list(st.get("exception_manager", {}).get("exceptions") or []),
                "cabezales_sin_filamento": empty}

    def set_extrusion_detection(self, activar: bool, sensibilidad: Optional[str] = None) -> dict:
        """Enciende o apaga la detección de fallo de extrusión (filamento enredado o que no avanza).

        Usa el mismo comando que la pantalla: ``SET_PRINT_PREFERENCES FILAMENT_ENTANGLE_DETECT`` y
        ``FILAMENT_ENTANGLE_SEN`` (klippy/extras/print_task_config.py del firmware de Snapmaker). El firmware lo
        guarda en su configuración y lo acepta también con una impresión en curso. Devuelve lo que quedó.
        """
        if sensibilidad is not None and sensibilidad not in ENTANGLE_SENSITIVITIES:
            raise ValueError(f"Sensibilidad '{sensibilidad}' no válida: usa low, medium o high.")
        script = f"SET_PRINT_PREFERENCES FILAMENT_ENTANGLE_DETECT={int(bool(activar))}"
        if sensibilidad is not None:
            script += f" FILAMENT_ENTANGLE_SEN={sensibilidad}"
        self._post("/printer/gcode/script", script=script)
        s = self.print_safety()
        return {"deteccion_extrusion": s["deteccion_extrusion"], "sensibilidad": s["sensibilidad"], "comando": script}

    def loaded_filament(self) -> list:
        """Filamento cargado en cada cabezal según la pantalla de la U1 (print_task_config)."""
        q = self._get("/printer/objects/query", print_task_config="")
        ptc = q.get("status", {}).get("print_task_config", {})

        def at(key, i):
            v = ptc.get(key) or []
            return v[i] if i < len(v) else None

        heads = []
        for i in range(4):
            loaded = bool(at("filament_exist", i))
            rgba = at("filament_color_rgba", i) or ""
            heads.append({"cabezal": i + 1, "cargado": loaded, "tipo": at("filament_type", i),
                          "subtipo": at("filament_sub_type", i), "marca": at("filament_vendor", i),
                          "color": ("#" + rgba[:6].upper()) if loaded and len(rgba) >= 6 else None,
                          "oficial": bool(at("filament_official", i))})
        return heads

    def prepare_print(self, script: str) -> dict:
        """Envía los comandos de preparación (mapa de cabezales y preferencias). Solo con la impresora libre;
        el firmware también los rechaza durante una impresión."""
        state = self.status().get("estado")
        if state in ("printing", "paused"):
            raise RuntimeError(f"La U1 está en '{state}'; no se puede preparar otra impresión ahora.")
        return self._post("/printer/gcode/script", script=script)

    def adjust_print(self, cabezal: Optional[int] = None, temperatura: Optional[float] = None,
                     velocidad_pct: Optional[float] = None, flujo_pct: Optional[float] = None,
                     esperar_capa: int = 2, timeout_s: float = 1800, poll_s: float = 10,
                     sleep: Callable[[float], None] = time.sleep,
                     clock: Callable[[], float] = time.monotonic) -> dict:
        """Ajusta la impresión en curso: temperatura de un cabezal, factor de velocidad y de flujo.

        - ``temperatura`` necesita ``cabezal`` (1-4); se envía ``M104 T<cabezal-1> S<temp>`` (cabezal 1 = T0,
          como en el G-code de Orca para la U1).
        - ``velocidad_pct`` -> ``M220 S<pct>`` (toda la impresión).
        - ``flujo_pct`` -> ``M221 S<pct>``: en Klipper afecta al extrusor ACTIVO en ese momento, no a un cabezal
          concreto aunque se indique ``cabezal``.
        - Antes de enviar espera a que la capa actual (``print_stats.info.current_layer``) llegue a
          ``esperar_capa`` (por defecto 2: pasada la primera capa); con 0 no espera. Solo con la impresora
          en ``printing`` o ``paused``.

        ``sleep`` y ``clock`` se inyectan para las pruebas.
        """
        if temperatura is None and velocidad_pct is None and flujo_pct is None:
            raise ValueError("Indica al menos un ajuste: temperatura, velocidad_pct o flujo_pct.")
        if cabezal is not None and (isinstance(cabezal, bool) or cabezal not in (1, 2, 3, 4)):
            raise ValueError(f"cabezal debe ser 1, 2, 3 o 4 (recibido: {cabezal}).")
        if temperatura is not None:
            if cabezal is None:
                raise ValueError("Indica el cabezal (1-4) al que cambiar la temperatura.")
            if not 150 <= temperatura <= 300:  # below 150 the head stops extruding mid-print
                raise ValueError(f"temperatura debe estar entre 150 y 300 °C (recibido: {temperatura}).")
        for name, pct in (("velocidad_pct", velocidad_pct), ("flujo_pct", flujo_pct)):
            if pct is not None and not 10 <= pct <= 300:
                raise ValueError(f"{name} debe estar entre 10 y 300 % (recibido: {pct}).")
        if esperar_capa < 0:
            raise ValueError(f"esperar_capa no puede ser negativa (recibido: {esperar_capa}).")

        commands = []
        if temperatura is not None:
            commands.append(f"M104 T{cabezal - 1} S{_num(temperatura)}")
        if velocidad_pct is not None:
            commands.append(f"M220 S{_num(velocidad_pct)}")
        if flujo_pct is not None:
            commands.append(f"M221 S{_num(flujo_pct)}")

        deadline = clock() + timeout_s
        while True:
            q = self._get("/printer/objects/query", print_stats="state,info")
            ps = q.get("status", {}).get("print_stats", {})
            state = ps.get("state")
            if state not in ("printing", "paused"):
                raise RuntimeError(f"No hay una impresión en curso (estado de la U1: '{state}').")
            layer = (ps.get("info") or {}).get("current_layer")
            if esperar_capa == 0 or (layer is not None and layer >= esperar_capa):
                break
            if clock() + poll_s > deadline:
                raise TimeoutError(
                    f"La impresión no llegó a la capa {esperar_capa} en {int(timeout_s)} s "
                    f"(capa actual: {layer if layer is not None else 'desconocida'}); no se envió ningún ajuste.")
            sleep(poll_s)

        respuesta = self._post("/printer/gcode/script", script="\n".join(commands))
        return {"comandos": commands, "capa": layer, "estado": state, "respuesta": respuesta}

    def start(self, filename: str) -> dict:
        return self._post("/printer/print/start", filename=filename)

    def pause(self) -> dict:
        return self._post("/printer/print/pause")

    def resume(self) -> dict:
        return self._post("/printer/print/resume")

    def cancel(self) -> dict:
        return self._post("/printer/print/cancel")

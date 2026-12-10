"""Configuración del taller: impresora, cabezales, costos y rutas.

Se lee de ``config.toml`` en:
  1. la ruta de la variable de entorno ``QUINDE_U1_MCP_CONFIG``, o
  2. ``%APPDATA%/quinde-u1-mcp/config.toml`` (Windows) / ``~/.config/quinde-u1-mcp/config.toml``.

Si no existe, se usan los valores por defecto de abajo.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    try:
        import tomli as tomllib  # type: ignore
    except ModuleNotFoundError:
        tomllib = None  # type: ignore


@dataclass
class Head:
    numero: int
    color: str  # nombre legible, p. ej. "negro"
    hex: str  # "#000000"
    material: str = "PLA"
    perfil: str = "Snapmaker PLA SnapSpeed @U1"
    temperatura: int = 220
    precio_kg: float = 90000.0  # moneda de config.costos.moneda


@dataclass
class Costos:
    moneda: str = "COP"
    kwh_precio: float = 900.0
    potencia_w: float = 150.0  # consumo medio de la U1 imprimiendo PLA
    desgaste_hora: float = 800.0  # amortización de la máquina por hora
    tasa_fallo: float = 0.10  # 10 % de margen por impresiones fallidas
    mano_obra_fija: float = 3000.0  # retiro de soportes, limpieza, revisión
    empaque: float = 2000.0
    comision_plataforma: float = 0.0  # 0.10 = 10 % de comisión de venta
    multiplicador: float = 2.5  # precio = costo * multiplicador


@dataclass
class Notificaciones:
    telegram_token: Optional[str] = None  # token del bot (BotFather); no lo subas al repo
    telegram_chat_id: Optional[str] = None
    intervalo_s: int = 30  # cada cuánto el vigilante consulta la impresora


@dataclass
class Config:
    orca_exe: Optional[str] = None
    prusa_exe: Optional[str] = None
    impresora_ip: Optional[str] = None
    moonraker_puerto: int = 7125
    moonraker_api_key: Optional[str] = None
    carpeta_trabajo: str = str(Path.home() / "quinde-u1-mcp")
    cabezales: List[Head] = field(default_factory=list)
    # Precio por kg de cada material ("PLA", "PETG"...); si falta uno, se usa el precio_kg del cabezal.
    precios_kg: Dict[str, float] = field(default_factory=dict)
    costos: Costos = field(default_factory=Costos)
    notificaciones: Notificaciones = field(default_factory=Notificaciones)

    def head(self, numero: int) -> Head:
        for h in self.cabezales:
            if h.numero == numero:
                return h
        raise KeyError(f"no hay cabezal {numero} en la configuración")

    @property
    def work_dir(self) -> Path:
        p = Path(self.carpeta_trabajo).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p


DEFAULT_HEADS = [
    Head(1, "amarillo", "#F5C800"),
    Head(2, "rojo", "#C8102E"),
    Head(3, "blanco", "#FFFFFF"),
    Head(4, "negro", "#000000", temperatura=215),
]


def config_path() -> Path:
    env = os.environ.get("QUINDE_U1_MCP_CONFIG")
    if env:
        return Path(env)
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "quinde-u1-mcp" / "config.toml"


def _find_orca() -> Optional[str]:
    candidates = []
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(env)
        if root:
            for name in ("Snapmaker Orca", "Snapmaker_Orca", "SnapmakerOrca", "Snapmaker\\Snapmaker Orca"):
                candidates.append(Path(root) / name / "snapmaker-orca.exe")
    for c in candidates:
        if c.exists():
            return str(c)
    return shutil.which("snapmaker-orca") or shutil.which("snapmaker-orca.exe")


def load_config(path: Optional[Path] = None) -> Config:
    path = path or config_path()
    data: dict = {}
    if path.exists() and tomllib is not None:
        data = tomllib.loads(path.read_text(encoding="utf-8"))

    cfg = Config()
    imp = data.get("impresora", {})
    cfg.orca_exe = imp.get("orca_exe") or _find_orca()
    cfg.prusa_exe = imp.get("prusa_exe") or shutil.which("prusa-slicer") or shutil.which("prusa-slicer-console")
    cfg.impresora_ip = imp.get("ip")
    cfg.moonraker_puerto = int(imp.get("moonraker_puerto", cfg.moonraker_puerto))
    cfg.moonraker_api_key = imp.get("moonraker_api_key")
    cfg.carpeta_trabajo = data.get("carpeta_trabajo", cfg.carpeta_trabajo)

    heads = data.get("cabezales")
    if heads:
        cfg.cabezales = [Head(**h) for h in heads]
    else:
        cfg.cabezales = [Head(**h.__dict__) for h in DEFAULT_HEADS]

    cfg.precios_kg = {str(k).upper(): float(v) for k, v in (data.get("precios_kg") or {}).items()}
    costos = data.get("costos", {})
    cfg.costos = Costos(**{**Costos().__dict__, **costos})
    notif = data.get("notificaciones", {})
    cfg.notificaciones = Notificaciones(**{**Notificaciones().__dict__, **notif})
    if notif.get("telegram_chat_id") is not None:
        cfg.notificaciones.telegram_chat_id = str(notif["telegram_chat_id"])
    return cfg


EXAMPLE_CONFIG = """# Configuración de quinde-u1-mcp
carpeta_trabajo = "C:/Users/TU_USUARIO/quinde-u1-mcp"

[impresora]
# Ruta de Snapmaker Orca; si se omite se busca en Archivos de programa.
orca_exe = "C:/Program Files/Snapmaker Orca/snapmaker-orca.exe"
ip = "192.168.1.50"          # IP de la U1 en tu red
moonraker_puerto = 7125

[[cabezales]]
numero = 1
color = "amarillo"
hex = "#F5C800"
precio_kg = 90000

[[cabezales]]
numero = 2
color = "rojo"
hex = "#C8102E"
precio_kg = 90000

[[cabezales]]
numero = 3
color = "blanco"
hex = "#FFFFFF"
precio_kg = 90000

[[cabezales]]
numero = 4
color = "negro"
hex = "#000000"
temperatura = 215
precio_kg = 85000

# Precio por kg según el material de cada filamento laminado (tomado del G-code). Gana sobre el
# precio_kg del cabezal; un material que no esté aquí usa el del cabezal.
# [precios_kg]
# PLA = 50000
# PETG = 60000

[costos]
moneda = "COP"
kwh_precio = 900
potencia_w = 150
desgaste_hora = 800
tasa_fallo = 0.10
mano_obra_fija = 3000
empaque = 2000
comision_plataforma = 0.0
multiplicador = 2.5

# Avisos por Telegram del vigilante (py -m quinde_u1_mcp.notifier). Opcional.
# [notificaciones]
# telegram_token = "123456:ABC..."   # de @BotFather
# telegram_chat_id = "123456789"     # tu chat con el bot
# intervalo_s = 30
"""

"""Perfiles de filamento de sistema de Snapmaker Orca, leídos de su carpeta resources/profiles.

Cada perfil hereda de otro (``inherits``) hasta una base común; ``resolve_preset`` junta la cadena.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional

VENDOR = "Snapmaker"


def profiles_dir(orca_exe: Optional[str]) -> Optional[Path]:
    """Carpeta de perfiles de filamento de la instalación de Orca, o None si no está."""
    if not orca_exe:
        return None
    d = Path(orca_exe).parent / "resources" / "profiles" / VENDOR / "filament"
    return d if d.is_dir() else None


@lru_cache(maxsize=8)
def _index(folder: str) -> Dict[str, str]:
    idx: Dict[str, str] = {}
    for p in sorted(Path(folder).rglob("*.json")):
        try:
            name = json.loads(p.read_text(encoding="utf-8")).get("name")
        except (OSError, ValueError):
            continue
        if name:
            idx.setdefault(name, str(p))
    return idx


def _instantiable(folder: Path, name: str) -> bool:
    path = _index(str(folder)).get(name)
    if not path:
        return False
    return str(json.loads(Path(path).read_text(encoding="utf-8")).get("instantiation", "true")).lower() == "true"


def resolve_preset(orca_exe: Optional[str], name: str) -> dict:
    """Valores completos del perfil ``name`` (con todo lo heredado). KeyError si no existe."""
    folder = profiles_dir(orca_exe)
    if folder is None:
        raise KeyError(f"no encuentro los perfiles de Snapmaker Orca junto a {orca_exe}")
    idx = _index(str(folder))
    chain = []
    while name:
        if name not in idx or name in chain:
            raise KeyError(f"perfil de filamento '{name}' no encontrado")
        chain.append(name)
        name = json.loads(Path(idx[name]).read_text(encoding="utf-8")).get("inherits")
    out: dict = {}
    for n in reversed(chain):
        out.update(json.loads(Path(idx[n]).read_text(encoding="utf-8")))
    return out


def preset_for(orca_exe: Optional[str], marca: Optional[str], tipo: Optional[str], subtipo: Optional[str]) -> Optional[str]:
    """Perfil de sistema para lo que la U1 dice tener cargado; None si no hay uno para la U1."""
    folder = profiles_dir(orca_exe)
    if folder is None or not tipo:
        return None
    marca, subtipo = (marca or "").strip(), (subtipo or "").strip()
    if subtipo.upper() == "NONE":
        subtipo = ""
    candidates = []
    if marca and subtipo:
        candidates.append(f"{marca} {tipo} {subtipo} @U1")
    if marca:
        candidates.append(f"{marca} {tipo} @U1")
    if subtipo:
        candidates.append(f"Generic {tipo} {subtipo}")
    candidates += [f"Generic {tipo}", f"Generic {tipo} @U1 0.4 nozzle"]
    return next((c for c in candidates if _instantiable(folder, c)), None)

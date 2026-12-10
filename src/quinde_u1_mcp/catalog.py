"""Catálogo de productos (SQLite)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS productos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  nombre TEXT NOT NULL,
  url_origen TEXT,
  licencia TEXT,
  permite_venta INTEGER,
  archivo_3mf TEXT,
  colores TEXT,
  escala REAL,
  unidades_por_tanda INTEGER,
  segundos_tanda INTEGER,
  gramos_tanda REAL,
  cambios_cabezal INTEGER,
  costo_por_unidad REAL,
  precio_sugerido REAL,
  precio_venta REAL,
  moneda TEXT,
  notas TEXT,
  creado REAL,
  actualizado REAL
);
"""


class Catalog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def save(self, nombre: str, **campos) -> dict:
        now = time.time()
        if isinstance(campos.get("colores"), (dict, list)):
            campos["colores"] = json.dumps(campos["colores"], ensure_ascii=False)
        row = self.db.execute("SELECT id FROM productos WHERE nombre = ?", (nombre,)).fetchone()
        cols = [k for k in campos if campos[k] is not None]
        if row:
            sets = ", ".join(f"{k} = ?" for k in cols)
            self.db.execute(f"UPDATE productos SET {sets}, actualizado = ? WHERE id = ?",
                            [campos[k] for k in cols] + [now, row["id"]])
            pid = row["id"]
        else:
            names = ", ".join(["nombre"] + cols + ["creado", "actualizado"])
            qs = ", ".join(["?"] * (len(cols) + 3))
            cur = self.db.execute(f"INSERT INTO productos ({names}) VALUES ({qs})",
                                  [nombre] + [campos[k] for k in cols] + [now, now])
            pid = cur.lastrowid
        self.db.commit()
        return self.get(pid)

    def get(self, pid: int) -> dict:
        r = self.db.execute("SELECT * FROM productos WHERE id = ?", (pid,)).fetchone()
        return dict(r) if r else {}

    def list(self, buscar: Optional[str] = None) -> list:
        if buscar:
            rows = self.db.execute("SELECT * FROM productos WHERE nombre LIKE ? OR notas LIKE ? ORDER BY actualizado DESC",
                                   (f"%{buscar}%", f"%{buscar}%")).fetchall()
        else:
            rows = self.db.execute("SELECT * FROM productos ORDER BY actualizado DESC").fetchall()
        return [dict(r) for r in rows]

    def delete(self, pid: int) -> bool:
        cur = self.db.execute("DELETE FROM productos WHERE id = ?", (pid,))
        self.db.commit()
        return cur.rowcount > 0

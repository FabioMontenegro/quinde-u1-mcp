"""Binary STL writer, used by the PrusaSlicer fallback in ``server.py``."""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

STL_RECORD = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])


def write_stl(path: Path, verts: np.ndarray, faces: np.ndarray) -> None:
    tri = verts[faces]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    norm = np.linalg.norm(n, axis=1, keepdims=True)
    n = np.divide(n, norm, out=np.zeros_like(n), where=norm > 0)
    with open(path, "wb") as fh:
        fh.write(b"quinde-u1-mcp".ljust(80, b" "))
        fh.write(struct.pack("<I", len(faces)))
        rec = np.zeros(len(faces), dtype=STL_RECORD)
        rec["n"] = n
        rec["v"] = tri
        fh.write(rec.tobytes())

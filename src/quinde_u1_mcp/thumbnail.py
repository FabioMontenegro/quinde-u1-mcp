"""Miniaturas para el G-code: la CLI de Snapmaker Orca no las genera y la U1 muestra una imagen por defecto.

Se dibuja la placa en vista isométrica con el color de cada cabezal y se inserta en el G-code con el mismo
formato que usa la interfaz de Orca (PNG en base64, 48x48 y 300x300, como pide el perfil de la U1).
"""

from __future__ import annotations

import base64
import struct
import zlib
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np

SIZES = ((48, 48), (300, 300))  # thumbnails = 48x48/PNG, 300x300/PNG in the U1 machine profile
Mesh = Tuple[np.ndarray, np.ndarray, Tuple[int, int, int]]


def png_bytes(rgba: np.ndarray) -> bytes:
    """PNG RGBA de 8 bits (sin dependencias)."""
    h, w = rgba.shape[:2]
    raw = b"".join(b"\x00" + rgba[r].astype(np.uint8).tobytes() for r in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def render(meshes: Sequence[Mesh], size: int, azimuth: float = 45.0, elevation: float = 30.0) -> np.ndarray:
    """Imagen RGBA ``size``x``size`` de las mallas (coordenadas de mundo, mm) en vista isométrica.

    Muestrea puntos sobre los triángulos (proporcional al área), los proyecta con z-buffer y sombrea por la
    normal de cada cara. Se dibuja al doble de resolución y se reduce para suavizar bordes.
    """
    img = np.zeros((size, size, 4), np.uint8)
    meshes = [(np.asarray(v, float), np.asarray(f, int), c) for v, f, c in meshes if len(v) and len(f)]
    if not meshes:
        return img
    az, el = np.radians(azimuth), np.radians(elevation)
    cam = np.array([np.cos(el) * np.sin(az), -np.cos(el) * np.cos(az), np.sin(el)])  # toward the viewer
    right = np.cross([0.0, 0.0, 1.0], cam)
    right /= np.linalg.norm(right)
    up = np.cross(cam, right)
    light = cam + 0.6 * up + 0.3 * right
    light /= np.linalg.norm(light)

    tris, cols = [], []
    for v, f, c in meshes:
        tris.append(v[f])
        base = np.maximum(np.array(c, float), 45.0)  # black still shows its shape
        cols.append(np.repeat(base[None, :], len(f), axis=0))
    tri = np.concatenate(tris)
    col = np.concatenate(cols)
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    area = np.linalg.norm(n, axis=1) / 2
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    shade = 0.35 + 0.65 * np.abs(n @ light)  # abs: tolerate inverted normals

    big = size * 2
    proj = np.stack([tri @ right, tri @ up], axis=-1)
    lo, hi = proj.reshape(-1, 2).min(0), proj.reshape(-1, 2).max(0)
    scale = (big * 0.9) / max(float((hi - lo).max()), 1e-6)
    density = 2.5 * scale ** 2  # samples per mm² so each pixel gets about 2.5 points
    counts = np.maximum(1, np.round(area * density)).astype(np.int64)
    budget = 4_000_000
    if counts.sum() > budget:
        counts = np.maximum(1, (counts * budget / counts.sum()).astype(np.int64))
    idx = np.repeat(np.arange(len(tri)), counts)
    r1, r2 = np.random.default_rng(0).random((2, len(idx)))
    s = np.sqrt(r1)
    a, b, c = tri[idx, 0], tri[idx, 1], tri[idx, 2]
    pts = (1 - s)[:, None] * a + (s * (1 - r2))[:, None] * b + (s * r2)[:, None] * c

    center = (lo + hi) / 2
    x = ((pts @ right - center[0]) * scale + big / 2).astype(np.int64)
    y = ((center[1] - pts @ up) * scale + big / 2).astype(np.int64)
    depth = pts @ cam
    ok = (x >= 0) & (x < big) & (y >= 0) & (y < big)
    pix = y[ok] * big + x[ok]
    order = np.lexsort((-depth[ok], pix))  # per pixel, nearest point first
    first = order[np.unique(pix[order], return_index=True)[1]]
    rgb = np.zeros((big * big, 3))
    alpha = np.zeros(big * big)
    keep = np.flatnonzero(ok)[first]
    rgb[pix[first]] = col[idx[keep]] * shade[idx[keep], None]
    alpha[pix[first]] = 1.0
    _fill_pinholes(rgb.reshape(big, big, 3), alpha.reshape(big, big))

    # 2x2 box filter (premultiplied alpha)
    a2 = alpha.reshape(size, 2, size, 2).mean(axis=(1, 3))
    c2 = (rgb * alpha[:, None]).reshape(size, 2, size, 2, 3).mean(axis=(1, 3))
    c2 = c2 / np.maximum(a2[..., None], 1e-6)
    img[..., :3] = np.clip(c2, 0, 255).astype(np.uint8)
    img[..., 3] = np.clip(a2 * 255, 0, 255).astype(np.uint8)
    return img


def _fill_pinholes(rgb: np.ndarray, alpha: np.ndarray, passes: int = 2) -> None:
    """Empty pixels surrounded by the model (5+ of 8 neighbors) take their neighbors' mean color, in place.
    Point sampling misses a few pixels on finely tessellated meshes; the silhouette edge is left alone."""
    h, w = alpha.shape
    shifts = [(dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    for _ in range(passes):
        filled = alpha > 0
        pad_m = np.pad(filled, 1)
        pad_c = np.pad(rgb * filled[..., None], ((1, 1), (1, 1), (0, 0)))
        count = sum(pad_m[1 + dy:1 + dy + h, 1 + dx:1 + dx + w].astype(int) for dy, dx in shifts)
        csum = sum(pad_c[1 + dy:1 + dy + h, 1 + dx:1 + dx + w] for dy, dx in shifts)
        holes = ~filled & (count >= 5)
        if not holes.any():
            return
        rgb[holes] = csum[holes] / count[holes][:, None]
        alpha[holes] = 1.0


def gcode_block(png: bytes, width: int, height: int, line: int = 78) -> List[str]:
    b64 = base64.b64encode(png).decode()
    body = ["; " + b64[i:i + line] for i in range(0, len(b64), line)]
    return (["; THUMBNAIL_BLOCK_START", "", ";", f"; thumbnail begin {width}x{height} {len(b64)}"] + body
            + ["; thumbnail end", "; THUMBNAIL_BLOCK_END", ""])


def inject(gcode: str | Path, pngs: Dict[Tuple[int, int], bytes]) -> bool:
    """Inserta las miniaturas después de la cabecera. No toca un G-code que ya trae miniaturas."""
    path = Path(gcode)
    with path.open("r", encoding="utf-8", errors="ignore") as fh:
        head = fh.read(200_000)
    if "; thumbnail begin" in head:
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    block = []
    for (w, h), png in sorted(pngs.items()):
        block += gcode_block(png, w, h)
    marker = "; HEADER_BLOCK_END\n"
    i = text.find(marker)
    at = i + len(marker) if i >= 0 else 0
    insert = ("\n" if i >= 0 else "") + "\n".join(block) + "\n"
    path.write_text(text[:at] + insert + text[at:], encoding="utf-8", newline="\n")
    return True


def _hex_rgb(h: str | None) -> Tuple[int, int, int]:
    h = (h or "#C0C0C0").lstrip("#")[:6].ljust(6, "0")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def plate_meshes(project: str | Path, plate: int) -> List[Mesh]:
    """Mallas imprimibles de una placa de un 3MF, en coordenadas de mundo, con el color de su filamento."""
    from .threemf import Project

    p = Project(project)
    colors = {f["numero"]: _hex_rgb(f["hex"]) for f in p.filaments()}
    pl = next((x for x in p.plates if x["id"] == plate), None)
    if pl is None:
        return []
    items: Dict[str, List[np.ndarray]] = {}
    for it in p.items:
        items.setdefault(it.objectid, []).append(it.transform)
    out: List[Mesh] = []
    for oid, inst in pl["instances"]:
        trs = items.get(oid, [])
        if inst >= len(trs) or oid not in p.objects:
            continue
        T, obj = trs[inst], p.objects[oid]
        parts = p.model_parts(oid)
        if not parts and oid in getattr(p, "inline_mesh_ids", ()):
            v, f = p.mesh("", oid)
            parts = [(None, v, f)]
        for part, v, f in parts:
            if part is not None and part.subtype != "normal_part":
                continue  # modifiers, blockers and negative parts are not printed
            if len(v) == 0:
                continue
            ext = (part.extruder if part is not None and part.extruder else None) or obj.extruder or 1
            world = (T @ np.c_[v, np.ones(len(v))].T).T[:, :3]
            out.append((world, np.asarray(f), colors.get(int(ext), (192, 192, 192))))
    return out


def add_thumbnails(gcode: str | Path, project: str | Path, plate: int) -> bool:
    """Dibuja la placa ``plate`` del 3MF y mete las miniaturas en el G-code. False si no hay nada que hacer."""
    meshes = plate_meshes(project, plate)
    if not meshes:
        return False
    return inject(gcode, {(w, h): png_bytes(render(meshes, w)) for w, h in SIZES})

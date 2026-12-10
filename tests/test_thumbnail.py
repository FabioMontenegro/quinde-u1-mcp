import base64
import re
import struct
import zlib

import numpy as np

from quinde_u1_mcp import thumbnail


def _cube(s=20.0):
    v = np.array([(x, y, z) for z in (0, s) for y in (0, s) for x in (0, s)], float)
    f = np.array([(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
                  (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)])
    return v, f


def _decode_png(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, {}
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        chunks.setdefault(kind, b"")
        chunks[kind] += data[pos + 8:pos + 8 + n]
        pos += 12 + n
    w, h, depth, ctype = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    raw = zlib.decompress(chunks[b"IDAT"])
    rows = [raw[r * (w * 4 + 1) + 1:(r + 1) * (w * 4 + 1)] for r in range(h)]  # filter type 0 only
    return w, h, depth, ctype, np.frombuffer(b"".join(rows), np.uint8).reshape(h, w, 4)


def test_png_roundtrip():
    img = np.zeros((4, 3, 4), np.uint8)
    img[1, 2] = (10, 20, 30, 255)
    w, h, depth, ctype, back = _decode_png(thumbnail.png_bytes(img))
    assert (w, h, depth, ctype) == (3, 4, 8, 6) and (back == img).all()


def test_render_draws_the_model_centered_in_its_color():
    v, f = _cube()
    img = thumbnail.render([(v, f, (200, 30, 40))], 64)
    assert img.shape == (64, 64, 4)
    assert img[0, 0, 3] == 0 and img[63, 63, 3] == 0  # transparent background
    assert img[32, 32, 3] == 255  # solid model in the middle
    opaque = img[img[..., 3] == 255][:, :3].astype(int)
    assert (opaque[:, 0] > opaque[:, 1] + 50).mean() > 0.95  # reads as red, with shading
    assert len(np.unique(opaque[:, 0])) >= 2  # faces are shaded differently


def test_render_has_no_pinholes_inside_the_model():
    # A finely tessellated sphere: many tiny triangles, where point sampling can miss pixels.
    u, w = np.meshgrid(np.linspace(0, np.pi, 120), np.linspace(0, 2 * np.pi, 240), indexing="ij")
    v = np.stack([np.sin(u) * np.cos(w), np.sin(u) * np.sin(w), np.cos(u)], -1).reshape(-1, 3) * 20
    f = []
    for i in range(119):
        for j in range(239):
            a, b, c, d = i * 240 + j, i * 240 + j + 1, (i + 1) * 240 + j, (i + 1) * 240 + j + 1
            f += [(a, c, b), (b, c, d)]
    img = thumbnail.render([(v, np.array(f), (20, 20, 20))], 300)
    inner = img[110:190, 110:190, 3]  # well inside the sphere's disc
    assert (inner == 255).all()


def test_render_lifts_black_so_the_shape_is_visible():
    v, f = _cube()
    img = thumbnail.render([(v, f, (0, 0, 0))], 32)
    assert img[img[..., 3] == 255][:, :3].max() > 30


def test_gcode_block_matches_orca_format():
    png = thumbnail.png_bytes(np.zeros((48, 48, 4), np.uint8))
    lines = thumbnail.gcode_block(png, 48, 48)
    b64 = base64.b64encode(png).decode()
    assert lines[:4] == ["; THUMBNAIL_BLOCK_START", "", ";", f"; thumbnail begin 48x48 {len(b64)}"]
    assert lines[-3:] == ["; thumbnail end", "; THUMBNAIL_BLOCK_END", ""]
    body = lines[4:-3]
    assert "".join(l[2:] for l in body) == b64 and all(len(l) <= 80 for l in body)


def test_inject_after_header_once(tmp_path):
    g = tmp_path / "plate_1.gcode"
    g.write_text("; HEADER_BLOCK_START\n; total layer number: 3\n; HEADER_BLOCK_END\n\nG28\n", encoding="utf-8")
    pngs = {(48, 48): thumbnail.png_bytes(np.zeros((48, 48, 4), np.uint8)),
            (300, 300): thumbnail.png_bytes(np.zeros((300, 300, 4), np.uint8))}
    assert thumbnail.inject(g, pngs) is True
    text = g.read_text(encoding="utf-8")
    assert text.index("; HEADER_BLOCK_END") < text.index("; thumbnail begin 48x48") < text.index("G28")
    assert re.findall(r"; thumbnail begin (\d+x\d+)", text) == ["48x48", "300x300"]
    assert thumbnail.inject(g, pngs) is False  # already has thumbnails: untouched
    assert len(re.findall("; thumbnail begin", g.read_text(encoding="utf-8"))) == 2


def test_plate_meshes_use_filament_colors(sample_3mf):
    meshes = thumbnail.plate_meshes(sample_3mf, 1)
    colors = sorted({c for _, _, c in meshes})
    # plate 1 holds object A: part 1 on filament 1 (#111111) and part 2 on filament 2 (#FFF144)
    assert colors == [(17, 17, 17), (255, 241, 68)]
    assert thumbnail.plate_meshes(sample_3mf, 2) and not thumbnail.plate_meshes(sample_3mf, 9)


def _fake_cli(monkeypatch, cfg, tmp_path):
    import subprocess
    from pathlib import Path

    from quinde_u1_mcp import slicer

    exe = tmp_path / "snapmaker-orca.exe"
    exe.write_text("")
    cfg.orca_exe = str(exe)

    def fake_run(cmd, **kw):
        out = Path(cmd[cmd.index("--outputdir") + 1])
        (out / "plate_1.gcode").write_text("; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n"
                                           "; estimated printing time (normal mode) = 1m 0s\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)


def test_slice_orca_adds_thumbnails(sample_3mf, cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp.slicer import slice_orca

    _fake_cli(monkeypatch, cfg, tmp_path)
    res = slice_orca(cfg, sample_3mf, outdir=tmp_path / "o")
    text = open(res["placas"][0]["archivo"], encoding="utf-8").read()
    assert re.findall(r"; thumbnail begin (\d+x\d+)", text) == ["48x48", "300x300"]
    assert res["placas"][0]["segundos"] == 60
    assert all("preparar_para_u1" in a for a in res["avisos"])  # the sample is a Bambu P1S project


def test_slice_orca_still_works_when_thumbnail_fails(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp.slicer import slice_orca

    _fake_cli(monkeypatch, cfg, tmp_path)
    bad = tmp_path / "not-a-3mf.3mf"
    bad.write_text("x")
    res = slice_orca(cfg, bad, outdir=tmp_path / "o")
    assert res["ok"] and res["placas"][0]["segundos"] == 60
    assert any("miniatura" in a for a in res["avisos"])


def test_add_thumbnails_writes_both_sizes(sample_3mf, tmp_path):
    g = tmp_path / "plate_1.gcode"
    g.write_text("; HEADER_BLOCK_START\n; HEADER_BLOCK_END\nG28\n", encoding="utf-8")
    assert thumbnail.add_thumbnails(g, sample_3mf, 1) is True
    assert re.findall(r"; thumbnail begin (\d+x\d+)", g.read_text(encoding="utf-8")) == ["48x48", "300x300"]

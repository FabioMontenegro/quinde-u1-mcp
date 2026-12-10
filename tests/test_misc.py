from pathlib import Path

from quinde_u1_mcp.catalog import Catalog
from quinde_u1_mcp.costing import cost_breakdown
from quinde_u1_mcp.slicer import parse_duration, parse_gcode


def test_duration():
    assert parse_duration("7h 29m 3s") == 26943
    assert parse_duration("1d 2h") == 93600
    assert parse_duration("19m 7s") == 1147


def test_parse_gcode(tmp_path):
    g = tmp_path / "plate_1.gcode"
    g.write_text("; HEADER\nG1 X1\nT3\n; CP TOOLCHANGE START\nT0\n; CP TOOLCHANGE START\n;LAYER_CHANGE\n;Z:0.25\n;LAYER_CHANGE\n;Z:0.45\n"
                 "; filament used [g] = 12.05, 0.00, 7.74, 126.02\n; filament used [mm] = 4040, 0, 2590, 42250\n"
                 "; total filament used [g] = 145.81\n; estimated printing time (normal mode) = 7h 29m 3s\n")
    info = parse_gcode(g)
    assert info["segundos"] == 26943 and info["gramos_total"] == 145.81
    assert info["cambios_de_cabezal"] == 2 and info["capas"] == 2 and info["alto_mm"] == 0.45
    assert info["cabezales_usados"] == [1, 4]


def test_cost(cfg):
    c1 = cost_breakdown(cfg, 3600, {4: 100.0}, unidades=1)
    c2 = cost_breakdown(cfg, 7200, {4: 200.0}, unidades=2)
    assert abs(c1["costo_tanda"] * 2 - c2["costo_tanda"]) <= 1
    assert abs(c1["costo_por_unidad"] - c2["costo_por_unidad"]) <= 1
    assert c1["precio_sugerido"] > c1["costo_por_unidad"]


def test_catalog(tmp_path):
    cat = Catalog(tmp_path / "c.sqlite")
    a = cat.save("Llavero", licencia="SDFL", colores={"4": "negro"}, precio_sugerido=30000)
    b = cat.save("Llavero", precio_venta=35000)
    assert a["id"] == b["id"] and b["precio_venta"] == 35000 and b["licencia"] == "SDFL"
    assert len(cat.list("lla")) == 1 and cat.delete(a["id"])


def test_breakdown(tmp_path):
    from quinde_u1_mcp.slicer import breakdown_gcode

    g = tmp_path / "b.gcode"
    g.write_text("M83\nT3\n; FEATURE: Outer wall\nG1 X1 E10\nG1 E-1\nG1 E1\n; FEATURE: Prime tower\nG1 X2 E20\n"
                 "T1\n; FEATURE: Support\nG1 X3 E5\n; FEATURE: Sparse infill\nG1 X4 E5\n")
    d = breakdown_gcode(g)
    k = 3.14159265 * 0.875 ** 2 * 1.24 / 1000
    assert abs(d["gramos_total"] - round(40 * k, 2)) < 0.01
    assert abs(d["gramos_por_grupo"]["torre_purga"] - round(20 * k, 2)) < 0.01
    assert abs(d["gramos_por_grupo"]["pieza"] - round(15 * k, 2)) < 0.01
    assert d["porcentaje_desperdicio"] == 62.5
    assert set(d["gramos_por_cabezal"]) == {"cabezal 4", "cabezal 2"}


def _fake_orca(cfg, tmp_path, monkeypatch, codes):
    """Replace the Orca CLI: return the next exit code; write a G-code only on exit 0. Returns the calls."""
    import subprocess

    from quinde_u1_mcp import slicer

    exe = tmp_path / "snapmaker-orca.exe"
    exe.write_text("")
    cfg.orca_exe = str(exe)
    calls, codes = [], list(codes)

    def fake_run(cmd, **kw):
        calls.append(cmd)
        rc = codes.pop(0)
        if rc == 0:
            out = Path(cmd[cmd.index("--outputdir") + 1])
            (out / "plate_1.gcode").write_text("; estimated printing time (normal mode) = 1h 2m 3s\n"
                                               "; filament used [g] = 1.0, 2.0\n")
        return subprocess.CompletedProcess(cmd, rc, "", "")

    monkeypatch.setattr(slicer.subprocess, "run", fake_run)
    proj = tmp_path / "x.3mf"
    proj.write_text("x")
    return calls, proj


def test_slice_orca_reports_and_retries(tmp_path, cfg, monkeypatch):
    from quinde_u1_mcp.slicer import slice_orca

    # -101 (path conflict) as Windows reports it: unsigned 32-bit
    calls, proj = _fake_orca(cfg, tmp_path, monkeypatch, [2**32 - 101, 0])
    res = slice_orca(cfg, proj, outdir=tmp_path / "o")
    assert res["ok"] and res["avisos"] and res["placas"][0]["segundos"] == 3723
    assert "--no_check" not in calls[0] and "--no_check" in calls[1]
    calls, proj = _fake_orca(cfg, tmp_path, monkeypatch, [2**32 - 101, 2**32 - 101])
    res = slice_orca(cfg, proj, outdir=tmp_path / "o2")
    assert res["ok"] is False and res["codigo_salida"] == -101 and "torre" in res["motivo"]


def test_slice_orca_allows_newer_files(cfg, tmp_path, monkeypatch):
    # GUI-saved 3MFs declare a newer version than the CLI engine (Snapmaker/OrcaSlicer#839).
    from quinde_u1_mcp.slicer import slice_orca

    calls, proj = _fake_orca(cfg, tmp_path, monkeypatch, [2**32 - 101, 0])
    slice_orca(cfg, proj, outdir=tmp_path / "o")
    assert all("--allow-newer-file" in c and c[-1].endswith("x.3mf") for c in calls)


def test_slice_orca_does_not_retry_objects_off_bed(cfg, tmp_path, monkeypatch):
    # Skipping validation for objects outside the bed could produce moves off the plate.
    from quinde_u1_mcp.slicer import slice_orca

    calls, proj = _fake_orca(cfg, tmp_path, monkeypatch, [2**32 - 52])
    res = slice_orca(cfg, proj, outdir=tmp_path / "o")
    assert res["ok"] is False and res["codigo_salida"] == -52 and len(calls) == 1


def test_slice_orca_explains_cli_crash(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp.slicer import slice_orca

    calls, proj = _fake_orca(cfg, tmp_path, monkeypatch, [3221225477])  # 0xC0000005
    res = slice_orca(cfg, proj, outdir=tmp_path / "o")
    assert res["ok"] is False and len(calls) == 1
    assert "#935" in res["motivo"] and "varios colores" in res["motivo"]


def test_parse_gcode_prefers_orca_toolchange_total(tmp_path):
    # Snapmaker Orca 2.4.0 writes one more CP TOOLCHANGE block than its reported total.
    g = tmp_path / "plate_1.gcode"
    g.write_text("T3\n; CP TOOLCHANGE START\nT1\n; CP TOOLCHANGE START\nT3\n; CP TOOLCHANGE START\n"
                 "; filament used [g] = 0.00, 7.77, 11.16, 66.00\n; total filament used [g] = 84.92\n"
                 "; total filament change = 2\n; estimated printing time (normal mode) = 5h 30m 2s\n")
    info = parse_gcode(g)
    assert info["cambios_de_cabezal"] == 2 and info["segundos"] == 19802
    assert info["gramos_por_filamento"] == [0.0, 7.77, 11.16, 66.0] and info["cabezales_usados"] == [2, 4]


def test_parse_gcode_counts_per_layer_tool_changes(tmp_path):
    # custom_gcode_per_layer changes are missing from "; total filament change" (U1 dialect: bare T<n>,
    # the start sequence selects the first tool more than once).
    g = tmp_path / "plate_1.gcode"
    g.write_text("PRINT_START\nT1\nM104 S0 T0 A0\nT1\n;LAYER_CHANGE\n;Z:0.2\nT1\nG1 X1 E1\nT3\n"
                 "SM_PRINT_PREEXTRUDE_FILAMENT INDEX=3\n;LAYER_CHANGE\n;Z:0.4\nT2\nT3\nT1\n"
                 "; filament used [g] = 0.00, 1.0, 2.0, 3.0\n; total filament change = 0\n")
    info = parse_gcode(g)
    assert info["cambios_de_cabezal"] == 4 and info["cabezales_usados"] == [2, 3, 4]


def test_parse_gcode_keeps_reported_total_when_larger(tmp_path):
    g = tmp_path / "plate_1.gcode"
    g.write_text("T0\n;LAYER_CHANGE\n;Z:0.2\nG1 X1 E1\n; total filament change = 3\n")
    assert parse_gcode(g)["cambios_de_cabezal"] == 3

def test_cost_uses_the_price_of_each_material(cfg):
    cfg.precios_kg = {"PLA": 50000.0, "PETG": 60000.0}
    c = cost_breakdown(cfg, 3600, {1: 100.0, 4: 100.0}, materiales={1: "PETG", 4: "pla"})
    assert c["costo_material_tanda"] == 11000
    assert [(m["cabezal"], m["material"], m["precio_kg"], m["costo"]) for m in c["material"]] == [
        (1, "PETG", 60000.0, 6000), (4, "PLA", 50000.0, 5000)]


def test_cost_falls_back_to_the_head_price_for_unknown_materials(cfg):
    cfg.precios_kg = {"PLA": 50000.0}
    c = cost_breakdown(cfg, 3600, {2: 100.0}, materiales={2: "ASA"})
    assert c["costo_material_tanda"] == round(100 / 1000 * cfg.head(2).precio_kg)


def test_cost_without_price_table_is_unchanged(cfg):
    c = cost_breakdown(cfg, 3600, {4: 100.0})
    assert c["costo_material_tanda"] == round(100 / 1000 * cfg.head(4).precio_kg)


def test_config_reads_prices_per_material(tmp_path):
    from quinde_u1_mcp.config import load_config

    p = tmp_path / "config.toml"
    p.write_text("[precios_kg]\nPLA = 50000\npetg = 60000\n", encoding="utf-8")
    assert load_config(p).precios_kg == {"PLA": 50000.0, "PETG": 60000.0}


def test_costear_prices_each_head_with_the_material_of_the_gcode(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    cfg.precios_kg = {"PLA": 50000.0, "PETG": 60000.0}
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    g = tmp_path / "plate_1.gcode"
    g.write_text("; filament used [g] = 100.00, 0.00, 0.00, 100.00\n; filament_type = PETG;PLA;PLA;PLA\n"
                 "; estimated printing time (normal mode) = 1h\n")
    c = server.costear(ruta_gcode=str(g))
    assert c["costo_material_tanda"] == 11000

def test_costear_from_gcode_without_price_table_keeps_the_previous_rows(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    g = tmp_path / "plate_1.gcode"
    g.write_text("; filament used [g] = 100.00, 0.00, 0.00, 0.00\n; filament_type = PETG;PLA;PLA;PLA\n"
                 "; estimated printing time (normal mode) = 1h\n")
    rows = server.costear(ruta_gcode=str(g))["material"]
    assert rows == [{"cabezal": 1, "color": cfg.head(1).color, "gramos": 100.0, "costo": round(100 / 1000 * cfg.head(1).precio_kg)}]

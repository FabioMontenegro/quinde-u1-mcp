"""Slicing orchestration: multi-plate split (S2) and prime-tower crash retry (S4), without the real CLI."""

import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from quinde_u1_mcp import slicer
from quinde_u1_mcp.threemf import Project

CRASH = 3221225477  # 0xC0000005 as Windows reports it (unsigned 32-bit)

HDR = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
       'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n <resources>\n')


def _cube_xml(oid, x0, s):
    v = [(x0 + dx * s, dy * s, dz * s) for dz in (0, 1) for dy in (0, 1) for dx in (0, 1)]
    f = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
         (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
    out = [f'  <object id="{oid}" type="model">\n   <mesh>\n    <vertices>\n']
    out += [f'     <vertex x="{a}" y="{b}" z="{c}"/>\n' for a, b, c in v]
    out += ['    </vertices>\n    <triangles>\n']
    out += [f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in f]
    out.append('    </triangles>\n   </mesh>\n  </object>\n')
    return "".join(out)


def _project(path: Path, plates):
    """Write a 3MF. ``plates`` is a list of plates; each plate is a list of (name, part extruders)."""
    meshes, objects, items, ms = [], [], [], ['<?xml version="1.0" encoding="UTF-8"?>\n<config>\n']
    plate_xml = []
    mesh_id, obj_id = 1, 100
    for pnum, objs in enumerate(plates, start=1):
        insts = []
        for name, extruders in objs:
            comps, parts = [], []
            for ext in extruders:
                meshes.append(_cube_xml(mesh_id, 25 * (len(parts)), 10))
                comps.append(f'    <component p:path="/3D/Objects/o.model" objectid="{mesh_id}" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n')
                parts.append(f'    <part id="{mesh_id}" subtype="normal_part"><metadata key="name" value="{name}-{ext}"/>'
                             f'<metadata key="extruder" value="{ext}"/></part>\n')
                mesh_id += 1
            objects.append(f'  <object id="{obj_id}" type="model">\n   <components>\n{"".join(comps)}   </components>\n  </object>\n')
            items.append(f'  <item objectid="{obj_id}" transform="1 0 0 0 1 0 0 0 1 {100 + 300 * (pnum - 1)} 100 0" printable="1" />\n')
            ms.append(f'  <object id="{obj_id}">\n    <metadata key="name" value="{name}"/>\n    <metadata key="extruder" value="{extruders[0]}"/>\n'
                      + "".join(parts) + '  </object>\n')
            insts.append(f'<model_instance><metadata key="object_id" value="{obj_id}"/><metadata key="instance_id" value="0"/></model_instance>')
            obj_id += 1
        plate_xml.append(f'  <plate><metadata key="plater_id" value="{pnum}"/>{"".join(insts)}</plate>\n')
    ms += plate_xml + ["</config>\n"]
    objfile = HDR + "".join(meshes) + ' </resources>\n <build/>\n</model>\n'
    model = HDR + "".join(objects) + ' </resources>\n <build>\n' + "".join(items) + ' </build>\n</model>\n'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        z.writestr("3D/3dmodel.model", model)
        z.writestr("3D/Objects/o.model", objfile)
        z.writestr("Metadata/model_settings.config", "".join(ms))
        z.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#FFFFFF", "#000000"]}))
    return path


@pytest.fixture
def fake_cli(cfg, tmp_path, monkeypatch):
    """Replace ``_run_orca``. Each call records what the CLI would see; exit codes come from ``codes``."""
    exe = tmp_path / "snapmaker-orca.exe"
    exe.write_text("")
    cfg.orca_exe = str(exe)
    state = {"calls": [], "codes": []}

    def run(exe_, project, plate, outdir, timeout, no_check):
        proj = Project(project)
        names = {o.name for o in proj.objects.values()}
        ps = json.loads(zipfile.ZipFile(project).read("Metadata/project_settings.config"))
        state["calls"].append({"project": Path(project), "plate": plate, "plates": [pl["id"] for pl in proj.plates],
                               "objects": names, "tower": ps.get("enable_prime_tower"), "ps": ps})
        rc = state["codes"].pop(0) if state["codes"] else 0
        if rc == 0:
            grams = 10.0 * len(state["calls"])
            (Path(outdir) / "plate_1.gcode").write_text(
                f"; estimated printing time (normal mode) = 1m 0s\n; filament used [g] = {grams}, 0.00\n", encoding="utf-8")
        return subprocess.CompletedProcess([], rc, "", ""), sorted(Path(outdir).glob("plate_*.gcode"))

    monkeypatch.setattr(slicer, "_run_orca", run)
    return state


def test_multi_plate_all_slices_each_plate_separately(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "tres.3mf", [[("A", [1])], [("B", [1])], [("C", [2])]])
    res = slicer.slice_orca(cfg, src, plate=0, outdir=tmp_path / "o")
    calls = fake_cli["calls"]
    assert len(calls) == 3
    assert [c["plate"] for c in calls] == [1, 1, 1]
    assert all(c["project"] != src.resolve() and c["plates"] == [1] for c in calls)
    assert [c["objects"] for c in calls] == [{"A"}, {"B"}, {"C"}]
    assert res["ok"] and res["exacto"] is True
    assert [p["placa"] for p in res["placas"]] == [1, 2, 3]
    assert [p["gramos_total"] for p in res["placas"]] == [10.0, 20.0, 30.0]
    files = [Path(p["archivo"]) for p in res["placas"]]
    assert len(set(files)) == 3 and all(f.exists() and f.parent == tmp_path / "o" for f in files)


def test_multi_plate_specific_plate(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "tres.3mf", [[("A", [1])], [("B", [1])], [("C", [2])]])
    res = slicer.slice_orca(cfg, src, plate=3, outdir=tmp_path / "o")
    assert [(c["plate"], c["objects"]) for c in fake_cli["calls"]] == [(1, {"C"})]
    assert res["ok"] and [p["placa"] for p in res["placas"]] == [3]


def test_multi_plate_unknown_plate(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "tres.3mf", [[("A", [1])], [("B", [1])], [("C", [2])]])
    res = slicer.slice_orca(cfg, src, plate=7, outdir=tmp_path / "o")
    assert res["ok"] is False and "7" in res["motivo"] and not fake_cli["calls"]


def test_plate_one_keeps_the_original_project(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "tres.3mf", [[("A", [1])], [("B", [1])], [("C", [2])]])
    res = slicer.slice_orca(cfg, src, plate=1, outdir=tmp_path / "o")
    assert [(c["project"], c["plate"]) for c in fake_cli["calls"]] == [(src.resolve(), 1)]
    assert res["ok"] and [p["placa"] for p in res["placas"]] == [1]


def test_single_plate_project_keeps_the_original_project(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "una.3mf", [[("A", [1])]])
    res = slicer.slice_orca(cfg, src, plate=0, outdir=tmp_path / "o")
    assert [(c["project"], c["plate"]) for c in fake_cli["calls"]] == [(src.resolve(), 0)]
    assert res["ok"] and res["exacto"] is True and "motivo" not in res["placas"][0]


def test_tower_crash_retries_without_tower_on_multi_head_plate(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "frente.3mf", [[("Frente", [1, 2])]])
    fake_cli["codes"] = [CRASH, 0]
    res = slicer.slice_orca(cfg, src, plate=1, outdir=tmp_path / "o")
    calls = fake_cli["calls"]
    assert len(calls) == 2 and calls[0]["project"] == src.resolve()
    assert calls[1]["project"] != src.resolve() and calls[1]["plate"] == 1
    assert calls[1]["tower"] in ("0", ["0"])
    assert res["ok"] and res["exacto"] is False
    pl = res["placas"][0]
    assert pl["placa"] == 1 and pl["exacto"] is False and pl["motivo"] == "estimación sin torre de purga"
    assert Path(pl["archivo"]).parent == tmp_path / "o"
    assert any("torre de purga" in a for a in res["avisos"])


def test_tower_crash_on_single_head_plate_does_not_retry(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "mono.3mf", [[("Mono", [1])]])
    fake_cli["codes"] = [CRASH]
    res = slicer.slice_orca(cfg, src, plate=1, outdir=tmp_path / "o")
    assert len(fake_cli["calls"]) == 1
    assert res["ok"] is False and res["codigo_salida"] == -1073741819


def test_tower_crash_retry_inside_multi_plate_split(cfg, tmp_path, fake_cli):
    src = _project(tmp_path / "dos.3mf", [[("A", [1])], [("B", [1, 2])]])
    fake_cli["codes"] = [0, CRASH, 0]
    res = slicer.slice_orca(cfg, src, plate=0, outdir=tmp_path / "o")
    assert [c["objects"] for c in fake_cli["calls"]] == [{"A"}, {"B"}, {"B"}]
    assert res["ok"] and res["exacto"] is False
    assert [(p["placa"], p.get("exacto", True)) for p in res["placas"]] == [(1, True), (2, False)]


@pytest.mark.parametrize("estimated", [False, True])
def test_batch_comparison_flags_rows_sliced_without_the_tower(monkeypatch, tmp_path, estimated):
    from quinde_u1_mcp import server

    placa = {"placa": 1, "segundos": 600, "tiempo": "10 min", "gramos_total": 5.0, "gramos_por_cabezal": {"1": 5.0},
             "cambios_de_cabezal": 2, "archivo": "plate_1.gcode"}
    if estimated:
        placa.update(exacto=False, motivo="estimación sin torre de purga")
    monkeypatch.setattr(server, "prepare_for_u1", lambda *a, **k: {"avisos": []})
    monkeypatch.setattr(server, "slice_orca", lambda *a, **k: {"ok": True, "placas": [placa]})
    monkeypatch.setattr(server, "_out_path", lambda ruta, suf: tmp_path / f"x{suf}.3mf")
    (row,) = server.comparar_tandas("m.3mf", "pieza", cantidades=[1])["comparacion"]
    if estimated:
        assert (row["exacto"], row["motivo"]) == (False, "estimación sin torre de purga")
    else:
        assert "exacto" not in row and "motivo" not in row  # exact rows keep their previous shape

def _single_plate_with(tmp_path, ps):
    from quinde_u1_mcp.threemf import Project as _P  # noqa: F401  (keeps the fixture style)

    src = tmp_path / "bambu.3mf"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("3D/3dmodel.model", '<?xml version="1.0"?><model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources/><build/></model>')
        z.writestr("Metadata/project_settings.config", json.dumps(ps))
    return src


def test_slicing_a_raw_3mf_fixes_values_the_cli_rejects(cfg, tmp_path, fake_cli):
    src = _single_plate_with(tmp_path, {"printer_model": "Snapmaker U1", "wall_filament": "0", "sparse_infill_filament": "0",
                                        "solid_infill_filament": "0", "tree_support_wall_count": "-1", "layer_height": "0.2"})
    before = src.read_bytes()
    res = slicer.slice_orca(cfg, src, outdir=tmp_path / "out")
    sent = fake_cli["calls"][0]
    assert sent["project"] != src.resolve()
    assert [sent["ps"][k] for k in ("wall_filament", "sparse_infill_filament", "solid_infill_filament")] == ["1", "1", "1"]
    assert sent["ps"]["tree_support_wall_count"] == "0" and sent["ps"]["layer_height"] == "0.2"
    assert any("wall_filament" in a and "tree_support_wall_count" in a for a in res["avisos"])
    assert src.read_bytes() == before


def test_slicing_a_valid_3mf_sends_the_file_as_is(cfg, tmp_path, fake_cli):
    src = _single_plate_with(tmp_path, {"printer_model": "Snapmaker U1", "wall_filament": "1", "tree_support_wall_count": "0"})
    res = slicer.slice_orca(cfg, src, outdir=tmp_path / "out")
    assert fake_cli["calls"][0]["project"] == src.resolve()
    assert not any("wall_filament" in a for a in res["avisos"])

def test_fixed_copy_is_removed_and_the_warning_survives_a_failure(cfg, tmp_path, fake_cli):
    src = _single_plate_with(tmp_path, {"printer_model": "Snapmaker U1", "wall_filament": "0"})
    fake_cli["codes"] = [-51 & 0xFFFFFFFF, -51 & 0xFFFFFFFF]
    res = slicer.slice_orca(cfg, src, outdir=tmp_path / "out")
    assert res["ok"] is False
    assert any("wall_filament 0 → 1" in a for a in res.get("avisos", []))
    assert not list(cfg.work_dir.glob("quinde_u1_mcp_fix_*"))


def test_fixed_copy_is_removed_after_a_successful_slice(cfg, tmp_path, fake_cli):
    src = _single_plate_with(tmp_path, {"printer_model": "Snapmaker U1", "wall_filament": "0"})
    assert slicer.slice_orca(cfg, src, outdir=tmp_path / "out")["ok"]
    assert not list(cfg.work_dir.glob("quinde_u1_mcp_fix_*"))

def test_a_rejected_no_check_retry_keeps_the_original_failure(cfg, tmp_path, fake_cli):
    src = _single_plate_with(tmp_path, {"printer_model": "Snapmaker U1"})
    fake_cli["codes"] = [-51 & 0xFFFFFFFF, -2 & 0xFFFFFFFF]
    res = slicer.slice_orca(cfg, src, outdir=tmp_path / "out")
    assert res["ok"] is False and res["codigo_salida"] == -51
    assert any("--no_check" in a for a in res.get("avisos", []))

def test_a_3mf_for_another_printer_is_prepared_for_the_u1_before_slicing(cfg, sample_3mf, tmp_path, fake_cli):
    before = sample_3mf.read_bytes()
    res = slicer.slice_orca(cfg, sample_3mf, outdir=tmp_path / "out")
    assert res["ok"]
    assert all(c["ps"].get("printer_model") == "Snapmaker U1" for c in fake_cli["calls"])
    assert any("Bambu Lab P1S" in a and "preparar_para_u1" in a for a in res["avisos"])
    assert sample_3mf.read_bytes() == before


def test_preparing_one_plate_keeps_its_number(cfg, sample_3mf, tmp_path, fake_cli):
    res = slicer.slice_orca(cfg, sample_3mf, plate=2, outdir=tmp_path / "out")
    assert [p["placa"] for p in res["placas"]] == [2]
    assert fake_cli["calls"][0]["objects"] == {"Patas"}


def test_plate_one_of_a_multi_plate_bambu_project_is_prepared_not_sent_raw(cfg, sample_3mf, tmp_path, fake_cli):
    # the raw Bambu file used to go to the CLI as is with plate 1 and fail with -18
    res = slicer.slice_orca(cfg, sample_3mf, plate=1, outdir=tmp_path / "out")
    assert res["ok"]
    [call] = fake_cli["calls"]
    assert call["project"] != sample_3mf.resolve()
    assert call["ps"].get("printer_model") == "Snapmaker U1"
    assert (call["plate"], call["plates"], call["objects"]) == (1, [1], {"Cuerpo"})
    assert [p["placa"] for p in res["placas"]] == [1]
    assert any("Bambu Lab P1S" in a for a in res["avisos"])

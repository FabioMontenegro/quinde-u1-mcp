import json
import zipfile

from lxml import etree
from shapely.geometry import box

from quinde_u1_mcp.prepare import BED, GAP_PIEZAS, GAP_TORRE, TOWER_D, TOWER_W, prepare_for_u1
from quinde_u1_mcp.threemf import Project


CUSTOM_GCODE = """<?xml version="1.0" encoding="utf-8"?>
<custom_gcodes_per_layer>
<plate>
<plate_info id="1"/>
<layer top_z="2" type="2" extruder="2" color="#000000" extra="" gcode="tool_change"/>
<mode value="MultiAsSingle"/>
</plate>
<plate>
<plate_info id="2"/>
<layer top_z="1" type="2" extruder="2" color="#000000" extra="" gcode="tool_change"/>
<layer top_z="3" type="0" extruder="1" color="" extra="" gcode="M117 hola"/>
<mode value="MultiAsSingle"/>
</plate>
</custom_gcodes_per_layer>
"""


def _with_custom_gcode(src, tmp_path):
    dst = tmp_path / "cg.3mf"
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
        for item in zi.infolist():
            zo.writestr(item, zi.read(item.filename))
        zo.writestr("Metadata/custom_gcode_per_layer.xml", CUSTOM_GCODE)
    return dst


def test_prepare_remaps_layer_tool_changes_to_heads_and_plates(sample_3mf, cfg, tmp_path):
    # MakerWorld models change filament at a height (e.g. white base, black on top); the change must follow
    # the color map and the plate renumbering, or the U1 prints that part with the wrong head.
    out = tmp_path / "out.3mf"
    prepare_for_u1(_with_custom_gcode(sample_3mf, tmp_path), out, cfg, color_map={1: 3, 2: 4}, placas=[2])
    xml = zipfile.ZipFile(out).read("Metadata/custom_gcode_per_layer.xml").decode()
    assert xml.count("<plate>") == 1 and '<plate_info id="1"' in xml  # old plate 2 is now plate 1
    assert 'top_z="1"' in xml and 'top_z="2"' not in xml  # changes of the dropped plate are gone
    assert 'type="2" extruder="4" color="#000000"' in xml  # filament 2 -> head 4 (black)
    assert 'gcode="M117 hola"' in xml  # other custom G-code is kept


def test_prepare_maps_colors_and_plates(sample_3mf, cfg, tmp_path):
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, color_map={1: 4, 2: 1})
    assert rep["triangulos_pintados_reasignados"] == 3
    q = Project(out)
    # extrusores de objeto y partes reasignados
    assert q.objects["10"].extruder == 4
    assert [p.extruder for p in q.objects["10"].parts] == [4, 1]
    # pintura: estado 2 -> 1 ("8" -> "4"), estado 3 se mantiene
    states = list(q.paint_states().values())[0]
    assert states.get(1) == 2 and states.get(3) == 1 and 2 not in states
    # dos placas, la 2 desplazada 324 mm
    assert len(q.plates) == 2
    xs = {it.objectid: it.transform[0, 3] for it in q.items}
    assert xs["11"] > 324
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["printer_model"] == "Snapmaker U1"
    assert ps["wall_filament"] == "1" and ps["solid_infill_filament"] == "1" and ps["sparse_infill_filament"] == "1"
    assert ps["layer_height"] == "0.16"  # se conserva el del diseñador
    assert ps["support_top_z_distance"] == "0.2"  # política U1
    assert ps["seam_position"] == "back"
    assert ps["enable_prime_tower"] == "1"
    assert ps["skirt_loops"] == "0"
    assert ps["wipe_tower_wall_type"] == "rectangle" and ps["wipe_tower_extra_spacing"] == "100%"
    # torre de la placa 1 a >= 25 mm de la pieza
    tx, ty = float(ps["wipe_tower_x"][0]), float(ps["wipe_tower_y"][0])
    v = q.object_world_vertices("10", q.items[0].transform)
    piece = box(v[:, 0].min(), v[:, 1].min(), v[:, 0].max(), v[:, 1].max())
    assert box(tx, ty, tx + TOWER_W, ty + TOWER_D).distance(piece) >= GAP_TORRE - 0.01
    assert rep["licencia"]["permite_venta"] is False


def test_prepare_writes_one_adhesiveness_category_per_filament(sample_3mf, cfg, tmp_path):
    # Snapmaker Orca 2.4.1 drops prime-tower tool changes when this list is shorter than the filament count
    # (Snapmaker/OrcaSlicer#1130, #1124).
    out = tmp_path / "out.3mf"
    prepare_for_u1(sample_3mf, out, cfg, color_map={1: 4, 2: 1})
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_adhesiveness_category"] == ["100"] * len(ps["filament_colour"])


def test_keep_plate_scale_and_copies(sample_3mf, cfg, tmp_path):
    out = tmp_path / "x.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, placas=[1], escala=0.5, copias={"Cuerpo": 3})
    q = Project(out)
    assert len(q.plates) == 1 and len(q.items) == 3
    v = q.object_world_vertices("10", q.items[0].transform)
    assert abs((v[:, 2].max() - v[:, 2].min()) - 12.5) < 1e-6 and abs(v[:, 2].min()) < 1e-6
    assert "3D/Objects/object_1.model" in zipfile.ZipFile(out).namelist()
    assert rep["placas"][0]["objetos"] == ["Cuerpo"] * 3


CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
PROD = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"


def _model_objects(out):
    """Objects of the output 3dmodel.model as {id: (uuid, [(component path, component objectid)])}."""
    root = etree.fromstring(zipfile.ZipFile(out).read("3D/3dmodel.model"))
    objs = {}
    for o in root.iter(CORE + "object"):
        comps = [(c.get(PROD + "path"), c.get("objectid")) for c in o.iter(CORE + "component")]
        objs[o.get("id")] = (o.get(PROD + "UUID"), comps)
    items = [it.get("objectid") for it in root.iter(CORE + "item")]
    return objs, items


def _settings(out):
    return etree.fromstring(zipfile.ZipFile(out).read("Metadata/model_settings.config"))


def _with_object_setting(src, tmp_path):
    # the designer's per-object setting must travel with every copy
    dst = tmp_path / "os.3mf"
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
        for item in zi.infolist():
            data = zi.read(item.filename)
            if item.filename == "Metadata/model_settings.config":
                data = data.replace(b'<metadata key="name" value="Cuerpo"/>',
                                    b'<metadata key="name" value="Cuerpo"/>\n    <metadata key="sparse_infill_pattern" value="honeycomb"/>')
            zo.writestr(item, data)
    return dst


def test_copies_are_independent_objects_sharing_the_mesh(sample_3mf, cfg, tmp_path):
    # Instances (instance_id > 0) of one object make the Orca CLI ignore the per-layer color change;
    # copies must be new objects (new id and UUID) that point at the same component meshes.
    out = tmp_path / "c.3mf"
    prepare_for_u1(sample_3mf, out, cfg, placas=[1], copias={"Cuerpo": 2})
    objs, items = _model_objects(out)
    assert len(objs) == 2 and "10" in objs
    (id_a, (uuid_a, comps_a)), (id_b, (uuid_b, comps_b)) = sorted(objs.items())
    assert id_a != id_b and uuid_a != uuid_b
    assert comps_a == comps_b == [("/3D/Objects/object_1.model", "1"), ("/3D/Objects/object_1.model", "2")]
    assert sorted(items) == sorted(objs)  # one build item per copy, never two items of the same object


def test_copies_have_their_own_model_settings_block(sample_3mf, cfg, tmp_path):
    out = tmp_path / "c.3mf"
    prepare_for_u1(_with_object_setting(sample_3mf, tmp_path), out, cfg, placas=[1], copias={"Cuerpo": 2},
                   color_map={1: 3, 2: 4})
    blocks = {o.get("id"): o for o in _settings(out).iterfind("object")}
    assert len(blocks) == 2

    def summary(el):
        md = {m.get("key"): m.get("value") for m in el.iterfind("metadata")}
        parts = [(p.get("id"), p.get("subtype"), {m.get("key"): m.get("value") for m in p.iterfind("metadata")})
                 for p in el.iterfind("part")]
        return md, parts

    a, b = (summary(el) for el in blocks.values())
    assert a == b
    md, parts = a
    assert md["name"] == "Cuerpo" and md["extruder"] == "3" and md["sparse_infill_pattern"] == "honeycomb"
    assert [p[2]["extruder"] for p in parts] == ["3", "4"]


def test_copies_use_instance_zero_everywhere(sample_3mf, cfg, tmp_path):
    out = tmp_path / "c.3mf"
    prepare_for_u1(sample_3mf, out, cfg, copias={"Cuerpo": 3, "Patas": 2})
    root = _settings(out)
    insts = [{m.get("key"): m.get("value") for m in mi.iterfind("metadata")} for mi in root.iter("model_instance")]
    assert len(insts) == 5 and {i["instance_id"] for i in insts} == {"0"}
    assert len({i["object_id"] for i in insts}) == 5
    asm = list(root.iter("assemble_item"))
    assert len(asm) == 5 and {a.get("instance_id") for a in asm} == {"0"}
    objs, items = _model_objects(out)
    assert len(items) == len(set(items)) == 5 and set(items) == set(objs)


def test_copies_stay_on_the_plate_of_the_layer_color_change(sample_3mf, cfg, tmp_path):
    out = tmp_path / "c.3mf"
    prepare_for_u1(_with_custom_gcode(sample_3mf, tmp_path), out, cfg, placas=[2], copias={"Patas": 2},
                   color_map={1: 3, 2: 4})
    xml = zipfile.ZipFile(out).read("Metadata/custom_gcode_per_layer.xml").decode()
    assert xml.count("<plate>") == 1 and '<plate_info id="1"' in xml
    assert 'type="2" extruder="4"' in xml
    plates = list(_settings(out).iter("plate"))
    assert len(plates) == 1
    pmd = {m.get("key"): m.get("value") for m in plates[0].iterfind("metadata")}
    assert pmd["plater_id"] == "1"
    insts = [{m.get("key"): m.get("value") for m in mi.iterfind("metadata")} for mi in plates[0].iter("model_instance")]
    assert len({i["object_id"] for i in insts}) == 2 and {i["instance_id"] for i in insts} == {"0"}


def test_copies_are_placed_inside_the_bed_without_overlap(sample_3mf, cfg, tmp_path):
    out = tmp_path / "c.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, placas=[1], copias={"Cuerpo": 4})
    assert rep["avisos"] == [] and rep["placas"][0]["objetos"] == ["Cuerpo"] * 4
    q = Project(out)
    boxes = []
    for it in q.items:
        v = q.object_world_vertices(it.objectid, it.transform)
        assert len(v) and abs(v[:, 2].min()) < 1e-6
        b = box(v[:, 0].min(), v[:, 1].min(), v[:, 0].max(), v[:, 1].max())
        assert box(*BED).contains(b)
        boxes.append(b)
    assert len(boxes) == 4
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            assert boxes[i].distance(boxes[j]) >= GAP_PIEZAS - 0.01


def test_move_to_plate(sample_3mf, cfg, tmp_path):
    out = tmp_path / "m.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, mover_a_placa={"Patas": 1})
    assert len(rep["placas"]) == 1 and sorted(rep["placas"][0]["objetos"]) == ["Cuerpo", "Patas"]


def test_all_small():
    from shapely.geometry import box as _b
    from quinde_u1_mcp.prepare import _all_small
    assert _all_small({1: [("1", None, _b(0, 0, 34, 25), 40.0)]})
    assert not _all_small({1: [("1", None, _b(0, 0, 34, 25), 40.0), ("2", None, _b(0, 0, 80, 25), 10.0)]})
    assert not _all_small({})

def _u1_petg_project(sample_3mf, tmp_path):
    """The sample project re-saved as a U1 project with a user PETG profile on filaments 1 and 2."""
    from quinde_u1_mcp.prepare import u1_template

    ps = u1_template()
    ps["filament_settings_id"] = ["PETG Elegoo U1", "PETG Elegoo U1 lento", "Snapmaker PLA SnapSpeed @U1", "Snapmaker PLA SnapSpeed @U1"]
    ps["filament_type"] = ["PETG", "PETG", "PLA", "PLA"]
    ps["nozzle_temperature"] = ["250", "245", "220", "220"]
    ps["nozzle_temperature_initial_layer"] = ["255", "250", "220", "220"]
    ps["hot_plate_temp"] = ["80", "75", "65", "65"]
    ps["filament_max_volumetric_speed"] = ["11", "9", "20", "20"]
    ps["filament_adhesiveness_category"] = ["300", "300", "100", "100"]
    ps["different_settings_to_system"] = ["layer_height", "nozzle_temperature;hot_plate_temp", "nozzle_temperature", "", "", ""]
    ps["layer_height"] = "0.16"
    src = tmp_path / "u1_petg.3mf"
    with zipfile.ZipFile(sample_3mf) as zin, zipfile.ZipFile(src, "w") as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            if it.filename == "Metadata/project_settings.config":
                data = json.dumps(ps).encode()
            zout.writestr(it, data)
    return src


def test_prepare_keeps_the_filament_profiles_of_a_u1_project(sample_3mf, cfg, tmp_path):
    src = _u1_petg_project(sample_3mf, tmp_path)
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(src, out, cfg, color_map={1: 1, 2: 2})
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_settings_id"][:2] == ["PETG Elegoo U1", "PETG Elegoo U1 lento"]
    assert ps["filament_type"][:2] == ["PETG", "PETG"]
    assert ps["nozzle_temperature"][:2] == ["250", "245"]
    assert ps["nozzle_temperature_initial_layer"][:2] == ["255", "250"]
    assert ps["hot_plate_temp"][:2] == ["80", "75"]
    assert ps["filament_max_volumetric_speed"][:2] == ["11", "9"]
    assert ps["filament_adhesiveness_category"] == ["300", "300", "100", "100"]
    assert ps["different_settings_to_system"][1:3] == ["hot_plate_temp;nozzle_temperature", "nozzle_temperature"]
    assert rep["perfiles_filamento"]["cabezal 1"] == "PETG Elegoo U1 (PETG)"


def test_filament_profiles_move_with_the_head_map(sample_3mf, cfg, tmp_path):
    from quinde_u1_mcp.prepare import u1_template

    src = _u1_petg_project(sample_3mf, tmp_path)
    out = tmp_path / "out.3mf"
    prepare_for_u1(src, out, cfg, color_map={1: 4, 2: 1})
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_settings_id"][3] == "PETG Elegoo U1" and ps["filament_settings_id"][0] == "PETG Elegoo U1 lento"
    assert ps["nozzle_temperature"][3] == "250" and ps["nozzle_temperature"][0] == "245"
    assert ps["hot_plate_temp"][3] == "80" and ps["hot_plate_temp"][0] == "75"
    # head settings do not follow the filament
    assert ps["nozzle_diameter"] == u1_template()["nozzle_diameter"]
    assert ps["retraction_length"] == u1_template()["retraction_length"]

def test_heads_without_a_source_filament_keep_the_template_profile(sample_3mf, cfg, tmp_path):
    src = _u1_petg_project(sample_3mf, tmp_path)
    out = tmp_path / "out.3mf"
    prepare_for_u1(src, out, cfg, color_map={1: 3, 2: 3, 3: 3, 4: 3})
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_settings_id"][2] == "PETG Elegoo U1"
    assert ps["filament_settings_id"][0] == "Snapmaker PLA SnapSpeed @U1"
    assert ps["filament_adhesiveness_category"] == ["100", "100", "300", "100"]

def _xy_by_object(path):
    q = Project(path)
    return {it.objectid: (round(float(it.transform[0, 3]), 3), round(float(it.transform[1, 3]), 3)) for it in q.items}


def test_u1_project_keeps_the_positions_when_everything_fits(sample_3mf, cfg, tmp_path):
    src = _u1_petg_project(sample_3mf, tmp_path)
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(src, out, cfg, color_map={1: 1, 2: 2})
    assert _xy_by_object(out) == _xy_by_object(src)
    assert not any("no caben" in a for a in rep["avisos"])


def test_conservar_posiciones_false_rearranges_a_u1_project(sample_3mf, cfg, tmp_path):
    src = _u1_petg_project(sample_3mf, tmp_path)
    out = tmp_path / "out.3mf"
    prepare_for_u1(src, out, cfg, color_map={1: 1, 2: 2}, conservar_posiciones=False)
    assert _xy_by_object(out) != _xy_by_object(src)


def test_positions_are_rearranged_when_copies_are_added(sample_3mf, cfg, tmp_path):
    src = _u1_petg_project(sample_3mf, tmp_path)
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(src, out, cfg, color_map={1: 1, 2: 2}, copias={"Cuerpo": 2})
    assert any("conservar_posiciones" in a for a in rep["avisos"])
    xs = sorted(xy for oid, xy in _xy_by_object(out).items() if oid not in ("11",))
    assert len(set(xs)) == len(xs)  # the copy does not sit on top of the original


def test_non_u1_project_is_still_rearranged_by_default(sample_3mf, cfg, tmp_path):
    out = tmp_path / "out.3mf"
    prepare_for_u1(sample_3mf, out, cfg, color_map={1: 4, 2: 1})
    assert _xy_by_object(out) != _xy_by_object(sample_3mf)

def test_report_says_the_original_number_of_each_plate(sample_3mf, cfg, tmp_path):
    rep = prepare_for_u1(sample_3mf, tmp_path / "out.3mf", cfg, color_map={1: 4, 2: 1}, placas=[2])
    assert [(p["placa"], p["placa_original"]) for p in rep["placas"]] == [(1, 2)]

def test_prepare_drops_every_stale_plate_thumbnail(sample_3mf, cfg, tmp_path):
    src = tmp_path / "con_miniaturas.3mf"
    with zipfile.ZipFile(sample_3mf) as zin, zipfile.ZipFile(src, "w") as zout:
        for it in zin.infolist():
            zout.writestr(it, zin.read(it.filename))
        for n in ("plate_2.png", "plate_2_small.png", "plate_no_light_2.png", "top_2.png", "pick_2.png"):
            zout.writestr(f"Metadata/{n}", b"png")
    out = tmp_path / "out.3mf"
    prepare_for_u1(src, out, cfg, color_map={1: 4, 2: 1}, placas=[2])
    left = [n for n in zipfile.ZipFile(out).namelist() if n.endswith(".png")]
    assert not any("_2" in n for n in left), left


# ------------------------------------------------------------ footprint packing (shelf packing fails)
def _prism(tri, h=5.0):
    """Triangular prism over the XY triangle ``tri``: vertices and faces."""
    v = [(x, y, 0.0) for x, y in tri] + [(x, y, h) for x, y in tri]
    f = [(0, 2, 1), (3, 4, 5), (0, 1, 4), (0, 4, 3), (1, 2, 5), (1, 5, 4), (2, 0, 3), (2, 3, 5)]
    return v, f


def _triangles_3mf(tmp_path, tris, extruders=None):
    """Non-U1 project with one plate holding one triangular prism per entry of ``tris`` (named T1, T2...)."""
    extruders = extruders or [1] * len(tris)
    hdr = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
           'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n <resources>\n')
    meshes, objs, items, ms_objs, insts = [], [], [], [], []
    for i, tri in enumerate(tris, start=1):
        v, f = _prism(tri)
        s = [f'  <object id="{i}" p:UUID="0000{i}-0000" type="model">\n   <mesh>\n    <vertices>\n']
        s += [f'     <vertex x="{a}" y="{b}" z="{c}"/>\n' for a, b, c in v]
        s += ['    </vertices>\n    <triangles>\n'] + [f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in f]
        s.append('    </triangles>\n   </mesh>\n  </object>\n')
        meshes.append("".join(s))
        oid = 100 + i
        objs.append(f'  <object id="{oid}" p:UUID="o{oid}" type="model">\n   <components>\n'
                    f'    <component p:path="/3D/Objects/object_1.model" objectid="{i}" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
                    '   </components>\n  </object>\n')
        items.append(f'  <item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1" />\n')
        e = extruders[i - 1]
        ms_objs.append(f'  <object id="{oid}"><metadata key="name" value="T{i}"/><metadata key="extruder" value="{e}"/>'
                       f'<part id="{i}" subtype="normal_part"><metadata key="extruder" value="{e}"/></part></object>\n')
        insts.append(f'<model_instance><metadata key="object_id" value="{oid}"/><metadata key="instance_id" value="0"/></model_instance>')
    objfile = hdr + "".join(meshes) + ' </resources>\n <build/>\n</model>\n'
    model = hdr + "".join(objs) + ' </resources>\n <build>\n' + "".join(items) + ' </build>\n</model>\n'
    ms = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>\n' + "".join(ms_objs)
          + '  <plate><metadata key="plater_id" value="1"/>' + "".join(insts) + '</plate>\n</config>\n')
    ps = {"printer_model": "Bambu Lab P1S", "filament_colour": ["#111111", "#FFF144"]}
    path = tmp_path / "tri.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        z.writestr("3D/3dmodel.model", model)
        z.writestr("3D/Objects/object_1.model", objfile)
        z.writestr("Metadata/model_settings.config", ms)
        z.writestr("Metadata/project_settings.config", json.dumps(ps))
    return path


def _footprints(out):
    """{object id: (convex footprint in plate 1, 2x2 rotation part of its transform)}."""
    from shapely.geometry import MultiPoint

    q = Project(out)
    res = {}
    for it in q.items:
        v = q.object_world_vertices(it.objectid, it.transform)
        assert len(v) and abs(v[:, 2].min()) < 1e-6
        res[it.objectid] = (MultiPoint([tuple(p) for p in v[:, :2]]).convex_hull, it.transform[:2, :2].round(6).tolist())
    return res


def _assert_on_bed_apart(fp, gap=GAP_PIEZAS):
    hulls = [h for h, _ in fp.values()]
    for h in hulls:
        assert box(*BED).contains(h), h.bounds
    for i in range(len(hulls)):
        for j in range(i + 1, len(hulls)):
            assert hulls[i].distance(hulls[j]) >= gap - 0.01


BL = lambda s: [(0, 0), (s, 0), (0, s)]  # noqa: E731 - right angle at the bottom left
TR = lambda s: [(s, s), (0, s), (s, 0)]  # noqa: E731 - right angle at the top right


def test_footprint_packing_rotates_a_piece_when_the_boxes_do_not_fit(cfg, tmp_path):
    # two 250 mm right triangles: their boxes never fit side by side in 266 mm, their footprints do (one turned 180°)
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_triangles_3mf(tmp_path, [BL(250), BL(250)]), out, cfg)
    assert not any("no caben" in a for a in rep["avisos"]), rep["avisos"]
    fp = _footprints(out)
    _assert_on_bed_apart(fp)
    rots = sorted(r for _, r in fp.values())
    assert rots == [[[-1.0, 0.0], [0.0, -1.0]], [[1.0, 0.0], [0.0, 1.0]]]  # the printed model is turned, not only its hull
    rotated = "T1" if fp["101"][1][0][0] < 0 else "T2"
    msg = [a for a in rep["avisos"] if "huella real" in a]
    assert len(msg) == 1 and "giré" in msg[0] and f"{rotated} 180°" in msg[0], rep["avisos"]


def test_footprint_packing_without_rotation(cfg, tmp_path):
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_triangles_3mf(tmp_path, [BL(250), TR(250)]), out, cfg)
    fp = _footprints(out)
    _assert_on_bed_apart(fp)
    assert all(r == [[1.0, 0.0], [0.0, 1.0]] for _, r in fp.values())
    msg = [a for a in rep["avisos"] if "huella real" in a]
    assert len(msg) == 1 and "giré" not in msg[0] and not any("no caben" in a for a in rep["avisos"]), rep["avisos"]


def test_footprint_packing_keeps_room_for_the_prime_tower(cfg, tmp_path):
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_triangles_3mf(tmp_path, [BL(180), BL(180)], extruders=[1, 2]), out, cfg,
                         color_map={1: 1, 2: 2})
    assert any("huella real" in a for a in rep["avisos"]), rep["avisos"]
    assert not any("no caben" in a or "torre" in a for a in rep["avisos"]), rep["avisos"]
    fp = _footprints(out)
    _assert_on_bed_apart(fp)
    tx, ty = rep["placas"][0]["torre_purga"]
    tower = box(tx, ty, tx + TOWER_W, ty + TOWER_D)
    assert box(*BED).contains(tower)
    assert all(tower.distance(h) >= GAP_TORRE - 0.01 for h, _ in fp.values())


def test_pieces_that_do_not_fit_even_by_footprint_keep_the_old_warning(cfg, tmp_path):
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_triangles_3mf(tmp_path, [BL(250), BL(250), BL(250)]), out, cfg)
    assert any("no caben en la cama de 270 × 270" in a for a in rep["avisos"])
    assert not any("huella real" in a for a in rep["avisos"])


def test_shelf_packed_projects_do_not_move(sample_3mf, cfg, tmp_path):
    # pinned from the shelf packing before the footprint fallback existed: existing projects must not move
    def xyz(out):
        return [(it.objectid, [round(float(x), 4) for x in it.transform[:3, 3]]) for it in Project(out).items]

    out = tmp_path / "a.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, color_map={1: 4, 2: 1})
    assert xyz(out) == [("10", [160.5, 103.0, 0.0]), ("11", [487.0, 103.0, 0.0])]
    assert not any("huella real" in a for a in rep["avisos"])
    out = tmp_path / "b.3mf"
    prepare_for_u1(sample_3mf, out, cfg, placas=[1], copias={"Cuerpo": 4})
    assert xyz(out) == [("10", [108.0, 103.0, 0.0]), ("12", [143.0, 103.0, 0.0]),
                        ("13", [178.0, 103.0, 0.0]), ("14", [213.0, 103.0, 0.0])]

def test_prepared_3mf_is_marked_as_a_snapmaker_orca_project(sample_3mf, cfg, tmp_path):
    # With another Application the Snapmaker Orca CLI ignores the plates and moves objects to plates of its
    # own; with --slice 1 a moved object is silently dropped.
    out = tmp_path / "out.3mf"
    prepare_for_u1(sample_3mf, out, cfg, color_map={1: 4, 2: 1}, placas=[2])
    model = zipfile.ZipFile(out).read("3D/3dmodel.model").decode()
    assert '<metadata name="Application">Snapmaker_Orca-' in model
    assert '"Application">quinde' not in model


# ------------------------------------------------------------ deterministic output
_PREPARE_SCRIPT = """
import json, sys
from quinde_u1_mcp.config import load_config
from quinde_u1_mcp.prepare import prepare_for_u1
rep = prepare_for_u1(sys.argv[1], sys.argv[2], load_config(), color_map={1: 4, 2: 1})
print(json.dumps(list(rep["ajustes_cambiados"])))
"""


def _with_designer_settings(src, tmp_path):
    """The sample with a dozen process settings changed by the designer (different_settings_to_system)."""
    ps = json.loads(zipfile.ZipFile(src).read("Metadata/project_settings.config"))
    extra = {"bridge_speed": "30", "bridge_flow": "0.9", "brim_width": "4", "brim_object_gap": "0.2",
             "bottom_shell_thickness": "0.8", "detect_thin_wall": "1", "draft_shield": "enabled",
             "elefant_foot_compensation": "0.1", "default_acceleration": "5000", "bridge_angle": "30",
             "enable_arc_fitting": "1", "bottom_surface_pattern": "concentric"}
    ps.update(extra)
    ps["different_settings_to_system"] = [";".join(["enable_support", "support_top_z_distance", *extra]), "", ""]
    out = tmp_path / "designer.3mf"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(out, "w") as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            zout.writestr(it, json.dumps(ps).encode() if it.filename == "Metadata/project_settings.config" else data)
    return out


def test_project_settings_do_not_depend_on_the_hash_seed(sample_3mf, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    src = _with_designer_settings(sample_3mf, tmp_path)
    srcdir = str(Path(__file__).resolve().parents[1] / "src")
    outputs = []
    for seed in ("1", "2", "3"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "QUINDE_U1_MCP_CONFIG": str(tmp_path / "noexiste.toml"),
               "PYTHONPATH": srcdir + os.pathsep + os.environ.get("PYTHONPATH", "")}
        out = tmp_path / f"out{seed}.3mf"
        r = subprocess.run([sys.executable, "-c", _PREPARE_SCRIPT, str(src), str(out)], env=env,
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        outputs.append((zipfile.ZipFile(out).read("Metadata/project_settings.config"), r.stdout.strip()))
    assert outputs[0] == outputs[1] == outputs[2]
    # the designer's settings come first: CARRY_KEYS order, then the rest sorted
    from quinde_u1_mcp.prepare import CARRY_KEYS

    src_ps = json.loads(zipfile.ZipFile(src).read("Metadata/project_settings.config"))
    designer = set(src_ps["different_settings_to_system"][0].split(";")) | (set(CARRY_KEYS) & set(src_ps))
    carried = [k for k in json.loads(outputs[0][1]) if k in designer]
    assert carried == [k for k in CARRY_KEYS if k in carried] + sorted(k for k in carried if k not in CARRY_KEYS)


# ------------------------------------------------------------ reused prime tower (conservar_posiciones)
def _cuboid(x0, y0, x1, y1, h=5.0):
    v = [(x, y, z) for z in (0.0, h) for y in (y0, y1) for x in (x0, x1)]
    f = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
         (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
    return v, f


def _boxes_3mf(tmp_path, rects, extruders, settings, name="boxes.3mf", plates=None):
    """Project with a box per (x0, y0, x1, y1) of ``rects`` where the file put it (named B1, B2...), on plate 1
    or on the plate given by ``plates``."""
    plates = plates or [1] * len(rects)
    hdr = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
           'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n <resources>\n')
    meshes, objs, items, ms_objs, insts = [], [], [], [], {}
    for i, (r, e) in enumerate(zip(rects, extruders), start=1):
        v, f = _cuboid(*r)
        s = [f'  <object id="{i}" p:UUID="0000{i}-0000" type="model">\n   <mesh>\n    <vertices>\n']
        s += [f'     <vertex x="{a}" y="{b}" z="{c}"/>\n' for a, b, c in v]
        s += ['    </vertices>\n    <triangles>\n'] + [f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in f]
        s.append('    </triangles>\n   </mesh>\n  </object>\n')
        meshes.append("".join(s))
        oid = 100 + i
        objs.append(f'  <object id="{oid}" p:UUID="o{oid}" type="model">\n   <components>\n'
                    f'    <component p:path="/3D/Objects/object_1.model" objectid="{i}" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
                    '   </components>\n  </object>\n')
        items.append(f'  <item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1" />\n')
        ms_objs.append(f'  <object id="{oid}"><metadata key="name" value="B{i}"/><metadata key="extruder" value="{e}"/>'
                       f'<part id="{i}" subtype="normal_part"><metadata key="extruder" value="{e}"/></part></object>\n')
        insts.setdefault(plates[i - 1], []).append(
            f'<model_instance><metadata key="object_id" value="{oid}"/><metadata key="instance_id" value="0"/></model_instance>')
    objfile = hdr + "".join(meshes) + ' </resources>\n <build/>\n</model>\n'
    model = hdr + "".join(objs) + ' </resources>\n <build>\n' + "".join(items) + ' </build>\n</model>\n'
    ms = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>\n' + "".join(ms_objs)
          + "".join(f'  <plate><metadata key="plater_id" value="{p}"/>' + "".join(insts[p]) + '</plate>\n'
                    for p in sorted(insts)) + '</config>\n')
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        z.writestr("3D/3dmodel.model", model)
        z.writestr("3D/Objects/object_1.model", objfile)
        z.writestr("Metadata/model_settings.config", ms)
        z.writestr("Metadata/project_settings.config", json.dumps(settings))
    return path


def _u1_tower_project(tmp_path, rects, tower):
    ps = {"printer_model": "Snapmaker U1", "filament_colour": ["#111111", "#FFF144"],
          "wipe_tower_x": [str(tower[0])], "wipe_tower_y": [str(tower[1])]}
    return _boxes_3mf(tmp_path, rects, [1, 2], ps)


TWO_BLOCKS = [(2, 2, 130, 200), (140, 2, 268, 200)]  # no spot for the tower 25 mm away; one 24 mm away (y = 224)


def test_reused_tower_off_the_pieces_stays_where_the_file_put_it(cfg, tmp_path):
    src = _u1_tower_project(tmp_path, TWO_BLOCKS, (50, 215))
    rep = prepare_for_u1(src, tmp_path / "out.3mf", cfg, color_map={1: 1, 2: 2})
    assert rep["placas"][0]["torre_purga"] == (50.0, 215.0)
    assert any("dejo la torre donde la puso el archivo" in a for a in rep["avisos"]), rep["avisos"]
    assert not any("pisa" in a for a in rep["avisos"]), rep["avisos"]


def test_reused_tower_on_a_piece_moves_to_a_free_spot(cfg, tmp_path):
    src = _u1_tower_project(tmp_path, TWO_BLOCKS, (50, 50))
    rep = prepare_for_u1(src, tmp_path / "out.3mf", cfg, color_map={1: 1, 2: 2})
    tx, ty = rep["placas"][0]["torre_purga"]
    tower = box(tx, ty, tx + TOWER_W, ty + TOWER_D)
    assert box(*BED).contains(tower)
    assert all(tower.distance(box(*r)) > 0 for r in TWO_BLOCKS)
    msg = [a for a in rep["avisos"] if "torre" in a]
    assert len(msg) == 1 and "pisaba B1" in msg[0] and "la muevo" in msg[0], rep["avisos"]
    ps = json.loads(zipfile.ZipFile(tmp_path / "out.3mf").read("Metadata/project_settings.config"))
    assert (ps["wipe_tower_x"], ps["wipe_tower_y"]) == ([str(int(tx))], [str(int(ty))])


def test_reused_tower_on_a_piece_without_a_free_spot_is_reported(cfg, tmp_path):
    src = _u1_tower_project(tmp_path, [(2, 2, 134, 268), (137, 2, 268, 268)], (100, 100))
    rep = prepare_for_u1(src, tmp_path / "out.3mf", cfg, color_map={1: 1, 2: 2})
    assert rep["placas"][0]["torre_purga"] == (100.0, 100.0)
    msg = [a for a in rep["avisos"] if "torre" in a]
    assert len(msg) == 1 and "pisa B1" in msg[0] and "conflicto" in msg[0], rep["avisos"]


# ------------------------------------------------------------ conservar_posiciones on another printer's 3MF
def _center_xy(out, oid):
    q = Project(out)
    it = [it for it in q.items if it.objectid == oid][0]
    v = q.object_world_vertices(oid, it.transform)
    return round(float((v[:, 0].min() + v[:, 0].max()) / 2), 3), round(float((v[:, 1].min() + v[:, 1].max()) / 2), 3)


def test_positions_of_a_bambu_project_use_its_own_bed_and_plate_spacing(cfg, tmp_path):
    # a 256 mm Bambu bed: plate 2 starts at 256 * 1.2 = 307.2; the layout keeps its place about the bed centre
    ps = {"printer_model": "Bambu Lab P1S", "filament_colour": ["#111111"],
          "printable_area": ["0x0", "256x0", "256x256", "0x256"]}
    src = _boxes_3mf(tmp_path, [(20, 20, 60, 60), (307.2 + 90, 100, 307.2 + 110, 120)], [1, 1], ps, plates=[1, 2])
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(src, out, cfg, color_map={1: 1}, placas=[2], conservar_posiciones=True)
    assert not any("fuera de la cama" in a for a in rep["avisos"]), rep["avisos"]
    assert _center_xy(out, "102") == (100 + 7.5, 110 + 7.5)  # (270.5 + 0.5) / 2 - 256 / 2 = 7.5


def test_positions_of_a_project_without_a_bed_still_use_the_u1_spacing(cfg, tmp_path):
    ps = {"printer_model": "Bambu Lab P1S", "filament_colour": ["#111111"]}
    src = _boxes_3mf(tmp_path, [(20, 20, 60, 60), (324 + 90, 100, 324 + 110, 120)], [1, 1], ps, plates=[1, 2])
    out = tmp_path / "out.3mf"
    prepare_for_u1(src, out, cfg, color_map={1: 1}, placas=[2], conservar_posiciones=True)
    assert _center_xy(out, "102") == (100.0, 110.0)


def _with_first_layer(src, tmp_path, value, custom_gcode=False):
    """Copy of ``src`` whose designer settings set the first layer height to ``value``."""
    dst = tmp_path / "fl.3mf"
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
        for item in zi.infolist():
            data = zi.read(item.filename)
            if item.filename == "Metadata/project_settings.config":
                ps = json.loads(data)
                ps["initial_layer_print_height"] = value
                data = json.dumps(ps)
            zo.writestr(item, data)
        if custom_gcode:
            zo.writestr("Metadata/custom_gcode_per_layer.xml", CUSTOM_GCODE)
    return dst


def _first_layer(out):
    return json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))["initial_layer_print_height"]


def test_prepare_keeps_the_designer_first_layer_on_thin_pieces(sample_3mf, cfg, tmp_path):
    # 1.4: a 4.4 mm ghost half lost its last partial layer with the first layer forced to 0.25 mm.
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_with_first_layer(sample_3mf, tmp_path, "0.2"), out, cfg, escala=0.3)  # 7.5 and 4.5 mm tall
    assert _first_layer(out) == "0.2"
    assert not any("primera capa" in w for w in rep["avisos"])


def test_prepare_keeps_the_designer_first_layer_with_height_tool_changes(sample_3mf, cfg, tmp_path):
    # A filament change at a height moves to another layer if the first layer changes.
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_with_first_layer(sample_3mf, tmp_path, "0.2", custom_gcode=True), out, cfg)
    assert _first_layer(out) == "0.2"
    assert not any("primera capa" in w for w in rep["avisos"])


def test_prepare_forces_the_u1_first_layer_on_tall_pieces_and_says_so(sample_3mf, cfg, tmp_path):
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_with_first_layer(sample_3mf, tmp_path, "0.2"), out, cfg)  # 25 and 15 mm tall
    assert _first_layer(out) == "0.25"
    assert any("primera capa" in w and "0.2" in w and "0.25" in w for w in rep["avisos"])


def test_prepare_uses_the_u1_first_layer_without_a_designer_value(sample_3mf, cfg, tmp_path):
    # Previous behavior: no designer value (or the same one) -> 0.25 mm and no warning.
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, escala=0.3)
    assert _first_layer(out) == "0.25"
    assert not any("primera capa" in w for w in rep["avisos"])


def test_prepare_ignores_an_out_of_range_designer_first_layer(sample_3mf, cfg, tmp_path):
    out = tmp_path / "out.3mf"
    prepare_for_u1(_with_first_layer(sample_3mf, tmp_path, "0.6"), out, cfg, escala=0.3)
    assert _first_layer(out) == "0.25"


def test_prepare_user_setting_still_wins_over_the_first_layer_rule(sample_3mf, cfg, tmp_path):
    out = tmp_path / "out.3mf"
    prepare_for_u1(_with_first_layer(sample_3mf, tmp_path, "0.2"), out, cfg, escala=0.3,
                   ajustes={"initial_layer_print_height": "0.3"})
    assert _first_layer(out) == "0.3"


PROFILE = "object_id=1|0.000000;0.200000;0.200000;0.200000;5.000000;0.080000;10.000000;0.280000\n"


def _with_layer_profile(src, tmp_path):
    dst = tmp_path / "with_profile.3mf"
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
        for item in zi.infolist():
            zo.writestr(item, zi.read(item.filename))
        zo.writestr("Metadata/layer_heights_profile.txt", PROFILE)
    return dst


def test_prepare_drops_the_variable_layer_profile_when_scaling(sample_3mf, cfg, tmp_path):
    # Claw'd at 200 %: the laptop profile stopped at its old 19.3 mm height on a 38.6 mm piece.
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_with_layer_profile(sample_3mf, tmp_path), out, cfg, escala=2.0)
    assert "Metadata/layer_heights_profile.txt" not in zipfile.ZipFile(out).namelist()
    assert any("altura de capa variable" in w for w in rep["avisos"])


def test_prepare_keeps_the_variable_layer_profile_without_scaling(sample_3mf, cfg, tmp_path):
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(_with_layer_profile(sample_3mf, tmp_path), out, cfg)
    assert zipfile.ZipFile(out).read("Metadata/layer_heights_profile.txt").decode() == PROFILE
    assert not any("altura de capa variable" in w for w in rep["avisos"])

import json
import zipfile
from pathlib import Path

import pytest


def _cube(x0, y0, z0, s):
    v = [(x0 + dx * s, y0 + dy * s, z0 + dz * s) for dz in (0, 1) for dy in (0, 1) for dx in (0, 1)]
    f = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
         (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
    return v, f


def _mesh_xml(oid, v, f, paint=None, kind="model"):
    s = [f'  <object id="{oid}" p:UUID="0000{oid}-0000" type="{kind}">\n   <mesh>\n    <vertices>\n']
    s += [f'     <vertex x="{a}" y="{b}" z="{c}"/>\n' for a, b, c in v]
    s += ['    </vertices>\n    <triangles>\n']
    for i, (a, b, c) in enumerate(f):
        p = f' paint_color="{paint[i]}"' if paint and paint.get(i) else ""
        s.append(f'     <triangle v1="{a}" v2="{b}" v3="{c}"{p}/>\n')
    s.append('    </triangles>\n   </mesh>\n  </object>\n')
    return "".join(s)


HDR = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
       'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
       ' <metadata name="Title">Prueba</metadata>\n <metadata name="License">Standard Digital File License</metadata>\n <resources>\n')


@pytest.fixture
def sample_3mf(tmp_path: Path) -> Path:
    """Proyecto estilo Bambu: objeto A (2 partes, filamentos 1 y 2) en placa 1, objeto B pintado en placa 2."""
    v1, f1 = _cube(0, 0, 0, 20)
    v2, f2 = _cube(5, 5, 20, 5)
    v3, f3 = _cube(0, 0, 0, 15)
    objfile = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
               'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n <resources>\n'
               + _mesh_xml(1, v1, f1) + _mesh_xml(2, v2, f2)
               + _mesh_xml(3, v3, f3, paint={0: "8", 1: "8", 2: "0C"}) + ' </resources>\n <build/>\n</model>\n')
    model = HDR + (
        '  <object id="10" p:UUID="a" type="model">\n   <components>\n'
        '    <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
        '    <component p:path="/3D/Objects/object_1.model" objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
        '   </components>\n  </object>\n'
        '  <object id="11" p:UUID="b" type="model">\n   <components>\n'
        '    <component p:path="/3D/Objects/object_1.model" objectid="3" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
        '   </components>\n  </object>\n </resources>\n <build>\n'
        '  <item objectid="10" transform="1 0 0 0 1 0 0 0 1 100 100 0" printable="1" />\n'
        '  <item objectid="11" transform="1 0 0 0 1 0 0 0 1 400 100 0" printable="1" />\n'
        ' </build>\n</model>\n')
    ms = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="10">
    <metadata key="name" value="Cuerpo"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part"><metadata key="name" value="base"/><metadata key="extruder" value="1"/></part>
    <part id="2" subtype="normal_part"><metadata key="name" value="detalle"/><metadata key="extruder" value="2"/></part>
  </object>
  <object id="11">
    <metadata key="name" value="Patas"/>
    <metadata key="extruder" value="1"/>
    <part id="3" subtype="normal_part"><metadata key="name" value="patas"/></part>
  </object>
  <plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="10"/><metadata key="instance_id" value="0"/></model_instance></plate>
  <plate><metadata key="plater_id" value="2"/><model_instance><metadata key="object_id" value="11"/><metadata key="instance_id" value="0"/></model_instance></plate>
</config>
"""
    ps = {"printer_model": "Bambu Lab P1S", "filament_colour": ["#111111", "#FFF144"], "layer_height": "0.16",
          "wall_loops": "2", "enable_support": "1", "support_top_z_distance": "0.28",
          "different_settings_to_system": ["enable_support;support_top_z_distance", "", ""]}
    path = tmp_path / "prueba.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        z.writestr("3D/3dmodel.model", model)
        z.writestr("3D/Objects/object_1.model", objfile)
        z.writestr("Metadata/model_settings.config", ms)
        z.writestr("Metadata/project_settings.config", json.dumps(ps))
        z.writestr("Metadata/slice_info.config", '<?xml version="1.0"?><config><plate><metadata key="index" value="1"/>'
                                                 '<metadata key="prediction" value="3600"/><metadata key="weight" value="20.5"/></plate></config>')
    return path


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("QUINDE_U1_MCP_CONFIG", str(tmp_path / "noexiste.toml"))
    from quinde_u1_mcp.config import load_config

    c = load_config()
    c.carpeta_trabajo = str(tmp_path / "work")
    return c

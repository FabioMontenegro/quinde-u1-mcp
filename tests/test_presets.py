import json
import zipfile

from quinde_u1_mcp.prepare import prepare_for_u1, u1_template
from quinde_u1_mcp.presets import preset_for, resolve_preset


def _orca(tmp_path):
    """A fake Snapmaker Orca install with the system presets the tests need."""
    exe = tmp_path / "orca" / "snapmaker-orca.exe"
    fil = exe.parent / "resources" / "profiles" / "Snapmaker" / "filament"
    fil.mkdir(parents=True)
    exe.write_bytes(b"")
    presets = [
        {"name": "fdm_filament_common", "type": "filament", "instantiation": "false", "filament_density": ["1.24"]},
        {"name": "fdm_filament_petg", "inherits": "fdm_filament_common", "instantiation": "false",
         "filament_type": ["PETG"], "nozzle_temperature": ["255", "255"], "hot_plate_temp": ["80"],
         "filament_max_volumetric_speed": ["12"], "filament_adhesiveness_category": ["300"]},
        {"name": "Generic PETG", "inherits": "fdm_filament_petg", "instantiation": "true", "filament_vendor": ["Generic"]},
        {"name": "Snapmaker PLA SnapSpeed @U1", "inherits": "fdm_filament_common", "instantiation": "true",
         "filament_type": ["PLA"], "nozzle_temperature": ["220"], "filament_vendor": ["Snapmaker"]},
        {"name": "Generic PLA", "inherits": "fdm_filament_common", "instantiation": "true",
         "filament_type": ["PLA"], "nozzle_temperature": ["210"], "filament_vendor": ["Generic"]},
    ]
    for p in presets:
        (fil / f"{p['name']}.json").write_text(json.dumps(p), encoding="utf-8")
    return str(exe)


LOADED = [
    {"cabezal": 1, "cargado": True, "tipo": "PETG", "subtipo": "", "marca": "Generic", "color": "#000000"},
    {"cabezal": 2, "cargado": False, "tipo": "NONE", "subtipo": "NONE", "marca": "NONE", "color": None},
    {"cabezal": 3, "cargado": True, "tipo": "PLA", "subtipo": "", "marca": "Generic", "color": "#6F4C2F"},
    {"cabezal": 4, "cargado": True, "tipo": "PLA", "subtipo": "SnapSpeed", "marca": "Snapmaker", "color": "#000000"},
]


def test_resolve_preset_follows_the_inherits_chain(tmp_path):
    p = resolve_preset(_orca(tmp_path), "Generic PETG")
    assert p["nozzle_temperature"] == ["255", "255"]
    assert p["filament_density"] == ["1.24"]
    assert p["filament_vendor"] == ["Generic"]


def test_preset_for_prefers_brand_and_subtype_then_generic(tmp_path):
    exe = _orca(tmp_path)
    assert preset_for(exe, "Snapmaker", "PLA", "SnapSpeed") == "Snapmaker PLA SnapSpeed @U1"
    assert preset_for(exe, "Generic", "PETG", "") == "Generic PETG"
    assert preset_for(exe, "Elegoo", "PETG", "Rapid") == "Generic PETG"
    assert preset_for(exe, "Generic", "ASA", "") is None


def test_prepare_uses_the_material_loaded_in_the_printer(sample_3mf, cfg, tmp_path):
    cfg.orca_exe = _orca(tmp_path)
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg, cargado=LOADED)
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_settings_id"][0] == "Generic PETG"
    assert ps["filament_type"][0] == "PETG"
    assert ps["nozzle_temperature"][0] == "255"
    assert ps["hot_plate_temp"][0] == "80"
    assert ps["filament_max_volumetric_speed"][0] == "12"
    assert ps["filament_adhesiveness_category"][0] == "300"
    assert ps["filament_colour"][0] == "#000000FF" and ps["filament_colour"][2] == "#6F4C2FFF"
    assert ps["filament_settings_id"][3] == "Snapmaker PLA SnapSpeed @U1"
    # the sample's black PLA filament goes to the black PLA head, not to the black PETG one
    assert rep["mapa_colores"]["filamento 1"].startswith("cabezal 4")
    assert rep["perfiles_filamento"]["cabezal 4"] == "Snapmaker PLA SnapSpeed @U1 (PLA)"
    assert not any("config.toml" in a for a in rep["avisos"])


def test_prepare_falls_back_to_config_when_the_printer_cannot_be_read(sample_3mf, cfg, tmp_path):
    cfg.orca_exe = _orca(tmp_path)
    cfg.impresora_ip, cfg.moonraker_puerto = "127.0.0.1", 9  # nothing listens there
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg)
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_settings_id"] == u1_template()["filament_settings_id"]
    assert any("No pude leer los filamentos de la U1" in a and "config.toml" in a for a in rep["avisos"])


def test_prepare_without_a_printer_configured_uses_config_silently(sample_3mf, cfg, tmp_path):
    cfg.orca_exe = _orca(tmp_path)
    cfg.impresora_ip = None
    out = tmp_path / "out.3mf"
    rep = prepare_for_u1(sample_3mf, out, cfg)
    ps = json.loads(zipfile.ZipFile(out).read("Metadata/project_settings.config"))
    assert ps["filament_settings_id"] == u1_template()["filament_settings_id"]
    assert rep["avisos"] == []

def test_head_materials_in_config_do_not_change_the_color_map_without_a_printer(sample_3mf, cfg, tmp_path):
    cfg.impresora_ip = None
    cfg.cabezales[0].material = "PETG"  # black-ish yellow head 1 marked PETG; sample filament 1 is #111111
    cfg.cabezales[0].hex = "#101010"
    rep = prepare_for_u1(sample_3mf, tmp_path / "out.3mf", cfg)
    assert rep["mapa_colores"]["filamento 1"].startswith("cabezal 1")

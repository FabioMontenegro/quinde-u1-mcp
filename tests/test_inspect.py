import json
import zipfile

from quinde_u1_mcp import server


def _with_settings(sample_3mf, tmp_path, ps):
    out = tmp_path / "con_ajustes.3mf"
    with zipfile.ZipFile(sample_3mf) as zin, zipfile.ZipFile(out, "w") as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            if it.filename == "Metadata/project_settings.config":
                data = json.dumps(ps).encode()
            zout.writestr(it, data)
    return out


def test_inspect_shows_the_filament_parameters(sample_3mf, cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    src = _with_settings(sample_3mf, tmp_path, {
        "printer_model": "Snapmaker U1", "filament_colour": ["#000000", "#FFFFFF"],
        "filament_settings_id": ["PETG Elegoo U1", "Generic PLA"], "filament_type": ["PETG", "PLA"],
        "nozzle_temperature_initial_layer": ["250", "215"], "nozzle_temperature": ["245", "210"],
        "hot_plate_temp_initial_layer": ["80", "60"], "hot_plate_temp": ["78", "60"],
        "filament_max_volumetric_speed": ["12", "20"], "fan_min_speed": ["40", "100"], "fan_max_speed": ["90", "100"],
    })
    info = server.inspeccionar_3mf(str(src))
    assert info["parametros_filamento"][0] == {
        "filamento": 1, "perfil": "PETG Elegoo U1", "tipo": "PETG",
        "temperatura_primera_capa": "250", "temperatura": "245",
        "cama_primera_capa": "80", "cama": "78", "max_volumetrico_mm3_s": "12",
        "ventilador_min_%": "40", "ventilador_max_%": "90"}
    assert info["parametros_filamento"][1]["perfil"] == "Generic PLA"


def test_inspect_without_filament_settings_shows_none(sample_3mf, cfg, monkeypatch):
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    info = server.inspeccionar_3mf(str(sample_3mf))
    assert info["parametros_filamento"][0]["temperatura"] is None
    assert len(info["parametros_filamento"]) == 2

def test_bed_temperature_follows_the_plate_type(sample_3mf, cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    src = _with_settings(sample_3mf, tmp_path, {
        "filament_colour": ["#000000"], "curr_bed_type": "Textured PEI Plate",
        "hot_plate_temp": ["60"], "hot_plate_temp_initial_layer": ["60"],
        "textured_plate_temp": ["75"], "textured_plate_temp_initial_layer": ["80"]})
    p = server.inspeccionar_3mf(str(src))["parametros_filamento"][0]
    assert (p["cama_primera_capa"], p["cama"]) == ("80", "75")

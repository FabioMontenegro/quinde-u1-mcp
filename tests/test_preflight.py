import httpx
import pytest

from quinde_u1_mcp.moonraker import Printer
from quinde_u1_mcp.preflight import check_loaded, setup_script
from quinde_u1_mcp.slicer import parse_gcode

PTC = {"filament_exist": [True, True, True, False], "filament_type": ["PLA", "PLA", "PETG", "NONE"],
       "filament_sub_type": ["SnapSpeed", "Basic", "Basic", "NONE"],
       "filament_vendor": ["Snapmaker", "Generic", "Generic", "NONE"],
       "filament_color_rgba": ["F4C032FF", "E72F1DFF", "E2DEDBFF", "FFFFFFFF"],
       "filament_official": [True, False, False, False]}


def _gcode(tmp_path, tools="T0\nT1\n"):
    g = tmp_path / "p.gcode"
    g.write_text(tools + "; filament used [g] = 1.0, 2.0, 0.0, 0.0\n"
                 "; filament_colour = #F5C800FF;#C8102EFF;#FFFFFFFF;#000000FF\n"
                 "; filament_type = PLA;PLA;PLA;PLA\n")
    return g


def _printer(cfg, state="standby", ptc=PTC):
    cfg.impresora_ip = "192.168.1.50"
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path == "/printer/objects/query":
            return httpx.Response(200, json={"result": {"status": {
                "print_stats": {"state": state}, "print_task_config": ptc,
                "virtual_sdcard": {"progress": 0}, "heater_bed": {}, "display_status": {}}}})
        if req.url.path == "/server/files/upload":
            return httpx.Response(201, json={"result": {"item": {"path": "p.gcode"}, "print_started": False}})
        if req.url.path in ("/printer/gcode/script", "/printer/print/start"):
            return httpx.Response(200, json={"result": "ok"})
        return httpx.Response(404)

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    return pr, calls


def test_parse_gcode_reads_filament_colors_and_types(tmp_path):
    info = parse_gcode(_gcode(tmp_path))
    assert info["colores_filamento"] == ["#F5C800", "#C8102E", "#FFFFFF", "#000000"]
    assert info["tipos_filamento"] == ["PLA", "PLA", "PLA", "PLA"]


def test_loaded_filament(cfg):
    pr, _ = _printer(cfg)
    heads = pr.loaded_filament()
    assert [h["cabezal"] for h in heads] == [1, 2, 3, 4]
    assert heads[0] == {"cabezal": 1, "cargado": True, "tipo": "PLA", "subtipo": "SnapSpeed", "marca": "Snapmaker",
                        "color": "#F4C032", "oficial": True}
    assert heads[3]["cargado"] is False and heads[3]["color"] is None


def test_check_loaded_ok_with_close_colors(cfg, tmp_path):
    pr, _ = _printer(cfg)
    res = check_loaded(parse_gcode(_gcode(tmp_path)), pr.loaded_filament())
    assert res["ok"] and not res["bloqueantes"] and not res["avisos"]
    assert res["asignacion"] == [{"filamento": 1, "cabezal": 1, "color_archivo": "#F5C800", "color_cargado": "#F4C032",
                                  "tipo_archivo": "PLA", "tipo_cargado": "PLA"},
                                 {"filamento": 2, "cabezal": 2, "color_archivo": "#C8102E", "color_cargado": "#E72F1D",
                                  "tipo_archivo": "PLA", "tipo_cargado": "PLA"}]


def test_check_loaded_blocks_empty_head_and_material_mismatch(cfg, tmp_path):
    pr, _ = _printer(cfg)
    info = parse_gcode(_gcode(tmp_path, "T0\nT1\n"))
    res = check_loaded(info, pr.loaded_filament(), {2: 4})
    assert not res["ok"] and any("cabezal 4" in b and "sin filamento" in b for b in res["bloqueantes"])
    res = check_loaded(info, pr.loaded_filament(), {1: 3})
    assert not res["ok"] and any("PETG" in b for b in res["bloqueantes"])


def test_check_loaded_warns_on_different_color(cfg, tmp_path):
    pr, _ = _printer(cfg)
    res = check_loaded(parse_gcode(_gcode(tmp_path, "T0\n")), pr.loaded_filament(), {1: 2})
    assert res["ok"] and any("color" in a for a in res["avisos"])


def test_check_loaded_rejects_invalid_map(cfg, tmp_path):
    pr, _ = _printer(cfg)
    with pytest.raises(ValueError):
        check_loaded(parse_gcode(_gcode(tmp_path)), pr.loaded_filament(), {1: 5})


def test_setup_script():
    assert setup_script([1, 2], {2: 4}, nivelar_cama=True, calibrar_flujo=False, timelapse=True) == (
        "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=0 MAP_EXTRUDER=0\n"
        "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=1 MAP_EXTRUDER=3\n"
        "SET_PRINT_USED_EXTRUDERS EXTRUDERS=0,3\n"
        "SET_PRINT_PREFERENCES BED_LEVEL=1 FLOW_CALIBRATE=0 TIME_LAPSE_CAMERA=1 END_LED_TURN_OFF=1")
    assert "TIME_LAPSE_CAMERA=0" in setup_script([1], timelapse=False)
    # The chamber light is turned off at the end of the print unless asked otherwise.
    assert setup_script([1], apagar_luz=False).endswith("END_LED_TURN_OFF=0")
    # two filaments on the same physical head are listed once
    assert "EXTRUDERS=2\n" in setup_script([1, 2], {1: 3, 2: 3})


def test_prepare_print_refuses_while_printing(cfg):
    pr, calls = _printer(cfg, state="printing")
    with pytest.raises(RuntimeError):
        pr.prepare_print("SET_PRINT_USED_EXTRUDERS EXTRUDERS=0")
    assert not any(c[1] == "/printer/gcode/script" for c in calls)


def test_send_and_start_maps_heads_then_starts(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    res = server.enviar_a_u1(str(_gcode(tmp_path)), iniciar=True, confirmado=True, mapa_cabezales={"2": 1},
                             nivelar_cama=True, calibrar_flujo=False, timelapse=True)
    assert res["ok"] and res["iniciada"]
    paths = [c[1] for c in calls]
    assert paths.index("/server/files/upload") < paths.index("/printer/gcode/script") < paths.index("/printer/print/start")
    script = next(c[2]["script"] for c in calls if c[1] == "/printer/gcode/script")
    assert "CONFIG_EXTRUDER=1 MAP_EXTRUDER=0" in script and "EXTRUDERS=0\n" in script
    assert "BED_LEVEL=1 FLOW_CALIBRATE=0 TIME_LAPSE_CAMERA=1 END_LED_TURN_OFF=1" in script


def test_send_and_start_can_keep_the_light_on(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    res = server.enviar_a_u1(str(_gcode(tmp_path)), iniciar=True, confirmado=True, nivelar_cama=False,
                             calibrar_flujo=False, timelapse=False, apagar_luz=False)
    assert res["ok"]
    script = next(c[2]["script"] for c in calls if c[1] == "/printer/gcode/script")
    assert script.endswith("END_LED_TURN_OFF=0")


def test_send_and_start_asks_print_options_before_uploading(cfg, tmp_path, monkeypatch):
    # Like Orca's send dialog: the user must choose bed leveling, flow calibration and timelapse.
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    res = server.enviar_a_u1(str(_gcode(tmp_path)), iniciar=True, confirmado=True, calibrar_flujo=True)
    assert not res["ok"] and not res["iniciada"]
    assert [p["opcion"] for p in res["preguntar_al_usuario"]] == ["nivelar_cama", "timelapse"]
    assert {p["opcion"]: p["sugerido"] for p in res["preguntar_al_usuario"]} == {"nivelar_cama": True, "timelapse": True}
    assert not any(c[1] in ("/server/files/upload", "/printer/gcode/script", "/printer/print/start") for c in calls)


def test_send_and_start_blocks_on_problems(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    res = server.enviar_a_u1(str(_gcode(tmp_path)), iniciar=True, confirmado=True, mapa_cabezales={"1": 4})
    assert not res["ok"] and res["bloqueantes"]
    assert not any(c[1] in ("/server/files/upload", "/printer/gcode/script", "/printer/print/start") for c in calls)


def test_unknown_material_warns_instead_of_blocking(cfg, tmp_path):
    ptc = dict(PTC, filament_type=["NONE", "PLA", "PLA", "NONE"])
    pr, _ = _printer(cfg, ptc=ptc)
    res = check_loaded(parse_gcode(_gcode(tmp_path, "T0\n")), pr.loaded_filament())
    assert res["ok"] and any("material" in a for a in res["avisos"])


def test_send_and_start_refuses_busy_printer_before_upload(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg, state="printing")
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    res = server.enviar_a_u1(str(_gcode(tmp_path)), iniciar=True, confirmado=True)
    assert not res["ok"] and "printing" in res["mensaje"]
    assert not any(c[1] in ("/server/files/upload", "/printer/gcode/script", "/printer/print/start") for c in calls)


def test_send_and_start_uploads_without_autostart(cfg, tmp_path, monkeypatch):
    # The print must start only after the setup script, never from the upload itself.
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg)
    bodies = []
    inner = pr.client._transport.handler

    def spy(req):
        if req.url.path == "/server/files/upload":
            bodies.append(req.read())
        return inner(req)

    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(spy))
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    assert server.enviar_a_u1(str(_gcode(tmp_path)), iniciar=True, confirmado=True,
                              nivelar_cama=False, calibrar_flujo=False, timelapse=False)["ok"]
    assert b'name="print"\r\n\r\nfalse' in bodies[0]


def test_send_without_start_only_uploads(cfg, tmp_path, monkeypatch):
    # Existing behavior: iniciar=False uploads and never touches the print setup.
    from quinde_u1_mcp import server

    pr, calls = _printer(cfg)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)
    res = server.enviar_a_u1(str(_gcode(tmp_path)))
    assert res["ok"] and not res["iniciada"]
    assert [c[1] for c in calls] == ["/server/files/upload"]

def test_send_filament_2_to_head_1_when_head_2_is_broken(cfg, tmp_path, monkeypatch):
    # Real case (Nov 2026): the G-code prints with filament 2 (PETG); head 2 is broken and empty,
    # the black PETG is loaded in head 1.
    from quinde_u1_mcp import server

    ptc = {"filament_exist": [True, False, True, True], "filament_type": ["PETG", "NONE", "PLA", "PLA"],
           "filament_sub_type": ["", "NONE", "", "SnapSpeed"], "filament_vendor": ["Generic", "NONE", "Generic", "Snapmaker"],
           "filament_color_rgba": ["000000FF", "FFFFFFFF", "6F4C2FFF", "000000FF"],
           "filament_official": [False, False, False, False]}
    g = tmp_path / "petg.gcode"
    g.write_text("T1\n; filament used [g] = 0.0, 120.0, 0.0, 0.0\n"
                 "; filament_colour = #FFFFFFFF;#000000FF;#FFFFFFFF;#000000FF\n"
                 "; filament_type = PLA;PETG;PLA;PLA\n")
    pr, calls = _printer(cfg, ptc=ptc)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: pr)

    blocked = server.enviar_a_u1(str(g), iniciar=True, confirmado=True, nivelar_cama=True, calibrar_flujo=False,
                                 timelapse=False)
    assert not blocked["iniciada"] and any("cabezal 2" in b for b in blocked["bloqueantes"])
    assert not any(c[1] == "/printer/print/start" for c in calls)

    res = server.enviar_a_u1(str(g), iniciar=True, confirmado=True, mapa_cabezales={"2": 1}, nivelar_cama=True,
                             calibrar_flujo=False, timelapse=False)
    assert res["ok"] and res["iniciada"]
    assert res["asignacion"] == [{"filamento": 2, "cabezal": 1, "color_archivo": "#000000", "color_cargado": "#000000",
                                  "tipo_archivo": "PETG", "tipo_cargado": "PETG"}]
    script = next(c[2]["script"] for c in calls if c[1] == "/printer/gcode/script")
    assert script.splitlines()[:2] == ["SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=1 MAP_EXTRUDER=0",
                                       "SET_PRINT_USED_EXTRUDERS EXTRUDERS=0"]

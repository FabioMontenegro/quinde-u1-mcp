"""Printer.set_extrusion_detection: turn the U1 tangle / under-extrusion detection on or off (doubles only)."""

import httpx
import pytest

from quinde_u1_mcp import server
from quinde_u1_mcp.moonraker import Printer


def _printer(cfg, detect=False, sen="medium"):
    """Printer whose Moonraker double applies SET_PRINT_PREFERENCES to its print_task_config, like the firmware."""
    cfg.impresora_ip = "192.168.1.50"
    calls = []
    ptc = {"filament_entangle_detect": detect, "filament_entangle_sen": sen, "extruders_used": [False] * 4}

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path == "/printer/objects/query":
            return httpx.Response(200, json={"result": {"status": {"print_task_config": dict(ptc)}}})
        if req.url.path == "/printer/gcode/script":
            for word in req.url.params["script"].split()[1:]:
                key, value = word.split("=")
                if key == "FILAMENT_ENTANGLE_DETECT":
                    ptc["filament_entangle_detect"] = value == "1"
                elif key == "FILAMENT_ENTANGLE_SEN":
                    ptc["filament_entangle_sen"] = value
            return httpx.Response(200, json={"result": "ok"})
        return httpx.Response(404)

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    return pr, calls


def _scripts(calls):
    return [c[2]["script"] for c in calls if c[1] == "/printer/gcode/script"]


def test_turn_on_sends_the_firmware_command_and_reads_it_back(cfg):
    pr, calls = _printer(cfg, detect=False)
    res = pr.set_extrusion_detection(True)
    assert _scripts(calls) == ["SET_PRINT_PREFERENCES FILAMENT_ENTANGLE_DETECT=1"]
    assert res == {"deteccion_extrusion": True, "sensibilidad": "medium", "comando": _scripts(calls)[0]}


def test_sensitivity_goes_in_the_same_command(cfg):
    pr, calls = _printer(cfg, detect=True)
    res = pr.set_extrusion_detection(True, "low")
    assert _scripts(calls) == ["SET_PRINT_PREFERENCES FILAMENT_ENTANGLE_DETECT=1 FILAMENT_ENTANGLE_SEN=low"]
    assert res["sensibilidad"] == "low"


def test_turn_off(cfg):
    pr, calls = _printer(cfg, detect=True)
    assert pr.set_extrusion_detection(False)["deteccion_extrusion"] is False
    assert _scripts(calls) == ["SET_PRINT_PREFERENCES FILAMENT_ENTANGLE_DETECT=0"]


def test_unknown_sensitivity_sends_nothing(cfg):
    pr, calls = _printer(cfg)
    with pytest.raises(ValueError, match="low, medium o high"):
        pr.set_extrusion_detection(True, "max")
    assert _scripts(calls) == []


def test_tool_reports_a_bad_sensitivity_as_a_user_error(cfg, monkeypatch):
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    cfg.impresora_ip = "192.168.1.50"
    with pytest.raises(server.UserValueError, match="low, medium o high"):
        server.deteccion_extrusion_u1(activar=True, sensibilidad="max")


def test_print_safety_still_reads_the_setting(cfg):
    pr, _ = _printer(cfg, detect=True, sen="high")
    s = pr.print_safety()
    assert s["deteccion_extrusion"] is True and s["sensibilidad"] == "high"

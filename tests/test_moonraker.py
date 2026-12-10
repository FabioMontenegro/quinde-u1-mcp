import json

import httpx

from quinde_u1_mcp.moonraker import Printer


def test_status_and_upload(cfg, tmp_path):
    cfg.impresora_ip = "192.168.1.50"
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path == "/printer/objects/query":
            return httpx.Response(200, json={"result": {"status": {
                "print_stats": {"state": "printing", "filename": "llavero.gcode", "print_duration": 120, "filament_used": 50},
                "virtual_sdcard": {"progress": 0.25}, "heater_bed": {"temperature": 60, "target": 60},
                "display_status": {"message": None}}}})
        if req.url.path == "/server/files/upload":
            assert b'name="print"' in req.content
            return httpx.Response(201, json={"result": {"item": {"path": "llavero.gcode"}, "print_started": False}})
        return httpx.Response(404)

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    st = pr.status()
    assert st["estado"] == "printing" and st["progreso_%"] == 25.0
    g = tmp_path / "llavero.gcode"
    g.write_text("G28\n")
    res = pr.upload(g)
    assert res["item"]["path"] == "llavero.gcode"
    assert ("POST", "/server/files/upload") in calls

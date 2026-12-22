"""summarize_history / resumen_u1: totals of the print history, already computed for a voice assistant."""

import json
from datetime import datetime

import httpx

from quinde_u1_mcp import server
from quinde_u1_mcp.history import summarize_history
from quinde_u1_mcp.moonraker import Printer


def _ts(day, hour=10):
    return datetime(2026, 12, day, hour).timestamp()


def _job(i, name, status, day, printing_s, real_s, mm=0.0, grams=None):
    """A job as Moonraker's /server/history/list returns it."""
    start = _ts(day)
    return {"job_id": str(i), "filename": name, "status": status, "start_time": start,
            "end_time": None if status == "in_progress" else start + real_s,
            "total_duration": real_s, "print_duration": printing_s, "filament_used": mm,
            "metadata": {"filament_weight_total": grams}}


JOBS = [
    _job(1, "barcos.gcode", "completed", 1, 7200, 7800, 10000.0, 30.0),
    _job(2, "barcosx8.gcode", "completed", 2, 18000, 18900, 40000.0, 120.0),
    _job(3, "BARCO-solo.gcode", "cancelled", 3, 1800, 2000, 2000.0, 8.5),
    _job(4, "llavero.gcode", "completed", 4, 3600, 3900, 3000.0, 9.0),
    _job(5, "llavero.gcode", "error", 5, 1080, 1000, 500.0, 9.0),
]


def _history(cfg, jobs):
    """Rows exactly as historial_u1 returns them, through the real Printer.history."""
    cfg.impresora_ip = "192.0.2.10"
    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"result": {"jobs": jobs}})))
    return pr.history(len(jobs))


def test_overall_totals(cfg):
    s = summarize_history(_history(cfg, JOBS))
    assert s["impresiones"] == 5
    assert s["por_estado"] == {"completed": 3, "cancelled": 1, "error": 1}
    assert s["horas_imprimiendo"] == 8.8  # 31 680 s
    assert s["horas_reales"] == 9.3  # 33 600 s
    assert s["filamento_m_real"] == 55.5
    assert s["gramos_gcode"] == 176.5
    assert s["primera_fecha"].startswith("2026-12-01") and s["ultima_fecha"].startswith("2026-12-05")
    assert [f["archivo"] for f in s["por_archivo"]] == ["barcosx8.gcode", "barcos.gcode", "llavero.gcode",
                                                         "BARCO-solo.gcode"]
    llavero = s["por_archivo"][2]
    assert llavero == {"archivo": "llavero.gcode", "veces": 2, "horas_imprimiendo": 1.3, "horas_reales": 1.4,
                       "gramos_gcode": 18.0}
    assert "otros" not in s and "incluye_impresion_en_curso" not in s


def test_file_filter_groups_the_three_boat_files_ignoring_case(cfg):
    s = summarize_history(_history(cfg, JOBS), archivo="barco")
    assert s["impresiones"] == 3
    assert {f["archivo"] for f in s["por_archivo"]} == {"barcos.gcode", "barcosx8.gcode", "BARCO-solo.gcode"}
    assert s["horas_imprimiendo"] == 7.5  # 27 000 s
    assert s["horas_reales"] == 8.0  # 28 700 s
    assert s["gramos_gcode"] == 158.5
    assert s["filtros"] == {"archivo": "barco"}


def test_state_filter(cfg):
    s = summarize_history(_history(cfg, JOBS), estado="completed")
    assert s["impresiones"] == 3 and s["por_estado"] == {"completed": 3}
    assert s["horas_imprimiendo"] == 8.0  # 28 800 s


def test_date_filter_accepts_iso_and_epoch_and_hasta_includes_the_whole_day(cfg):
    h = _history(cfg, JOBS)
    assert summarize_history(h, desde="2026-12-02", hasta="2026-12-04")["impresiones"] == 3
    assert summarize_history(h, desde=_ts(4, 0))["impresiones"] == 2
    assert summarize_history(h, hasta=str(int(_ts(1, 23))))["impresiones"] == 1


def test_in_progress_print_adds_the_current_printing_time(cfg):
    jobs = JOBS[:2] + [_job(6, "barco-solo.gcode", "in_progress", 6, 0, 0, 0.0, 8.5)]
    s = summarize_history(_history(cfg, jobs), archivo="barco", tiempo_en_curso_s=5400)
    assert s["incluye_impresion_en_curso"] is True
    assert s["en_curso"] == {"archivo": "barco-solo.gcode", "horas_imprimiendo": 1.5}
    assert s["horas_imprimiendo"] == 8.5  # 7200 + 18000 + 5400 s
    assert s["por_estado"]["in_progress"] == 1


def test_empty_history(cfg):
    s = summarize_history([])
    assert s["impresiones"] == 0 and s["por_estado"] == {} and s["por_archivo"] == []
    assert s["horas_imprimiendo"] == 0.0 and s["horas_reales"] == 0.0 and s["gramos_gcode"] == 0.0
    assert s["primera_fecha"] is None and s["ultima_fecha"] is None


def test_many_files_keep_the_top_15_plus_others_and_stay_small(cfg):
    jobs = [_job(i, f"pieza-numero-{i:02d}.gcode", "completed", 1 + i % 20, 600 * (i + 1),
                 700 * (i + 1), 1000.0, 5.0) for i in range(40)]
    s = summarize_history(_history(cfg, jobs))
    assert len(s["por_archivo"]) == 15
    assert s["por_archivo"][0]["archivo"] == "pieza-numero-39.gcode"
    assert s["otros"]["archivos"] == 25 and s["otros"]["veces"] == 25
    assert s["otros"]["gramos_gcode"] == 125.0
    shown = sum(f["horas_imprimiendo"] for f in s["por_archivo"])
    assert abs(shown + s["otros"]["horas_imprimiendo"] - s["horas_imprimiendo"]) < 0.2
    assert len(json.dumps(s, ensure_ascii=False, separators=(",", ":"))) <= 2048


def test_resumen_u1_tool_reads_the_printer_only_and_asks_status_for_a_print_in_progress(cfg, monkeypatch):
    cfg.impresora_ip = "192.0.2.10"
    jobs = [_job(1, "barcos.gcode", "completed", 1, 7200, 7800, 10000.0, 30.0),
            _job(2, "barcosx8.gcode", "in_progress", 2, 0, 0, 0.0, 120.0)]
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path == "/server/history/list":
            return httpx.Response(200, json={"result": {"jobs": jobs}})
        if req.url.path == "/printer/objects/query":
            return httpx.Response(200, json={"result": {"status": {
                "print_stats": {"state": "printing", "filename": "barcosx8.gcode", "print_duration": 3600}}}})
        return httpx.Response(404)

    real_init = Printer.__init__

    def init(self, c, timeout=30.0):
        real_init(self, c, timeout)
        self.client = httpx.Client(base_url=self.base, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr(Printer, "__init__", init)
    s = server.resumen_u1(archivo="barco")
    assert s["horas_imprimiendo"] == 3.0 and s["incluye_impresion_en_curso"] is True
    assert {m for m, _ in calls} == {"GET"}

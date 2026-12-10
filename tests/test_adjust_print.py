"""Printer.adjust_print: adjust the print in progress through Moonraker (doubles only, no network)."""

import httpx
import pytest

from quinde_u1_mcp.moonraker import Printer


def _printer(cfg, layers=(5,), states=("printing",)):
    """Printer whose Moonraker double answers each status query with the next (state, layer) pair."""
    cfg.impresora_ip = "192.168.1.50"
    calls = []
    seq = {"i": 0}

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path == "/printer/objects/query":
            i = min(seq["i"], max(len(layers), len(states)) - 1)
            seq["i"] += 1
            layer = layers[min(i, len(layers) - 1)]
            state = states[min(i, len(states) - 1)]
            return httpx.Response(200, json={"result": {"status": {
                "print_stats": {"state": state, "info": {"current_layer": layer, "total_layer": 80}}}}})
        if req.url.path == "/printer/gcode/script":
            return httpx.Response(200, json={"result": "ok"})
        return httpx.Response(404)

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    return pr, calls


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def _scripts(calls):
    return [c[2]["script"] for c in calls if c[1] == "/printer/gcode/script"]


def _adjust(pr, clock=None, **kw):
    clock = clock or FakeClock()
    return pr.adjust_print(sleep=clock.sleep, clock=clock.now, **kw)


def test_temperature_targets_the_head_tool(cfg):
    pr, calls = _printer(cfg)
    res = _adjust(pr, cabezal=3, temperatura=245)
    assert _scripts(calls) == ["M104 T2 S245"]
    assert res["comandos"] == ["M104 T2 S245"] and res["capa"] == 5


def test_speed_and_flow_factors(cfg):
    pr, calls = _printer(cfg)
    res = _adjust(pr, velocidad_pct=70, flujo_pct=95)
    assert _scripts(calls) == ["M220 S70\nM221 S95"]
    assert res["comandos"] == ["M220 S70", "M221 S95"]


def test_all_adjustments_in_one_script(cfg):
    pr, calls = _printer(cfg)
    res = _adjust(pr, cabezal=1, temperatura=210, velocidad_pct=80, flujo_pct=100)
    assert res["comandos"] == ["M104 T0 S210", "M220 S80", "M221 S100"]
    assert len(_scripts(calls)) == 1


def test_waits_until_past_the_first_layer(cfg):
    pr, calls = _printer(cfg, layers=(0, 1, 1, 2))
    clock = FakeClock()
    res = _adjust(pr, clock=clock, velocidad_pct=70, poll_s=15)
    assert res["capa"] == 2
    assert clock.sleeps == [15, 15, 15]
    queries = [c for c in calls if c[1] == "/printer/objects/query"]
    assert len(queries) == 4
    # the command goes out only after the last query
    assert calls[-1][1] == "/printer/gcode/script" and calls[-2][1] == "/printer/objects/query"


def test_custom_layer_to_wait_for(cfg):
    pr, _ = _printer(cfg, layers=(2, 3, 4))
    res = _adjust(pr, esperar_capa=4, velocidad_pct=90)
    assert res["capa"] == 4


def test_unknown_layer_is_waited_on(cfg):
    pr, calls = _printer(cfg, layers=(None, 3))
    res = _adjust(pr, velocidad_pct=90)
    assert res["capa"] == 3


def test_timeout_raises_clear_error_and_sends_nothing(cfg):
    pr, calls = _printer(cfg, layers=(1,))
    with pytest.raises(TimeoutError, match="capa 2"):
        _adjust(pr, velocidad_pct=70, timeout_s=60, poll_s=10)
    assert _scripts(calls) == []


@pytest.mark.parametrize("state", ["standby", "complete", "cancelled", "error"])
def test_refuses_when_not_printing(cfg, state):
    pr, calls = _printer(cfg, states=(state,))
    with pytest.raises(RuntimeError, match="No hay una impresión en curso"):
        _adjust(pr, velocidad_pct=70)
    assert _scripts(calls) == []


def test_refuses_when_print_ends_while_waiting(cfg):
    pr, calls = _printer(cfg, layers=(1, 1), states=("printing", "cancelled"))
    with pytest.raises(RuntimeError, match="No hay una impresión en curso"):
        _adjust(pr, velocidad_pct=70)
    assert _scripts(calls) == []


def test_paused_print_is_accepted(cfg):
    pr, calls = _printer(cfg, states=("paused",))
    _adjust(pr, flujo_pct=105)
    assert _scripts(calls) == ["M221 S105"]


@pytest.mark.parametrize("kw, msg", [
    ({}, "al menos un ajuste"),
    ({"cabezal": 1}, "al menos un ajuste"),
    ({"cabezal": 0, "temperatura": 200}, "cabezal"),
    ({"cabezal": 5, "temperatura": 200}, "cabezal"),
    ({"temperatura": 200}, "cabezal"),
    ({"cabezal": 1, "temperatura": -1}, "temperatura"),
    ({"cabezal": 1, "temperatura": 301}, "temperatura"),
    ({"velocidad_pct": 9}, "velocidad_pct"),
    ({"velocidad_pct": 301}, "velocidad_pct"),
    ({"flujo_pct": 0}, "flujo_pct"),
    ({"flujo_pct": 500}, "flujo_pct"),
    ({"velocidad_pct": 70, "esperar_capa": -1}, "esperar_capa"),
])
def test_validates_inputs_before_touching_the_printer(cfg, kw, msg):
    pr, calls = _printer(cfg)
    with pytest.raises(ValueError, match=msg):
        _adjust(pr, **kw)
    assert calls == []


def test_prepare_print_still_posts_script_when_idle(cfg):
    """Existing behaviour unchanged: prepare_print posts its script when the printer is free."""
    pr, calls = _printer(cfg, states=("standby",))
    pr.prepare_print("SET_PRINT_MAP")
    assert _scripts(calls) == ["SET_PRINT_MAP"]

def test_tool_needs_confirmation_and_passes_the_adjustments(cfg, monkeypatch):
    from quinde_u1_mcp import server

    seen = []

    class FakePrinter:
        def __init__(self, c):
            pass

        def adjust_print(self, **kw):
            seen.append(kw)
            return {"comandos": ["M220 S70"], "capa": 3, "estado": "printing", "respuesta": "ok"}

    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", FakePrinter)
    res = server.ajustar_impresion(velocidad_pct=70)
    assert res["ok"] is False and not seen
    res = server.ajustar_impresion(cabezal=1, temperatura=245, velocidad_pct=70, confirmado=True, espera_max_s=60)
    assert res["ok"] and res["comandos"] == ["M220 S70"]
    assert seen == [{"cabezal": 1, "temperatura": 245, "velocidad_pct": 70, "flujo_pct": None,
                     "esperar_capa": 2, "timeout_s": 60}]


def test_tool_reports_why_it_did_not_adjust(cfg, monkeypatch):
    from quinde_u1_mcp import server

    class Idle:
        def __init__(self, c):
            pass

        def adjust_print(self, **kw):
            raise RuntimeError("No hay una impresión en curso (estado de la U1: 'standby')")

    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", Idle)
    with pytest.raises(ValueError, match="No hay una impresión en curso"):
        server.ajustar_impresion(velocidad_pct=70, confirmado=True)

@pytest.mark.parametrize("temp", [0, 100, 149])
def test_refuses_temperatures_that_would_stop_the_print(cfg, temp):
    pr, calls = _printer(cfg)
    with pytest.raises(ValueError, match="entre 150 y 300"):
        pr.adjust_print(cabezal=1, temperatura=temp)
    assert calls == []


def _recording_printer(seen, exc=None):
    class Rec:
        def __init__(self, c):
            pass

        def adjust_print(self, **kw):
            seen.append(kw)
            if exc is not None:
                raise exc
            return {"comandos": ["M220 S70"], "capa": 3, "estado": "printing", "respuesta": "ok"}

    return Rec


def test_tool_waits_for_the_layer_only_briefly_by_default(cfg, monkeypatch):
    from quinde_u1_mcp import server

    seen = []
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", _recording_printer(seen))
    server.ajustar_impresion(velocidad_pct=70, confirmado=True)
    server.ajustar_impresion(velocidad_pct=70, confirmado=True, espera_max_s=600)
    assert seen[0]["timeout_s"] <= server.ESPERA_CAPA_MAX_S
    assert seen[1]["timeout_s"] == server.ESPERA_CAPA_MAX_S == 60  # a tool call never blocks for minutes


def test_tool_says_to_ask_again_later_when_the_layer_has_not_come(cfg, monkeypatch):
    from quinde_u1_mcp import server

    seen = []
    err = TimeoutError("La impresión no llegó a la capa 2 en 30 s (capa actual: 1); no se envió ningún ajuste.")
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", _recording_printer(seen, err))
    res = server.ajustar_impresion(velocidad_pct=70, confirmado=True)
    assert res["ok"] is False
    assert "la impresión todavía no llega a la capa 2" in res["mensaje"].lower()
    assert "vuelve a pedirlo en unos minutos" in res["mensaje"]
    assert "no se envió ningún ajuste" in res["mensaje"] and "capa actual: 1" in res["mensaje"]

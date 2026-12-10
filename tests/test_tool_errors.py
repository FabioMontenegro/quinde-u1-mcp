import asyncio

import pytest

from quinde_u1_mcp import server


def _call(name, args):
    return asyncio.run(server.mcp.call_tool(name, args))


def _error_text(name, args):
    with pytest.raises(Exception) as exc:
        _call(name, args)
    return str(exc.value)


def test_missing_file_says_so(tmp_path):
    msg = _error_text("inspeccionar_3mf", {"ruta": str(tmp_path / "no_existe.3mf")})
    assert "No encontré el archivo" in msg and "no_existe.3mf" in msg


def test_printer_offline_says_so(tmp_path, monkeypatch):
    p = tmp_path / "config.toml"
    p.write_text('[impresora]\nip = "127.0.0.1"\nmoonraker_puerto = 9\n', encoding="utf-8")
    monkeypatch.setenv("QUINDE_U1_MCP_CONFIG", str(p))
    msg = _error_text("filamento_u1", {})
    assert "Impresora sin conexión" in msg and "127.0.0.1" in msg


def test_existing_value_errors_reach_the_model(monkeypatch, tmp_path):
    monkeypatch.setenv("QUINDE_U1_MCP_CONFIG", str(tmp_path / "noexiste.toml"))
    msg = _error_text("costear", {})
    assert "Falta el tiempo" in msg


def test_unexpected_crashes_stay_hidden(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("detalle interno")

    monkeypatch.setattr(server, "Project", boom)
    msg = _error_text("inspeccionar_3mf", {"ruta": __file__})
    assert "detalle interno" not in msg

def test_direct_callers_still_catch_value_error(monkeypatch, tmp_path):
    monkeypatch.setenv("QUINDE_U1_MCP_CONFIG", str(tmp_path / "noexiste.toml"))
    with pytest.raises(ValueError, match="Falta el tiempo"):
        server.costear()
    with pytest.raises(FileNotFoundError):
        server.inspeccionar_3mf(str(tmp_path / "no_existe.3mf"))

def test_read_timeout_says_the_order_may_have_arrived(monkeypatch, tmp_path):
    import httpx

    monkeypatch.setenv("QUINDE_U1_MCP_CONFIG", str(tmp_path / "noexiste.toml"))

    class Slow:
        def __init__(self, c):
            pass

        def loaded_filament(self):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", Slow)
    msg = _error_text("filamento_u1", {})
    assert "no respondió a tiempo" in msg and "sin conexión" not in msg

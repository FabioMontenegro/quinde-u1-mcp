import json

import httpx
import pytest

from quinde_u1_mcp import notifier
from quinde_u1_mcp.config import load_config


@pytest.mark.parametrize("prev,cur,expected", [
    (None, "printing", []),  # first reading: no stale alerts
    ("standby", "printing", ["iniciada"]),
    ("complete", "printing", ["iniciada"]),
    ("printing", "paused", ["pausada"]),
    ("paused", "printing", ["reanudada"]),
    ("printing", "complete", ["completada"]),
    ("printing", "error", ["error"]),
    ("paused", "cancelled", ["cancelada"]),
    ("printing", "printing", []),
    ("complete", "standby", []),
])
def test_events(prev, cur, expected):
    assert notifier.events(prev, cur) == expected


def test_new_file_while_printing_is_a_new_print():
    assert notifier.events("printing", "printing", "a.gcode", "b.gcode") == ["iniciada"]


def test_message_includes_file_progress_and_reason():
    st = {"estado": "error", "archivo": "llavero.gcode", "progreso_%": 42.0, "tiempo_imprimiendo_s": 3720,
          "mensaje": "Filament runout"}
    msg = notifier.message("error", st)
    assert "llavero.gcode" in msg and "42" in msg and "1 h 02 min" in msg and "Filament runout" in msg


class FakePrinter:
    def __init__(self, readings):
        self.readings = list(readings)

    def status(self):
        r = self.readings.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _st(state, f="llavero.gcode"):
    return {"estado": state, "archivo": f, "progreso_%": 10.0, "tiempo_imprimiendo_s": 60, "mensaje": ""}


def test_watch_sends_transitions_and_connection_changes():
    down = httpx.ConnectError("timeout")
    pr = FakePrinter([_st("standby"), _st("printing"), _st("printing"), down, down, down, _st("printing"),
                      _st("complete")])
    sent = []
    notifier.watch(pr, sent.append, interval=0, polls=8, sleep=lambda s: None, offline_after=3)
    assert [m.split("\n")[0] for m in sent] == [
        "▶️ Impresión iniciada", "⚠️ La U1 no responde", "🔌 La U1 volvió a responder", "✅ Impresión completada"]


def test_watch_survives_unexpected_errors():
    pr = FakePrinter([_st("standby"), ValueError("bad json"), _st("printing")])
    sent = []
    notifier.watch(pr, sent.append, interval=0, polls=3, sleep=lambda s: None, offline_after=3)
    assert [m.split("\n")[0] for m in sent] == ["▶️ Impresión iniciada"]


def test_single_instance_lock():
    first = notifier.single_instance(port=47999)
    assert first is not None
    try:
        assert notifier.single_instance(port=47999) is None
    finally:
        first.close()


class CameraPrinter:
    """Fake printer whose camera folder gains the timelapse cover a few polls after the print ends."""

    def __init__(self, files, appear_after=0):
        self.files, self.appear_after, self.calls = files, appear_after, 0

    def camera_files(self):
        self.calls += 1
        return [f for f in self.files if self.calls > self.appear_after or not f["path"].endswith("_cover.jpg")]

    def download(self, root, path):
        assert root == "camera"
        return b"JPEG:" + path.encode()


def test_finish_photo_waits_for_the_new_timelapse_cover():
    files = [{"path": "old_20261020_cover.jpg", "modified": 1000.0},
             {"path": "pieza_v1_20261027033035.jpg", "modified": 2001.0},
             {"path": "pieza_v1_20261027033035_cover.jpg", "modified": 2001.0}]
    pr = CameraPrinter(files, appear_after=2)
    photo = notifier.finish_photo(pr, since=1990.0, sleep=lambda s: None, attempts=5)
    assert photo == b"JPEG:pieza_v1_20261027033035_cover.jpg" and pr.calls == 3


def test_finish_photo_none_without_timelapse():
    pr = CameraPrinter([{"path": "old_20261020_cover.jpg", "modified": 1000.0}])
    assert notifier.finish_photo(pr, since=1990.0, sleep=lambda s: None, attempts=3) is None


def test_watch_sends_photo_with_completion_message():
    pr = FakePrinter([_st("printing"), _st("complete")])
    texts, photos = [], []
    notifier.watch(pr, texts.append, interval=0, polls=2, sleep=lambda s: None,
                   send_photo=lambda img, caption: photos.append((img, caption)), fetch_photo=lambda st: b"IMG")
    assert texts == [] and photos[0][0] == b"IMG" and photos[0][1].startswith("✅ Impresión completada")


def test_watch_falls_back_to_text_when_there_is_no_photo():
    pr = FakePrinter([_st("printing"), _st("complete")])
    texts, photos = [], []
    notifier.watch(pr, texts.append, interval=0, polls=2, sleep=lambda s: None,
                   send_photo=lambda img, caption: photos.append(img), fetch_photo=lambda st: None)
    assert photos == [] and texts[0].startswith("✅ Impresión completada")


def test_telegram_send_photo_posts_multipart():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["body"] = req.read()
        return httpx.Response(200, json={"ok": True})

    tg = notifier.Telegram("123:ABC", "999", client=httpx.Client(transport=httpx.MockTransport(handler)))
    tg.send_photo(b"\xff\xd8JPEGDATA", "✅ listo")
    assert seen["url"] == "https://api.telegram.org/bot123:ABC/sendPhoto"
    assert b'name="chat_id"' in seen["body"] and b"999" in seen["body"]
    assert "✅ listo".encode() in seen["body"] and b"JPEGDATA" in seen["body"]


def test_printer_camera_files_and_download(cfg):
    from quinde_u1_mcp.moonraker import Printer

    cfg.impresora_ip = "192.168.1.50"

    def handler(req):
        if req.url.path == "/server/files/list":
            assert req.url.params["root"] == "camera"
            return httpx.Response(200, json={"result": [{"path": "a_cover.jpg", "modified": 5.0, "size": 9}]})
        if req.url.path == "/server/files/camera/a_cover.jpg":
            return httpx.Response(200, content=b"JPG")
        return httpx.Response(404)

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    assert pr.camera_files() == [{"path": "a_cover.jpg", "modified": 5.0, "size": 9}]
    assert pr.download("camera", "a_cover.jpg") == b"JPG"


def test_telegram_send_posts_to_bot_api():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"ok": True})

    tg = notifier.Telegram("123:ABC", "999", client=httpx.Client(transport=httpx.MockTransport(handler)))
    tg.send("hola")
    assert seen["url"] == "https://api.telegram.org/bot123:ABC/sendMessage"
    assert seen["body"] == {"chat_id": "999", "text": "hola"}


def test_config_reads_notifications(tmp_path, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text('[notificaciones]\ntelegram_token = "1:A"\ntelegram_chat_id = "5"\nintervalo_s = 45\n',
                 encoding="utf-8")
    cfg = load_config(p)
    assert (cfg.notificaciones.telegram_token, cfg.notificaciones.telegram_chat_id,
            cfg.notificaciones.intervalo_s) == ("1:A", "5", 45)


def test_test_message_reports_state_and_unreachable_printer():
    assert "Estado: complete" in notifier.test_message(FakePrinter([_st("complete")]))
    assert "No pude leer" in notifier.test_message(FakePrinter([httpx.ConnectError("x")]))


def test_main_never_logs_the_token(cfg, monkeypatch, caplog):
    import logging

    cfg.impresora_ip = "192.168.1.50"
    cfg.notificaciones.telegram_token = "999:SECRETO"
    cfg.notificaciones.telegram_chat_id = "5"
    monkeypatch.setattr(notifier, "load_config", lambda: cfg)
    monkeypatch.setattr(notifier, "test_message", lambda p: "hola")
    real_client = httpx.Client
    monkeypatch.setattr(notifier.httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))))
    caplog.set_level(logging.DEBUG)
    assert notifier.main(["--prueba"]) == 0
    assert "SECRETO" not in caplog.text


def test_main_rejects_bot_id_as_chat_id(cfg, monkeypatch, capsys):
    cfg.notificaciones.telegram_token = "1234567890:AAH"
    cfg.notificaciones.telegram_chat_id = "1234567890"
    monkeypatch.setattr(notifier, "load_config", lambda: cfg)
    assert notifier.main(["--prueba"]) == 2
    err = capsys.readouterr().err
    assert "chat_id" in err and "1234567890" not in err


def test_main_without_telegram_config_explains(cfg, monkeypatch, capsys):
    monkeypatch.setattr(notifier, "load_config", lambda: cfg)
    assert notifier.main(["--prueba"]) == 2
    assert "telegram_token" in capsys.readouterr().err


def test_configuracion_does_not_expose_token(cfg, monkeypatch):
    from quinde_u1_mcp import server

    cfg.notificaciones.telegram_token = "SECRETO:123"
    cfg.notificaciones.telegram_chat_id = "5"
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    out = server.configuracion()
    assert "SECRETO" not in json.dumps(out, default=str) and out["notificaciones_telegram"] is True


def test_configuracion_shows_prices_per_material(cfg, monkeypatch):
    # Without [precios_kg] in the answer, Claude read the per-head prices as the only ones.
    from quinde_u1_mcp import server

    cfg.precios_kg = {"PLA": 50000.0, "PETG": 60000.0}
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    out = server.configuracion()
    assert out["precios_kg"] == {"PLA": 50000.0, "PETG": 60000.0}
    assert out["costos"] == cfg.costos.__dict__  # the rest of the answer is unchanged

class SafetyPrinter(FakePrinter):
    def __init__(self, readings, safety):
        super().__init__(readings)
        self.safety = safety

    def print_safety(self):
        if isinstance(self.safety, Exception):
            raise self.safety
        return self.safety


def test_start_warns_when_extrusion_failure_detection_is_off():
    pr = SafetyPrinter([_st("standby"), _st("printing")],
                       {"deteccion_extrusion": False, "excepciones": [], "cabezales_sin_filamento": []})
    sent = []
    notifier.watch(pr, sent.append, interval=0, polls=2, sleep=lambda s: None)
    assert "detección de fallo de extrusión está apagada" in sent[0]


def test_pause_names_a_tangled_filament_and_an_empty_head():
    safety = {"deteccion_extrusion": True, "cabezales_sin_filamento": [3],
              "excepciones": [{"id": 523, "index": 0, "code": 38, "message": "detect filament tangled!"}]}
    pr = SafetyPrinter([_st("printing"), _st("paused")], safety)
    sent = []
    notifier.watch(pr, sent.append, interval=0, polls=2, sleep=lambda s: None)
    assert "Filamento atascado" in sent[0] and "cabezal 1" in sent[0]
    assert "Sin filamento en el cabezal 3" in sent[0]


def test_alerts_still_go_out_when_the_safety_query_fails():
    pr = SafetyPrinter([_st("standby"), _st("printing")], httpx.ConnectError("x"))
    sent = []
    notifier.watch(pr, sent.append, interval=0, polls=2, sleep=lambda s: None)
    assert sent and sent[0].startswith("▶️ Impresión iniciada") and "extrusión" not in sent[0]


def test_print_safety_reads_detection_exceptions_and_used_heads(cfg):
    from quinde_u1_mcp.moonraker import Printer

    cfg.impresora_ip = "192.168.1.50"
    seen = []

    def handler(req: httpx.Request):
        seen.append(dict(req.url.params))
        return httpx.Response(200, json={"result": {"status": {
            "print_task_config": {"filament_entangle_detect": False, "filament_entangle_sen": "medium",
                                  "extruders_used": [True, False, True, False]},
            "exception_manager": {"exceptions": [{"code": 38, "index": 2, "message": "detect filament tangled!"}]},
            "filament_motion_sensor e0_filament": {"filament_detected": True, "enabled": True},
            "filament_motion_sensor e1_filament": {"filament_detected": False, "enabled": True},
            "filament_motion_sensor e2_filament": {"filament_detected": False, "enabled": True},
            "filament_motion_sensor e3_filament": {"filament_detected": True, "enabled": True}}}})

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    s = pr.print_safety()
    assert s["deteccion_extrusion"] is False and s["sensibilidad"] == "medium"
    assert s["cabezales_sin_filamento"] == [3]  # head 2 is empty but not used by the print
    assert s["excepciones"][0]["code"] == 38

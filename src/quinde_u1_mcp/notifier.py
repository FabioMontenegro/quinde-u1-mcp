"""Vigilante de la U1: avisa por Telegram cuando una impresión inicia, se pausa, se reanuda, termina, falla o
se cancela, y cuando la impresora deja de responder o vuelve.

Corre aparte del servidor MCP (un MCP solo responde cuando Claude le pregunta):

    py -m quinde_u1_mcp.notifier            # vigila hasta que lo cierres
    py -m quinde_u1_mcp.notifier --prueba   # envía un mensaje de prueba con el estado actual

Solo consulta el estado de la impresora; nunca le envía comandos.
"""

from __future__ import annotations

import argparse
import logging
import socket
import sys
import time
from typing import Callable, List, Optional

import httpx

from .config import load_config
from .slicer import fmt_duration

log = logging.getLogger("quinde_u1_mcp.notifier")

TITLES = {
    "iniciada": "▶️ Impresión iniciada",
    "pausada": "⏸️ Impresión pausada",
    "reanudada": "🔄 Impresión reanudada",
    "completada": "✅ Impresión completada",
    "error": "❌ La impresión falló",
    "cancelada": "🟥 Impresión cancelada",
    "sin_conexion": "⚠️ La U1 no responde",
    "reconectada": "🔌 La U1 volvió a responder",
}
END_STATES = {"complete": "completada", "error": "error", "cancelled": "cancelada"}


def events(prev: Optional[str], cur: Optional[str], prev_file: Optional[str] = None,
           cur_file: Optional[str] = None) -> List[str]:
    """Eventos al pasar de un estado de print_stats a otro. La primera lectura (prev=None) no avisa."""
    if prev is None or cur is None:
        return []
    if prev == cur:
        if cur == "printing" and prev_file and cur_file and prev_file != cur_file:
            return ["iniciada"]
        return []
    if cur == "printing":
        return ["reanudada" if prev == "paused" else "iniciada"]
    if cur == "paused":
        return ["pausada"]
    if cur in END_STATES:
        return [END_STATES[cur]]
    return []


def message(event: str, st: Optional[dict] = None) -> str:
    lines = [TITLES[event]]
    st = st or {}
    if event in ("sin_conexion", "reconectada"):
        return "\n".join(lines)
    if st.get("archivo"):
        lines.append(f"📄 {st['archivo']}")
    if event != "iniciada":
        if st.get("progreso_%") is not None:
            lines.append(f"Avance: {st['progreso_%']:.0f} %")
        if st.get("tiempo_imprimiendo_s"):
            lines.append(f"Tiempo imprimiendo: {fmt_duration(st['tiempo_imprimiendo_s'])}")
    if st.get("mensaje"):
        lines.append(f"Mensaje: {st['mensaje']}")
    return "\n".join(lines)


def safety_lines(printer, event: str) -> List[str]:
    """Líneas extra sobre fallos de filamento; nunca rompen el aviso si la consulta falla."""
    if event not in ("iniciada", "pausada", "error") or not hasattr(printer, "print_safety"):
        return []
    try:
        s = printer.print_safety()
    except Exception as e:  # the alert must go out anyway
        log.debug("no pude leer la seguridad de filamento: %s", e)
        return []
    lines = []
    if event == "iniciada" and s.get("deteccion_extrusion") is False:
        lines.append("⚠️ La detección de fallo de extrusión está apagada en la U1: actívala en la pantalla (o con "
                     "deteccion_extrusion_u1 del MCP) para que pause si el filamento deja de avanzar.")
    if event in ("pausada", "error"):
        for ex in s.get("excepciones") or []:
            text = str(ex.get("message") or "")
            head = int(ex.get("index") or 0) + 1
            if ex.get("code") == 38 or "tangl" in text.lower():
                lines.append(f"🧵 Filamento atascado: el engranaje no lo hace avanzar (cabezal {head}).")
            elif text:
                lines.append(f"Causa según la U1: {text}")
        for h in s.get("cabezales_sin_filamento") or []:
            lines.append(f"Sin filamento en el cabezal {h}.")
    return lines


def _ssl_verify():
    """Usa los certificados de Windows (truststore) para que funcione con antivirus que revisan HTTPS."""
    try:
        import ssl

        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover
        return True


class Telegram:
    def __init__(self, token: str, chat_id: str, client: Optional[httpx.Client] = None):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = str(chat_id)
        self.client = client or httpx.Client(timeout=20, verify=_ssl_verify())

    def send(self, text: str) -> None:
        self._check(self.client.post(self.url, json={"chat_id": self.chat_id, "text": text}))

    def send_photo(self, image: bytes, caption: str) -> None:
        url = self.url.rsplit("/", 1)[0] + "/sendPhoto"
        self._check(self.client.post(url, data={"chat_id": self.chat_id, "caption": caption[:1024]},
                                     files={"photo": ("final.jpg", image, "image/jpeg")}))

    @staticmethod
    def _check(r: httpx.Response) -> None:
        if r.status_code != 200:
            # Telegram explains the problem in "description"; never log the URL (it contains the token).
            raise RuntimeError(f"Telegram respondió {r.status_code}: {r.json().get('description', '')}")


def finish_photo(printer, since: float, sleep: Callable[[float], None] = time.sleep, attempts: int = 12,
                 wait: float = 5.0) -> Optional[bytes]:
    """Foto de la pieza terminada: la portada del timelapse que la U1 guarda al acabar (``*_cover.jpg``,
    tomada en la última capa con la luz encendida). Espera a que aparezca; None si la impresión no grabó
    timelapse. ``since`` es la hora (epoch) desde la que una portada cuenta como nueva."""
    for i in range(attempts):
        covers = [f for f in printer.camera_files()
                  if f.get("path", "").endswith("_cover.jpg") and float(f.get("modified") or 0) >= since]
        if covers:
            newest = max(covers, key=lambda f: float(f["modified"]))
            return printer.download("camera", newest["path"])
        if i < attempts - 1:
            sleep(wait)
    return None


def watch(printer, send: Callable[[str], None], interval: float = 30, polls: Optional[int] = None,
          sleep: Callable[[float], None] = time.sleep, offline_after: int = 3,
          send_photo: Optional[Callable[[bytes, str], None]] = None,
          fetch_photo: Optional[Callable[[dict], Optional[bytes]]] = None) -> None:
    """Consulta el estado cada ``interval`` segundos y envía un mensaje por cada evento.
    ``offline_after`` lecturas fallidas seguidas cuentan como "sin conexión" (un solo aviso).
    Al completarse una impresión, si ``fetch_photo`` trae una foto, el aviso sale como foto con texto."""
    prev: Optional[dict] = None
    failures = 0
    offline = False
    n = 0
    while polls is None or n < polls:
        n += 1
        try:
            st = printer.status()
        except Exception as e:  # a background watcher must keep running whatever the printer returns
            failures += 1
            if isinstance(e, (httpx.HTTPError, OSError)):
                log.debug("sin respuesta de la U1 (%s)", e)
            else:
                log.warning("respuesta inesperada de la U1: %r", e)
            if failures >= offline_after and not offline:
                offline = True
                _safe_send(send, message("sin_conexion"))
        else:
            failures = 0
            if offline:
                offline = False
                _safe_send(send, message("reconectada"))
            if prev is not None:
                for ev in events(prev.get("estado"), st.get("estado"), prev.get("archivo"), st.get("archivo")):
                    text = "\n".join([message(ev, st), *safety_lines(printer, ev)])
                    photo = None
                    if ev == "completada" and send_photo and fetch_photo:
                        try:
                            photo = fetch_photo(st)
                        except Exception as e:  # no photo is fine; the text still goes out
                            log.warning("no pude traer la foto final: %s", e)
                    if photo:
                        try:
                            send_photo(photo, text)
                            continue
                        except Exception as e:
                            log.warning("no pude enviar la foto: %s", e)
                    _safe_send(send, text)
            prev = st
        if polls is None or n < polls:
            sleep(interval)


def _safe_send(send: Callable[[str], None], text: str) -> None:
    try:
        send(text)
    except Exception as e:  # a Telegram hiccup must not stop the watcher
        log.warning("no pude enviar el aviso: %s", e)


LOCK_PORT = 47125


def single_instance(port: int = LOCK_PORT):
    """Reserva un puerto local para que no corran dos vigilantes (avisos duplicados). None si ya hay uno."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        s.close()
        return None
    return s


def test_message(printer) -> str:
    try:
        st = printer.status()
    except (httpx.HTTPError, OSError):
        return "🧪 Prueba del vigilante de la U1\n⚠️ No pude leer la impresora."
    details = message("completada", st).split("\n")[1:]
    return "\n".join(["🧪 Prueba del vigilante de la U1", f"Estado: {st.get('estado') or '?'}", *details])


def main(argv: Optional[List[str]] = None) -> int:
    from .moonraker import Printer

    ap = argparse.ArgumentParser(prog="quinde-u1-mcp-vigilante", description="Avisos de la U1 por Telegram.")
    ap.add_argument("--prueba", action="store_true", help="envía un mensaje de prueba y termina")
    args = ap.parse_args(argv)
    cfg = load_config()
    # pythonw (autostart without a window) has no console: log to a file in the work folder.
    log_target = {"filename": str(cfg.work_dir / "vigilante.log"), "encoding": "utf-8"} if sys.stderr is None else {}
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", **log_target)
    # httpx logs every request URL at INFO, and the Telegram URL contains the bot token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    n = cfg.notificaciones
    if not (n.telegram_token and n.telegram_chat_id):
        print("Falta [notificaciones] telegram_token y telegram_chat_id en config.toml.", file=sys.stderr)
        return 2
    if str(n.telegram_chat_id).strip() == n.telegram_token.split(":")[0]:
        print("telegram_chat_id es el número del propio bot. Envíale /start a tu bot, abre getUpdates y copia "
              'el número de "chat":{"id": ...}, no el del bot.', file=sys.stderr)
        return 2
    tg = Telegram(n.telegram_token, n.telegram_chat_id)
    printer = Printer(cfg, timeout=10)
    if args.prueba:
        tg.send(test_message(printer))
        print("Mensaje de prueba enviado.")
        return 0
    lock = single_instance()
    if lock is None:
        log.info("Ya hay un vigilante corriendo; no inicio otro.")
        return 0
    log.info("Vigilando la U1 en %s cada %s s. Ctrl+C para salir.", printer.base, n.intervalo_s)
    try:
        # A cover counts as this print's if it appeared after the previous poll (plus clock slack).
        watch(printer, tg.send, interval=n.intervalo_s, send_photo=tg.send_photo,
              fetch_photo=lambda st: finish_photo(printer, since=time.time() - n.intervalo_s - 120))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

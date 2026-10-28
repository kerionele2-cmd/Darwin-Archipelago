"""Panel de estado de Darwin: un mensaje fijo en el canal del lobby que dice si el bot está
encendido o apagado, y evita que dos personas lo enciendan a la vez.

Un bot apagado no puede escribir nada por sí mismo, así que el aviso funciona en tres capas:

1. Mientras corre, edita el mensaje cada minuto (🟢 + "última señal hace X"). Si el bot muere sin
   avisar (corte de luz, proceso matado), la hora relativa queda congelada y se nota.
2. Al apagarlo de forma normal (Ctrl+C, cerrar la ventana, cerrar sesión/apagar Windows) edita el
   mensaje a 🔴 con una petición HTTP síncrona, que sí cabe en los pocos segundos que da Windows.
3. Al arrancar, si el mensaje dice 🟢 y su última señal es reciente de OTRA instancia, no arranca:
   dos copias con el mismo token responderían cada comando dos veces.

Este módulo no importa discord.py: solo construye los embeds (como dict) y hace la petición REST de apagado.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("darwin.status")

HEARTBEAT_SECONDS = 60
LIVE_WINDOW_SECONDS = 150  # sin señal en este lapso = se considera apagado (2 latidos perdidos + margen)
_GREEN = 0x2ECC71
_RED = 0xE74C3C
_API = "https://discord.com/api/v10"
_FOOTER_PREFIX = "inst:"


def new_instance_id() -> str:
    return os.urandom(4).hex()


def online_embed(operator: str, instance_id: str, now: float) -> dict:
    ts = int(now)
    return {
        "title": "🟢 Darwin está ENCENDIDO",
        "description": (
            f"Lo tiene encendido **{operator}**.\n"
            f"Última señal: <t:{ts}:R>\n\n"
            "_Si la última señal tiene más de 2 minutos, Darwin se apagó sin avisar._"
        ),
        "color": _GREEN,
        "footer": {"text": f"{_FOOTER_PREFIX}{instance_id}"},
    }


def offline_embed(operator: str, now: float) -> dict:
    ts = int(now)
    return {
        "title": "🔴 Darwin está APAGADO",
        "description": (
            f"Se apagó <t:{ts}:R> (lo tenía encendido **{operator}**).\n\n"
            "**Los comandos y botones de Darwin NO van a responder** hasta que alguien lo encienda con `INICIAR.bat`."
        ),
        "color": _RED,
        "footer": {"text": f"{_FOOTER_PREFIX}-"},
    }


def is_status_embed(footer_text: str | None) -> bool:
    return bool(footer_text) and footer_text.startswith(_FOOTER_PREFIX)


def foreign_instance_alive(title: str | None, footer_text: str | None, last_beat: float, now: float, own_id: str) -> bool:
    """True si el panel dice 🟢, con señal reciente, de una instancia distinta a la nuestra."""
    if not title or "ENCENDIDO" not in title:
        return False
    other = (footer_text or "")[len(_FOOTER_PREFIX):] if is_status_embed(footer_text) else ""
    if other == own_id:
        return False
    return (now - last_beat) < LIVE_WINDOW_SECONDS


class StatusPanel:
    def __init__(self, *, token: str, channel_id: int | None, state_path: Path, operator: str, instance_id: str | None = None):
        self.token = token
        self.channel_id = channel_id
        self.state_path = state_path
        self.operator = operator
        self.instance_id = instance_id or new_instance_id()
        self.message_id: int | None = None
        self.armed = False
        self._offline_sent = False
        self._handler_ref = None  # evita que el recolector libere el callback de Windows

    # ---- persistencia local del id del mensaje ----
    def load_message_id(self) -> int | None:
        try:
            return int(json.loads(self.state_path.read_text(encoding="utf-8")).get("message_id"))
        except Exception:
            return None

    def save_message_id(self, message_id: int) -> None:
        self.message_id = message_id
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps({"message_id": message_id, "instance_id": self.instance_id}), encoding="utf-8"
            )
        except OSError:
            log.warning("No pude guardar %s", self.state_path)

    # ---- apagado: HTTP síncrono (sirve en atexit y en el handler de consola de Windows) ----
    def _patch_blocking(self, embed: dict, timeout: float = 4.0) -> bool:
        if not (self.channel_id and self.message_id):
            return False
        req = urllib.request.Request(
            f"{_API}/channels/{self.channel_id}/messages/{self.message_id}",
            data=json.dumps({"embeds": [embed]}).encode("utf-8"),
            method="PATCH",
            headers={
                "Authorization": f"Bot {self.token}",
                "Content-Type": "application/json",
                # Discord/Cloudflare rechazan el User-Agent por defecto de urllib.
                "User-Agent": "DiscordBot (https://github.com/darwin-archipelago, 1.0)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
            return True
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def mark_offline_blocking(self) -> None:
        if not self.armed or self._offline_sent:
            return
        self._offline_sent = True
        self._patch_blocking(offline_embed(self.operator, time.time()))

    def arm(self) -> None:
        """Desde aquí esta instancia es la dueña del panel y lo marcará 🔴 al salir."""
        if self.armed:
            return
        self.armed = True
        atexit.register(self.mark_offline_blocking)
        self._install_shutdown_hooks()

    def _install_shutdown_hooks(self) -> None:
        if os.name == "nt":
            try:
                import ctypes

                routine = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

                def handler(ctrl_type: int) -> int:
                    # 0=Ctrl+C, 1=Ctrl+Break, 2=cerrar ventana, 5=cerrar sesión, 6=apagar Windows
                    if ctrl_type in (0, 1, 2, 5, 6):
                        self.mark_offline_blocking()
                    return 0  # no lo damos por manejado: Python/Windows siguen su flujo normal

                self._handler_ref = routine(handler)
                ctypes.windll.kernel32.SetConsoleCtrlHandler(self._handler_ref, True)
            except Exception:
                log.warning("No pude registrar el aviso de apagado de la consola", exc_info=True)
        else:
            import signal

            try:
                signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # deja correr atexit
            except (ValueError, OSError):
                pass


def _http_json(method: str, path: str, token: str, body: dict | None = None, timeout: float = 6.0):
    req = urllib.request.Request(
        _API + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://github.com/darwin-archipelago, 1.0)",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def release_panel(*, token: str, channel_id: int | None, state_path: Path, operator: str, timeout: float = 6.0,
                  expected_instance: str | None = None) -> str:
    """Marca el panel 🔴 SOLO si todavía pertenece a la instancia que guardó este PC.

    Lo usa la app de escritorio al apagar/cerrar: sirve aunque el bot haya muerto sin avisar, y no
    pisa el panel de otra persona si este PC nunca llegó a tomar el control (bloqueo de doble instancia).
    """
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        message_id, instance = int(state["message_id"]), str(state["instance_id"])
    except Exception:
        return "sin panel propio"
    if expected_instance is not None and instance != expected_instance:
        return "el panel ya no era de esta copia"
    if not channel_id:
        return "sin canal de lobby"
    path = f"/channels/{channel_id}/messages/{message_id}"
    try:
        msg = _http_json("GET", path, token, timeout=timeout)
        embeds = msg.get("embeds") or []
        footer = ((embeds[0].get("footer") or {}).get("text") if embeds else "") or ""
        if footer == f"{_FOOTER_PREFIX}-" and embeds and "APAGADO" in (embeds[0].get("title") or ""):
            return "el panel ya estaba marcado como apagado"
        if footer != f"{_FOOTER_PREFIX}{instance}":
            return "el panel ya no era de esta copia"
        # A newer local launch may have claimed the panel during the GET.
        current = json.loads(state_path.read_text(encoding="utf-8"))
        if str(current.get("instance_id")) != instance:
            return "el panel ya no era de esta copia"
        _http_json("PATCH", path, token, {"embeds": [offline_embed(operator, time.time())]}, timeout=timeout)
        return "panel marcado como apagado"
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return "no pude avisar a Discord"

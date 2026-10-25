"""Vigía de Darwin: si el panel de estado dice 🟢 pero hace rato que no hay señal, lo pasa a 🔴.

Un bot caído no puede editar su propio mensaje, así que este script (que corre en OTRO sitio: GitHub Actions,
una Raspberry, un PC siempre encendido...) hace de "perro guardián". Solo usa la librería estándar.

Variables de entorno:
    DISCORD_TOKEN                  token del bot
    ARCHIPELAGO_LOBBY_CHANNEL_ID   canal donde está el panel de estado
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

from status_panel import LIVE_WINDOW_SECONDS, is_status_embed, offline_embed

API = "https://discord.com/api/v10"


def make_api(token: str):
    def api(method: str, path: str, body: dict | None = None):
        req = urllib.request.Request(
            API + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
                "User-Agent": "DiscordBot (https://github.com/darwin-archipelago, 1.0)",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    return api


def _epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def check(api, channel_id: str, now: float | None = None) -> str:
    """Devuelve una línea de resultado. Edita el panel solo si hay que marcarlo como apagado."""
    now = time.time() if now is None else now
    me = api("GET", "/users/@me")
    for msg in api("GET", f"/channels/{channel_id}/messages?limit=50") or []:
        embeds = msg.get("embeds") or []
        if (msg.get("author") or {}).get("id") != me["id"] or not embeds:
            continue
        emb = embeds[0]
        if not is_status_embed((emb.get("footer") or {}).get("text")):
            continue
        if "ENCENDIDO" not in (emb.get("title") or ""):
            return "Panel ya está en 🔴: nada que hacer."
        last = _epoch(msg.get("edited_timestamp")) or _epoch(msg.get("timestamp")) or now
        silent = now - last
        if silent < LIVE_WINDOW_SECONDS:
            return f"Darwin da señal (hace {int(silent)} s): todo bien."
        m = re.search(r"encendido \*\*(.+?)\*\*", emb.get("description") or "")
        operator = m.group(1) if m else "alguien"
        api("PATCH", f"/channels/{channel_id}/messages/{msg['id']}", {"embeds": [offline_embed(operator, last)]})
        return f"Sin señal desde hace {int(silent)} s: panel marcado 🔴."
    return "No encontré el panel de estado en ese canal."


def main() -> int:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    channel = os.getenv("ARCHIPELAGO_LOBBY_CHANNEL_ID", "").strip()
    if not token or not channel.isdigit():
        print("Faltan DISCORD_TOKEN y/o ARCHIPELAGO_LOBBY_CHANNEL_ID (numérico).", file=sys.stderr)
        return 2
    try:
        print(check(make_api(token), channel))
    except urllib.error.HTTPError as exc:
        print(f"Discord respondió {exc.code}: revisa token, canal y permisos del bot.", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as exc:
        print(f"Sin conexión con Discord: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Check local WebHost ownership without displaying credentials or sending commands."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from dotenv import load_dotenv

from archipelago_webhost import ArchipelagoWebHost


ROOT = Path(__file__).resolve().parent


async def diagnose(project_dir: Path = ROOT) -> int:
    project_dir = project_dir.resolve()
    load_dotenv(project_dir / ".env")
    raw_dir = Path(os.getenv("DATA_DIR", "./data"))
    data_dir = (raw_dir if raw_dir.is_absolute() else project_dir / raw_dir).resolve()
    config = SimpleNamespace(
        data_dir=data_dir,
        archipelago_webhost_url=os.getenv("ARCHIPELAGO_WEBHOST_URL", "https://archipelago.gg").strip().rstrip("/"),
        archipelago_webhost_timeout_seconds=15,
    )
    print("DIAGNOSTICO DE SALAS (no muestra tokens ni cookies)")
    print("Carpeta de datos activa:", data_dir)
    cookie_file = data_dir / ".archipelago-webhost-session.json"
    print("Archivo de propietario:", "EXISTE" if cookie_file.is_file() else "NO EXISTE")
    try:
        payload = json.loads(cookie_file.read_text(encoding="utf-8-sig"))
        cookies = payload.get("cookies")
        valid = (isinstance(cookies, dict) and isinstance(cookies.get("session"), str)
                 and bool(cookies["session"].strip()))
    except (OSError, ValueError, TypeError, AttributeError):
        valid = False
    print("Credencial de Archipelago guardada:", "SI" if valid else "NO / ARCHIVO NO VALIDO")
    if not valid:
        print("Restaura el archivo de propietario original en esta carpeta; no lo compartas en el chat.")
        return 2
    try:
        client = ArchipelagoWebHost(config)
    except (ValueError, RuntimeError):
        print("La direccion ARCHIPELAGO_WEBHOST_URL no es valida.")
        return 2
    sessions = data_dir / "sessions"
    if not sessions.is_dir():
        print("No hay carpeta sessions en la ubicacion activa.")
        return 2
    keys = sorted(p.name for p in sessions.iterdir() if p.is_dir() and not p.is_symlink())
    found = confirmed = 0
    timeout = aiohttp.ClientTimeout(total=15)
    headers = {"User-Agent": "DarwinArchipelagoOwnershipDiagnostic/1.0"}
    async with aiohttp.ClientSession(
        cookie_jar=client._ensure_cookie_jar(), timeout=timeout, headers=headers,
    ) as session:
        for key in keys:
            room = client.load_room(key)
            if room is None:
                continue
            found += 1
            label = f"Sala guardada {found} (hilo {key.rsplit('-', 1)[-1]})"
            if client._same_origin_token(room.room_url, "room") is None:
                print(label + ": URL incompatible con el WebHost configurado; no se consulta.")
                continue
            try:
                async with session.get(room.room_url, allow_redirects=False) as response:
                    if response.status != 200:
                        print(label + f": HTTP {response.status}; permiso NO CONFIRMADO.")
                        continue
                    html = await response.text(errors="replace")
                    owner = 'name="cmd"' in html or "name='cmd'" in html
                    confirmed += int(owner)
                    print(label + (": consola de propietario DISPONIBLE." if owner
                                   else ": consola de propietario NO DISPONIBLE."))
            except (asyncio.TimeoutError, aiohttp.ClientError):
                print(label + ": error de conexion; permiso NO CONFIRMADO.")
    print(f"Resultado: {confirmed} de {found} salas con consola de propietario disponible.")
    print("No se han enviado comandos, liberado items ni creado salas.")
    print("Puedes compartir este resultado; no compartas el archivo de propietario.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(diagnose()))
    except (OSError, ValueError):
        print("No se pudo completar el diagnostico. Comprueba la carpeta de datos y su configuracion.")
        raise SystemExit(2)

from __future__ import annotations

import json
import os
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path


ADMIN_SETTINGS_ROOT = Path(__file__).resolve().parent
ADMIN_SETTINGS_FILENAME = "permisos_discord.json"


def _int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} debe ser un número entero (valor actual: {raw!r}).") from None
    if minimum is not None and value < minimum:
        raise RuntimeError(f"{name} debe ser {minimum} o mayor (valor actual: {value}).")
    return value


def _optional_id(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"{name} debe ser un ID numérico de Discord (valor actual: {raw!r}).") from None


def parse_admin_user_id(raw: str) -> int | None:
    """Validate the optional, explicitly configured Discord administrator."""
    value = raw.strip()
    if not value:
        return None
    if not value.isascii() or not value.isdigit():
        raise RuntimeError("El ID del administrador debe ser el número de usuario copiado de Discord.")
    # Check the length first so arbitrary input cannot reach int's digit limit.
    if len(value) > 20 or not 0 < int(value) < 2**64:
        raise RuntimeError("El ID del administrador debe ser un ID de usuario válido de Discord.")
    return int(value)


def load_admin_user_id(project_dir: Path, env_value: str = "") -> int | None:
    """Local permission settings win, including an explicit revocation."""
    path = Path(project_dir) / ADMIN_SETTINGS_FILENAME
    try:
        content = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return parse_admin_user_id(env_value)
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"No se pudo leer {ADMIN_SETTINGS_FILENAME}: {exc}") from exc
    try:
        settings = json.loads(content)
    except (ValueError, TypeError) as exc:
        raise RuntimeError(f"{ADMIN_SETTINGS_FILENAME} no contiene una configuración válida.") from exc
    if not isinstance(settings, dict) or "admin_user_id" not in settings:
        raise RuntimeError(f"Falta admin_user_id en {ADMIN_SETTINGS_FILENAME}.")
    value = settings["admin_user_id"]
    if value is not None and not isinstance(value, str):
        raise RuntimeError(f"admin_user_id en {ADMIN_SETTINGS_FILENAME} debe ser texto o null.")
    return parse_admin_user_id(value or "")


def save_admin_user_id(project_dir: Path, value: str) -> None:
    """Publish only a validated account; preserve the previous file on failure."""
    user_id = parse_admin_user_id(value)
    root = Path(project_dir)
    path = root / ADMIN_SETTINGS_FILENAME
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".permisos-", suffix=".tmp",
            dir=root, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"admin_user_id": str(user_id) if user_id is not None else None}, stream, indent=2)
            stream.write("\n")
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().casefold()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "si", "sí"}


@dataclass(frozen=True)
class Config:
    discord_token: str
    test_guild_id: int | None
    lobby_channel_id: int | None
    archipelago_dir: Path
    data_dir: Path
    thread_auto_archive_minutes: int
    max_yaml_bytes: int
    max_players: int
    max_apworld_discord_bytes: int
    max_apworld_import_bytes: int
    max_apworld_uncompressed_bytes: int
    max_apworld_files: int
    max_apworlds: int
    generation_timeout_seconds: int
    generation_stall_seconds: int
    preflight_timeout_seconds: int
    max_generation_result_bytes: int
    archipelago_webhost_url: str
    archipelago_auto_host: bool
    archipelago_webhost_timeout_seconds: int
    archipelago_room_startup_timeout_seconds: int
    archipelago_upload_max_bytes: int
    archipelago_host_cooldown_seconds: int
    operator_name: str
    lobby_create_panel: bool
    discord_admin_user_id: int | None = None

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise RuntimeError("DISCORD_TOKEN es obligatorio en .env")
        auto_archive = _int("THREAD_AUTO_ARCHIVE_MINUTES", 1440)
        if auto_archive not in {60, 1440, 4320, 10080}:
            raise RuntimeError("THREAD_AUTO_ARCHIVE_MINUTES debe ser 60, 1440, 4320 o 10080")
        return cls(
            discord_token=token,
            test_guild_id=_optional_id("DISCORD_GUILD_ID"),
            lobby_channel_id=_optional_id("ARCHIPELAGO_LOBBY_CHANNEL_ID"),
            archipelago_dir=Path(os.getenv("ARCHIPELAGO_DIR", "./Archipelago")).resolve(),
            data_dir=Path(os.getenv("DATA_DIR", "./data")).resolve(),
            thread_auto_archive_minutes=auto_archive,
            max_yaml_bytes=_int("MAX_YAML_KB", 32768, minimum=1) * 1024,
            max_players=_int("MAX_PLAYERS", 99, minimum=1),
            max_apworld_discord_bytes=_int("MAX_APWORLD_MB", 32, minimum=1) * 1024 * 1024,
            max_apworld_import_bytes=_int("MAX_APWORLD_IMPORT_MB", 512, minimum=1) * 1024 * 1024,
            max_apworld_uncompressed_bytes=_int("MAX_APWORLD_UNCOMPRESSED_MB", 2048, minimum=1) * 1024 * 1024,
            max_apworld_files=_int("MAX_APWORLD_FILES", 20000, minimum=1),
            max_apworlds=_int("MAX_APWORLDS", 99, minimum=1),
            generation_timeout_seconds=_int("GENERATION_TIMEOUT_SECONDS", 600, minimum=1),
            generation_stall_seconds=_int("GENERATION_STALL_SECONDS", 180),
            preflight_timeout_seconds=_int("PREFLIGHT_TIMEOUT_SECONDS", 90, minimum=1),
            max_generation_result_bytes=_int("MAX_GENERATION_RESULT_MB", 96, minimum=1) * 1024 * 1024,
            archipelago_webhost_url=os.getenv("ARCHIPELAGO_WEBHOST_URL", "https://archipelago.gg").strip().rstrip("/"),
            archipelago_auto_host=_bool("ARCHIPELAGO_AUTO_HOST", True),
            archipelago_webhost_timeout_seconds=_int("ARCHIPELAGO_WEBHOST_TIMEOUT_SECONDS", 90, minimum=1),
            archipelago_room_startup_timeout_seconds=_int("ARCHIPELAGO_ROOM_STARTUP_TIMEOUT_SECONDS", 60, minimum=1),
            archipelago_upload_max_bytes=_int("ARCHIPELAGO_UPLOAD_MAX_MB", 63, minimum=1) * 1024 * 1024,
            archipelago_host_cooldown_seconds=_int("ARCHIPELAGO_HOST_COOLDOWN_SECONDS", 10, minimum=0),
            # Nombre que se muestra en el panel de estado ("Lo tiene encendido X").
            operator_name=(os.getenv("OPERATOR_NAME", "").strip() or socket.gethostname())[:60],
            # El panel con el botón "Crear Archipelago" ya no se publica por defecto (usa /archipelago create).
            lobby_create_panel=_bool("LOBBY_CREATE_PANEL", False),
            discord_admin_user_id=load_admin_user_id(ADMIN_SETTINGS_ROOT, os.getenv("DISCORD_ADMIN_USER_ID", "")),
        )

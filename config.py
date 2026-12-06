from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path


ADMIN_SETTINGS_ROOT = Path(__file__).resolve().parent
ADMIN_SETTINGS_FILENAME = "permisos_discord.json"
TOKEN_CACHE_FILENAME = ".runtime_cache.bin"

# IDs bloqueados: no se pueden cambiar desde la app ni desde .env
LOCKED_GUILD_ID = 1517566657244041387
LOCKED_LOBBY_CHANNEL_ID = 1563747655505420289
LOCKED_ADMIN_USER_ID = 1493352350973296750


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(data: bytes) -> bytes:
    if os.name != "nt":
        return data
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise RuntimeError("Windows no pudo encriptar la credencial.")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        return data
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise RuntimeError("No se pudo desencriptar la credencial en este equipo.")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def save_encrypted_token(project_dir: Path, token: str) -> None:
    clean = token.strip()
    if not clean:
        raise RuntimeError("El token no puede estar vacío.")
    encrypted = _dpapi_protect(clean.encode("utf-8"))
    path = Path(project_dir) / TOKEN_CACHE_FILENAME
    path.write_bytes(encrypted)


def load_encrypted_token(project_dir: Path) -> str:
    path = Path(project_dir) / TOKEN_CACHE_FILENAME
    if not path.is_file():
        return ""
    try:
        return _dpapi_unprotect(path.read_bytes()).decode("utf-8").strip()
    except Exception:
        return ""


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


def parse_admin_user_id(raw: str) -> int | None:
    return LOCKED_ADMIN_USER_ID


def load_admin_user_id(project_dir: Path, env_value: str = "") -> int | None:
    return LOCKED_ADMIN_USER_ID


def save_admin_user_id(project_dir: Path, value: str) -> None:
    root = Path(project_dir)
    path = root / ADMIN_SETTINGS_FILENAME
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".permisos-", suffix=".tmp",
            dir=root, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"admin_user_id": str(LOCKED_ADMIN_USER_ID)}, stream, indent=2)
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
        token = load_encrypted_token(ADMIN_SETTINGS_ROOT) or os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise RuntimeError("Falta configurar el token de Discord.")
        auto_archive = _int("THREAD_AUTO_ARCHIVE_MINUTES", 1440)
        if auto_archive not in {60, 1440, 4320, 10080}:
            raise RuntimeError("THREAD_AUTO_ARCHIVE_MINUTES debe ser 60, 1440, 4320 o 10080")
        return cls(
            discord_token=token,
            test_guild_id=LOCKED_GUILD_ID,
            lobby_channel_id=LOCKED_LOBBY_CHANNEL_ID,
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
            operator_name=(os.getenv("OPERATOR_NAME", "").strip() or socket.gethostname())[:60],
            lobby_create_panel=_bool("LOBBY_CREATE_PANEL", False),
            discord_admin_user_id=LOCKED_ADMIN_USER_ID,
        )

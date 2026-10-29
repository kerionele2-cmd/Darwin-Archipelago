"""Small local mailbox between the desktop panel and its running bot.

Only the bot changes session state. Requests are claimed once, expire quickly,
and report success only after the requested operation has completed.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import time
import uuid


REQUEST_TTL_SECONDS = 180.0
MAX_MAIL_BYTES = 8192
MAX_ACTIONS_PER_POLL = 32
MAX_MESSAGE_LENGTH = 2000
RESULT_RETENTION_SECONDS = 24 * 60 * 60
_ID = re.compile(r"[0-9a-f]{32}\Z")
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _mailbox(data_dir: Path | str, *, create: bool) -> Path:
    data_dir = Path(data_dir).absolute()
    if _is_link(data_dir):
        raise ValueError("La carpeta de datos no puede ser un enlace.")
    mailbox = data_dir / ".panel-actions"
    if _is_link(mailbox):
        raise ValueError("La carpeta de acciones no puede ser un enlace.")
    if create:
        mailbox.mkdir(parents=True, exist_ok=True)
    if mailbox.exists() and not mailbox.is_dir():
        raise ValueError("La carpeta de acciones no es válida.")
    return mailbox


def _request_id(request_id: str) -> str:
    if not isinstance(request_id, str) or _ID.fullmatch(request_id) is None:
        raise ValueError("La acción no tiene un identificador válido.")
    return request_id


def _safe_filename(filename: object) -> bool:
    return (isinstance(filename, str) and bool(filename) and len(filename) <= 255
            and filename not in {".", ".."}
            and not any(character in filename for character in ("/", "\\", ":", "\0")))


def _validate_request(request: object, request_id: str) -> dict:
    if not isinstance(request, dict) or request.get("id") != request_id:
        raise ValueError("La solicitud de eliminación no es válida.")
    key = request.get("key")
    if not isinstance(key, str) or _KEY.fullmatch(key) is None:
        raise ValueError("La sesión no tiene una clave válida.")
    created_at = request.get("created_at")
    if (isinstance(created_at, bool) or not isinstance(created_at, (int, float))
            or not (0 < created_at < float("inf"))):
        raise ValueError("La solicitud no tiene una fecha válida.")
    action = request.get("action")
    if action == "remove_input":
        if request.get("kind") not in {"yaml", "apworld"} or not _safe_filename(request.get("filename")):
            raise ValueError("El archivo seleccionado no es válido.")
        sha256 = request.get("expected_sha256")
        if sha256 is not None and (not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None):
            raise ValueError("La huella del archivo no es válida.")
    elif action in {"delete_session", "reset_session"}:
        if any(request.get(field) is not None for field in ("kind", "filename", "expected_sha256")):
            raise ValueError("La solicitud para modificar la sesión no es válida.")
    else:
        raise ValueError("La acción solicitada no está disponible.")
    return request


def _read_json(path: Path) -> dict:
    if _is_link(path):
        raise ValueError("La acción no puede ser un enlace.")
    with path.open("rb") as source:
        content = source.read(MAX_MAIL_BYTES + 1)
    if len(content) > MAX_MAIL_BYTES:
        raise ValueError("La solicitud es demasiado grande.")
    result = json.loads(content.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("La solicitud no es un objeto válido.")
    return result


def _atomic_json(path: Path, value: dict) -> None:
    if _is_link(path):
        raise ValueError("La acción no puede ser un enlace.")
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_MAIL_BYTES:
        raise ValueError("La solicitud es demasiado grande.")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".mail-", suffix=".tmp", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(raw)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def submit_action(
    data_dir: Path | str, action: str, key: str, *, kind: str | None = None,
    filename: str | None = None, expected_sha256: str | None = None,
) -> str:
    """Queue a local panel action without opening or modifying session files."""
    request_id = uuid.uuid4().hex
    request = {
        "id": request_id, "action": action, "key": key,
        "kind": kind, "filename": filename, "expected_sha256": expected_sha256,
        "created_at": time.time(),
    }
    _validate_request(request, request_id)
    mailbox = _mailbox(data_dir, create=True)
    _atomic_json(mailbox / f"{request_id}.request.json", request)
    return request_id


def read_result(data_dir: Path | str, request_id: str) -> dict | None:
    """Return an explicit bot result, or None while the action is pending."""
    request_id = _request_id(request_id)
    mailbox = _mailbox(data_dir, create=False)
    path = mailbox / f"{request_id}.result.json"
    try:
        result = _read_json(path)
    except FileNotFoundError:
        return None
    if (result.get("id") != request_id or not isinstance(result.get("ok"), bool)
            or not isinstance(result.get("message"), str)):
        raise ValueError("El bot devolvió un resultado no válido.")
    return {"ok": result["ok"], "message": result["message"][:MAX_MESSAGE_LENGTH]}


def finish_action(data_dir: Path | str, request_id: str, *, ok: bool, message: str) -> None:
    """Publish the outcome after the bot completes or rejects a claimed action."""
    request_id = _request_id(request_id)
    if not isinstance(ok, bool) or not isinstance(message, str):
        raise ValueError("El resultado de la acción no es válido.")
    mailbox = _mailbox(data_dir, create=True)
    _atomic_json(mailbox / f"{request_id}.result.json", {
        "id": request_id, "ok": ok, "message": message[:MAX_MESSAGE_LENGTH],
        "completed_at": time.time(),
    })
    (mailbox / f"{request_id}.working.json").unlink(missing_ok=True)
    (mailbox / f"{request_id}.request.json").unlink(missing_ok=True)


def claim_actions(data_dir: Path | str) -> list[dict]:
    """Claim bounded valid requests once; stale requests fail rather than replay.

    A crash after claiming leaves a working marker. It expires with a failed
    result and is never executed a second time. The caller must finish each
    returned request, including requests whose operation raises an exception.
    """
    mailbox = _mailbox(data_dir, create=False)
    if not mailbox.exists():
        return []
    now = time.time()
    claimed: list[dict] = []
    for path in sorted(mailbox.glob("*.working.json")):
        request_id = path.name.removesuffix(".working.json")
        if _ID.fullmatch(request_id) is None or _is_link(path):
            continue
        try:
            request = _validate_request(_read_json(path), request_id)
            expired = now - request["created_at"] > REQUEST_TTL_SECONDS
        except (OSError, ValueError, UnicodeError):
            expired = True
        if expired:
            finish_action(data_dir, request_id, ok=False,
                          message="La acción quedó interrumpida. Actualiza la lista y vuelve a intentarlo.")
    for path in sorted(mailbox.glob("*.request.json"))[:MAX_ACTIONS_PER_POLL]:
        request_id = path.name.removesuffix(".request.json")
        if _ID.fullmatch(request_id) is None or _is_link(path):
            continue
        working = mailbox / f"{request_id}.working.json"
        if working.exists() or _is_link(working):
            continue
        try:
            # Atomic rename gives the request to one consumer only.
            path.rename(working)
        except FileNotFoundError:
            continue
        try:
            request = _validate_request(_read_json(working), request_id)
            if not -5 <= now - request["created_at"] <= REQUEST_TTL_SECONDS:
                raise ValueError("La solicitud caducó. Selecciona de nuevo el archivo o la sesión.")
        except (OSError, ValueError, UnicodeError):
            finish_action(data_dir, request_id, ok=False,
                          message="La solicitud es inválida o caducó. Actualiza la lista y vuelve a intentarlo.")
            continue
        result_path = mailbox / f"{request_id}.result.json"
        if result_path.exists() or _is_link(result_path):
            # A completed request with the same id must not run twice.
            working.unlink(missing_ok=True)
            continue
        claimed.append(request)
    _prune_results(mailbox, now)
    return claimed


def _prune_results(mailbox: Path, now: float) -> None:
    for path in mailbox.glob("*.result.json"):
        if _ID.fullmatch(path.name.removesuffix(".result.json")) is None or _is_link(path):
            continue
        try:
            if now - path.stat().st_mtime > RESULT_RETENTION_SECONDS:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue

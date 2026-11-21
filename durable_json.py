"""Small, durable JSON files with one local recovery copy; no automatic rollback."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile
import time
from contextlib import contextmanager


WINDOWS_RETRY_DELAYS = (.02, .04, .08, .12, .16)


def _retry_windows_io(operation):
    """Retry only Windows access/sharing locks, with a short fixed upper bound."""
    for attempt in range(len(WINDOWS_RETRY_DELAYS) + 1):
        try:
            return operation()
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in {5, 32, 33} or attempt == len(WINDOWS_RETRY_DELAYS):
                raise
            time.sleep(WINDOWS_RETRY_DELAYS[attempt])


@contextmanager
def open_snapshot_binary(path: Path):
    """Keep metadata reads short; retry a transient Windows open denial."""
    with _retry_windows_io(lambda: path.open('rb')) as source:
        yield source


def read_snapshot_bytes(path: Path, limit: int = -1) -> bytes:
    # Close the descriptor before decoding JSON or updating any UI widgets.
    with open_snapshot_binary(path) as source:
        return source.read(limit)


class InvalidJSON(ValueError):
    pass


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + '.backup')


def read_object(path: Path) -> dict:
    if path.is_symlink() or path.is_junction():
        raise InvalidJSON('El archivo no puede ser un enlace.')
    try:
        value = json.loads(read_snapshot_bytes(path).decode('utf-8-sig'))
    except (ValueError, UnicodeError) as exc:
        raise InvalidJSON('El archivo no contiene un objeto JSON válido.') from exc
    if not isinstance(value, dict):
        raise InvalidJSON('El archivo no contiene un objeto JSON válido.')
    return value


def atomic_bytes(path: Path, content: bytes) -> None:
    """Flush a private, unique temporary file before replacing the destination."""
    if path.is_symlink() or path.is_junction():
        raise InvalidJSON('El archivo no puede ser un enlace.')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.farol-save-', dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        _retry_windows_io(lambda: temporary.replace(path))
    finally:
        if temporary is not None:
            try:
                _retry_windows_io(lambda: temporary.unlink(missing_ok=True))
            except OSError:
                pass  # Cleanup must not hide the original save failure.


_backup_warnings: set[Path] = set()


def _mirror(path: Path, raw: bytes) -> None:
    try:
        atomic_bytes(backup_path(path), raw)
    except (OSError, InvalidJSON):
        if path not in _backup_warnings:
            logging.getLogger('farol.proteccion').warning(
                'Datos guardados, pero no se pudo renovar su respaldo local (%s).', path.name)
            _backup_warnings.add(path)
    else:
        _backup_warnings.discard(path)


def ensure_backup(path: Path) -> None:
    """Seed a healthy existing installation once, without rewriting its data."""
    if backup_path(path).exists():
        return
    try:
        if path.is_symlink() or path.is_junction():
            return
        raw = read_snapshot_bytes(path)
        if not isinstance(json.loads(raw.decode('utf-8-sig')), dict):
            return
    except (OSError, ValueError, UnicodeError):
        return
    _mirror(path, raw)


def write_object(path: Path, value: dict) -> None:
    """Keep one mirror of the last saved object. Refuse to overwrite corrupt data.

    The primary is authoritative. A backup failure after a successful primary
    write is recorded once locally and must not make callers repeat an action.
    Restoring a backup is an explicit offline action, never a hidden rollback.
    """
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode('utf-8')
    try:
        read_object(path)
    except FileNotFoundError:
        if backup_path(path).exists():
            raise InvalidJSON('Falta el archivo principal, pero existe un respaldo. Revisa Protección antes de reemplazarlo.')
    atomic_bytes(path, raw)
    _mirror(path, raw)

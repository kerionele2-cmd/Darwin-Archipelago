"""Small, durable JSON files with one local recovery copy; no automatic rollback."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile


class InvalidJSON(ValueError):
    pass


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + '.backup')


def read_object(path: Path) -> dict:
    if path.is_symlink() or path.is_junction():
        raise InvalidJSON('El archivo no puede ser un enlace.')
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig'))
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
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
        raw = path.read_bytes()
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

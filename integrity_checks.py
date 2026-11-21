"""Read-only local checks. Findings require repeatable evidence, never elapsed time."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import time

from durable_json import InvalidJSON, atomic_bytes, backup_path, read_snapshot_bytes


MAX_JSON_BYTES = 2 * 1024 * 1024
PROTECTED_NAMES = {'state.json', 'hosted-room.json', '.archipelago-webhost-session.json'}


@dataclass(frozen=True)
class Finding:
    path: str
    code: str
    message: str
    evidence: str = field(repr=False)
    recoverable: bool = False
    expected: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class CheckReport:
    findings: tuple[Finding, ...] = ()
    checked: int = 0
    unverified: int = 0
    deep: bool = False

    def text(self) -> str:
        lines = ['Farol — revisión local', f'Archivos comprobados: {self.checked}',
                 f'Incidencias confirmadas: {len(self.findings)}',
                 f'Comprobaciones sin completar: {self.unverified}',
                 'Contenido de configuración, credenciales y mensajes: no incluido.', '']
        for finding in self.findings:
            lines.extend((f'{finding.path}: {finding.message}',
                          'Respaldo válido disponible.' if finding.recoverable else '', ''))
        if not self.findings:
            lines.append('No se confirmaron incidencias en los archivos que se pudieron comprobar.')
        return '\n'.join(lines).rstrip() + '\n'


def _safe(root: Path, relative: str) -> Path:
    path = root / relative
    if path.is_absolute() and not path.absolute().is_relative_to(root.absolute()):
        raise InvalidJSON('La ruta queda fuera de la instalación.')
    if any(part in {'.', '..'} for part in Path(relative).parts):
        raise InvalidJSON('Ruta no válida.')
    for current in (path, *path.parents):
        if current.is_symlink() or current.is_junction():
            raise InvalidJSON('La ruta es un enlace.')
        if current == root:
            break
    return path


def _valid(value: object, name: str) -> bool:
    if not isinstance(value, dict):
        return False
    if name == 'state.json':
        return all(isinstance(value.get(key, {}), dict) for key in ('yamls', 'apworlds', 'generation', 'ui', 'players', 'slot_owners'))
    if name == 'hosted-room.json':
        return (all(isinstance(value.get(key), str) for key in ('seed_url', 'room_url', 'address'))
                and bool(value['room_url']) and isinstance(value.get('created_at'), (int, float)))
    if name == '.archipelago-webhost-session.json':
        return isinstance(value.get('cookies'), dict)
    return False


def _json_probe(path: Path):
    try:
        raw = read_snapshot_bytes(path, MAX_JSON_BYTES + 1)
    except FileNotFoundError:
        return 'missing', '', None
    if len(raw) > MAX_JSON_BYTES:
        raise OSError('Archivo demasiado grande para esta comprobación.')
    digest = hashlib.sha256(raw).hexdigest()
    try:
        value = json.loads(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeError):
        return 'invalid', digest, None
    return ('ok' if _valid(value, path.name.removesuffix('.backup')) else 'invalid'), digest, value


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    before = path.stat()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    after = path.stat()
    if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino):
        raise OSError('El archivo cambió durante la comprobación.')
    return digest.hexdigest()


def _can_restore(path: Path) -> bool:
    try:
        backup = backup_path(path)
        return not backup.is_symlink() and not backup.is_junction() and _json_probe(backup)[0] == 'ok'
    except OSError:
        return False


def check_local_data(data_dir: Path, *, deep: bool = True) -> CheckReport:
    """Check metadata and optionally input hashes, without imports or network IO.

    Failed access and moving files remain unverified, not confirmed bugs. A
    suspected problem is checked again before it appears in the report.
    """
    root = Path(data_dir).absolute()
    candidates: list[Finding] = []
    checked = unverified = 0
    targets = ['.archipelago-webhost-session.json']
    session_stamps: dict[str, tuple[str, str]] = {}
    try:
        sessions = _safe(root, 'sessions')
        directories = list(sessions.iterdir()) if sessions.exists() else []
    except (OSError, InvalidJSON):
        directories = []
        unverified += 1
    for directory in sorted(directories):
        if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
            continue
        # Interrupted intentional cleanup must finish, rather than revive data.
        if (root / '.session-cleanup' / (directory.name + '.json')).exists():
            continue
        targets.extend(f'sessions/{directory.name}/{name}' for name in ('state.json', 'hosted-room.json'))
    for relative in targets:
        try:
            path = _safe(root, relative)
            code, digest, value = _json_probe(path)
            recoverable = _can_restore(path)
            if code == 'missing' and not recoverable:
                continue
            checked += 1
            if code != 'ok':
                candidates.append(Finding(relative, code,
                    'El archivo guardado no contiene datos válidos.' if code == 'invalid' else 'Falta el archivo guardado y existe un respaldo.',
                    digest, recoverable))
                continue
            if path.name != 'state.json':
                continue
            session_stamps[relative] = (code, digest)
            for bucket, folder in (('yamls', 'Players'), ('apworlds', 'APWorlds')):
                for filename, meta in value.get(bucket, {}).items():
                    if not isinstance(meta, dict) or not isinstance(filename, str) or not filename or filename in {'.', '..'} or any(c in filename for c in '/\\:\0'):
                        unverified += 1
                        continue
                    item = f'{path.parent.relative_to(root).as_posix()}/{folder}/{filename}'
                    source = _safe(root, item)
                    checked += 1
                    try:
                        source.stat()
                    except FileNotFoundError:
                        candidates.append(Finding(item, 'input_missing', 'El archivo registrado no está en su carpeta.', ''))
                        continue
                    expected = meta.get('sha256')
                    if deep and isinstance(expected, str) and re.fullmatch('[a-fA-F0-9]{64}', expected):
                        actual = _hash(source)
                        if actual != expected.lower():
                            candidates.append(Finding(item, 'input_changed', 'Los bytes no coinciden con el archivo recibido. Vuelve a subirlo para reemplazarlo.', actual, expected=expected.lower()))
        except (OSError, InvalidJSON):
            unverified += 1
    confirmed = []
    if candidates:
        time.sleep(.15)  # one short retry delay for the entire batch, off the UI
    for finding in candidates:
        try:
            path = _safe(root, finding.path)
            parts = Path(finding.path).parts
            if parts[0] == 'sessions' and (not (root / 'sessions' / parts[1]).is_dir()
                    or (root / '.session-cleanup' / (parts[1] + '.json')).exists()):
                continue
            if finding.code.startswith('input_'):
                state = path.parent.parent / 'state.json'
                state_relative = state.relative_to(root).as_posix()
                if _json_probe(state)[:2] != session_stamps.get(state_relative):
                    unverified += 1
                    continue
                if finding.code == 'input_missing':
                    try:
                        path.stat()
                    except FileNotFoundError:
                        confirmed.append(finding)
                elif _hash(path) == finding.evidence:
                    confirmed.append(finding)
            elif _json_probe(path)[:2] == (finding.code, finding.evidence):
                confirmed.append(finding)
        except (OSError, InvalidJSON):
            unverified += 1
    return CheckReport(tuple(confirmed), checked, unverified, deep)


def restore_backup(data_dir: Path, finding: Finding) -> None:
    """Explicit offline repair: preserve broken bytes, never replace healthy data."""
    root = Path(data_dir).absolute()
    path = _safe(root, finding.path)
    if path.name not in PROTECTED_NAMES or finding.code not in {'invalid', 'missing'}:
        raise ValueError('Este archivo no admite restauración de metadatos.')
    if _json_probe(path)[:2] != (finding.code, finding.evidence):
        raise ValueError('El archivo cambió o ya está bien. Vuelve a comprobarlo.')
    backup = _safe(root, backup_path(path).relative_to(root).as_posix())
    if _json_probe(backup)[0] != 'ok':
        raise ValueError('El respaldo no contiene datos válidos.')
    raw = read_snapshot_bytes(backup)
    value = json.loads(raw.decode('utf-8-sig'))
    if not _valid(value, path.name):
        raise ValueError('El respaldo cambió. Vuelve a comprobarlo.')
    if finding.code != 'missing':
        atomic_bytes(path.with_name(path.name + '.damaged'), read_snapshot_bytes(path))
    if _json_probe(path)[:2] != (finding.code, finding.evidence):
        raise ValueError('El archivo cambió. Vuelve a comprobarlo.')
    atomic_bytes(path, raw)

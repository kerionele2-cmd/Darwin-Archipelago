"""Bounded metadata reading for legacy APWorlds; never import or execute a world."""
from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import zipfile


METADATA_VERSION = 1
MAX_SOURCE_BYTES = 512 * 1024
MAX_TOTAL_SOURCE_BYTES = 4 * 1024 * 1024
MAX_SOURCE_FILES = 64


def _string_value(node, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _string_value(node.left, constants), _string_value(node.right, constants)
        if left is not None and right is not None and len(left) + len(right) <= 500:
            return left + right
    return None


def _class_games(source: bytes) -> set[str]:
    try:
        tree = ast.parse(source)
        constants: dict[str, str] = {}
        worlds = {'World'}
        games = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module in {'worlds.AutoWorld', 'AutoWorld'}:
                worlds.update(alias.asname or alias.name for alias in node.names if alias.name == 'World')
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                value = _string_value(node.value, constants)
                for target in targets:
                    if isinstance(target, ast.Name):
                        constants.pop(target.id, None)
                        if value is not None:
                            constants[target.id] = value
            if not isinstance(node, ast.ClassDef):
                continue
            if not any((isinstance(base, ast.Name) and base.id in worlds)
                       or (isinstance(base, ast.Attribute) and base.attr == 'World') for base in node.bases):
                continue
            worlds.add(node.name)
            declared_game = None
            for item in node.body:
                if isinstance(item, ast.Assign):
                    targets, value = item.targets, item.value
                elif isinstance(item, ast.AnnAssign):
                    targets, value = [item.target], item.value
                else:
                    continue
                if any(isinstance(target, ast.Name) and target.id == 'game' for target in targets):
                    label = _string_value(value, constants)
                    declared_game = label.strip() if label and label.strip() and len(label) <= 500 else None
            if declared_game:
                games.add(declared_game)
        return games
    except (SyntaxError, ValueError, UnicodeError, RecursionError):
        return set()


def legacy_game(archive: zipfile.ZipFile, package_root: str | None) -> str | None:
    """Return one unambiguous World.game declaration in the selected package."""
    if not package_root:
        return None
    entries = [info for info in archive.infolist()
               if info.filename.replace('\\', '/').startswith(package_root + '/')
               and info.filename.endswith('.py') and not info.is_dir()]
    entries.sort(key=lambda info: (info.filename.replace('\\', '/') != package_root + '/__init__.py', info.filename))
    games: set[str] = set()
    used = 0
    for info in entries[:MAX_SOURCE_FILES]:
        if info.file_size > MAX_SOURCE_BYTES or used + info.file_size > MAX_TOTAL_SOURCE_BYTES:
            continue
        used += info.file_size
        try:
            source = archive.read(info)
            if b'class' in source and b'game' in source:
                games.update(_class_games(source))
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile):
            continue
    return next(iter(games)) if len(games) == 1 else None


@dataclass(frozen=True)
class SavedGame:
    game: str | None
    stamp: tuple[int, int]


def saved_game(path: Path, *, package_root: str | None, expected_sha256: str | None,
               max_bytes: int) -> SavedGame | None:
    """Inspect a preserved file once and require its saved checksum when present."""
    try:
        if path.is_symlink() or path.is_junction() or path.parent.is_symlink() or path.parent.is_junction():
            return None
        before = path.stat()
        if before.st_size > max_bytes:
            return None
        with path.open('rb') as source:
            if expected_sha256:
                digest = hashlib.sha256()
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    digest.update(chunk)
                if digest.hexdigest() != expected_sha256.lower():
                    return None
                source.seek(0)
            with zipfile.ZipFile(source) as archive:
                roots = {PurePosixPath(info.filename.replace('\\', '/')).parts[0]
                         for info in archive.infolist()
                         if len(PurePosixPath(info.filename.replace('\\', '/')).parts) == 2
                         and PurePosixPath(info.filename.replace('\\', '/')).name == '__init__.py'}
                root = package_root if package_root in roots else (next(iter(roots)) if len(roots) == 1 else None)
                label = None
                for info in archive.infolist():
                    if root and info.filename.replace('\\', '/') == f'{root}/archipelago.json' and info.file_size <= MAX_SOURCE_BYTES:
                        try:
                            manifest = json.loads(archive.read(info).decode('utf-8-sig'))
                            if isinstance(manifest, dict) and isinstance(manifest.get('game'), str):
                                label = manifest['game'].strip() or None
                        except (ValueError, UnicodeError):
                            pass
                if label is None:
                    label = legacy_game(archive, root)
        after = path.stat()
        stamp = (after.st_mtime_ns, after.st_size)
        return SavedGame(label, stamp) if stamp == (before.st_mtime_ns, before.st_size) else None
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
        return None

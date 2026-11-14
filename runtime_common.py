from __future__ import annotations

import ast
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

from windows_host import normalize_base_executable

normalize_base_executable()


REQUIRED_ARCHIPELAGO_RUNTIME_FILES = (
    "Generate.py",
    "CommonClient.py",
    "Utils.py",
    "worlds/sm/data/SMBasepatch_prebuilt/multiworld-basepatch.ips",
    "worlds/smz3/data/custom_sprite/off_world_prog_item.bin",
    "worlds/factorio/data/techs.json",
    "worlds/pokemon_emerald/data/extracted_data.json",
    "worlds/stardew_valley/data/game_item.py",
    "worlds/lingo/data/generated.dat",
)


def missing_archipelago_runtime_files(archipelago_dir: Path) -> list[str]:
    """Return required runtime resources missing from a bundled AP install.

    Archipelago's GitHub source ZIP is not equivalent to the complete release
    runtime: several worlds depend on generated/binary data files. Darwin ships
    a complete 0.6.8 tree and checks these sentinels before generation.
    """
    return [rel for rel in REQUIRED_ARCHIPELAGO_RUNTIME_FILES if not (archipelago_dir / rel).is_file()]


def _manifest_game_from_apworld(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            name = next((n for n in zf.namelist() if n.replace("\\", "/").endswith("archipelago.json")), None)
            if not name:
                return None
            data = json.loads(zf.read(name).decode("utf-8-sig"))
            if isinstance(data, dict) and data.get("game"):
                return str(data["game"]).strip()
    except Exception:
        return None
    return None


def _class_game_names(path: Path) -> set[str]:
    games: set[str] = set()
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        # Large location/item tables often contain no class declarations.
        # Without the literal class keyword they cannot contain a ClassDef.
        if "class" not in source:
            return games
        tree = ast.parse(source, filename=str(path))
    except Exception:
        return games
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            target_name = None
            value = None
            if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                target_name = item.targets[0].id
                value = item.value
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                target_name = item.target.id
                value = item.value
            if target_name == "game" and isinstance(value, ast.Constant) and isinstance(value.value, str):
                games.add(value.value.strip())
    return games


def _builtin_index_fingerprint(worlds_dir: Path) -> str | None:
    """Track the same source files as discovery; do not import any world."""
    digest = hashlib.sha256(str(worlds_dir.resolve()).encode('utf-8', errors='surrogatepass'))
    try:
        for entry in sorted(worlds_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith(("_", ".")):
                continue
            digest.update(entry.name.encode('utf-8', errors='surrogatepass') + b'\0')
            candidates = [entry / 'archipelago.json', *sorted(entry.glob('*.py'))]
            for candidate in candidates:
                try:
                    info = candidate.stat()
                except FileNotFoundError:
                    continue
                digest.update(json.dumps((candidate.relative_to(worlds_dir).as_posix(),
                                          info.st_size, info.st_mtime_ns, info.st_ctime_ns)).encode())
    except OSError:
        return None
    return digest.hexdigest()


def _read_builtin_index_cache(path: Path, fingerprint: str) -> dict[str, str] | None:
    try:
        if path.is_symlink() or path.is_junction() or path.stat().st_size > 65536:
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('schema') != 1 or data.get('fingerprint') != fingerprint:
            return None
        games = data.get('games')
        if not isinstance(games, dict) or len(games) > 1000:
            return None
        if any(not isinstance(game, str) or not game or len(game) > 500 or game != game.casefold()
               or not isinstance(stem, str) or not stem or len(stem) > 120 or '/' in stem or '\\' in stem
               for game, stem in games.items()):
            return None
        return games
    except (OSError, ValueError, UnicodeError):
        return None


def _save_builtin_index_cache(path: Path, fingerprint: str, games: dict[str, str]) -> None:
    temporary = None
    try:
        if path.is_symlink() or path.is_junction():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.builtin-index-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'schema': 1, 'fingerprint': fingerprint, 'games': games}, stream)
        temporary.chmod(0o600)
        temporary.replace(path)
    except OSError:
        pass  # a performance cache must never prevent startup
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def builtin_game_index(archipelago_dir: Path, *, cache_path: Path | None = None) -> dict[str, str]:
    """Best-effort static index game name -> builtin world folder stem.

    This avoids importing all worlds merely to decide which builtin folder must be
    hidden when a session supplies an alternate APWorld for the same game.
    """
    worlds_dir = archipelago_dir / "worlds"
    result: dict[str, str] = {}
    if not worlds_dir.is_dir():
        return result
    fingerprint = _builtin_index_fingerprint(worlds_dir) if cache_path is not None else None
    if fingerprint is not None:
        cached = _read_builtin_index_cache(cache_path, fingerprint)
        if cached is not None:
            return cached
    for entry in worlds_dir.iterdir():
        if not entry.is_dir() or entry.name.startswith(("_", ".")):
            continue
        games: set[str] = set()
        manifest = entry / "archipelago.json"
        if manifest.is_file():
            try:
                raw = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("game"):
                    games.add(str(raw["game"]).strip())
            except Exception:
                pass
        # Scan every Python module directly inside the world package.  Some core
        # worlds keep their World class outside __init__.py/world.py.  This is a
        # static AST scan only: no world code is imported or executed.
        for candidate in entry.glob("*.py"):
            games.update(_class_game_names(candidate))
        for game in games:
            if game:
                result.setdefault(game.casefold(), entry.name)
    if fingerprint is not None:
        _save_builtin_index_cache(cache_path, fingerprint, result)
    return result


def install_builtin_world_filter(archipelago_dir: Path, user_dir: Path, explicit_stems: set[str]) -> set[str]:
    custom_world_dir = user_dir / "worlds"
    custom_games: set[str] = set()
    if custom_world_dir.is_dir():
        for apworld in custom_world_dir.glob("*.apworld"):
            game = _manifest_game_from_apworld(apworld)
            if game:
                custom_games.add(game)
    index = builtin_game_index(archipelago_dir)
    hide = {stem for stem in explicit_stems if stem}
    for game in custom_games:
        stem = index.get(game.casefold())
        if stem:
            hide.add(stem)

    if not hide:
        return hide
    worlds_dir = (archipelago_dir / "worlds").resolve()
    real_scandir = os.scandir

    def filtered_scandir(path):  # type: ignore[no-untyped-def]
        try:
            candidate = Path(path).resolve()
        except Exception:
            return real_scandir(path)
        if candidate != worlds_dir:
            return real_scandir(path)
        return iter([entry for entry in real_scandir(path) if Path(entry.name).stem not in hide])

    os.scandir = filtered_scandir  # type: ignore[assignment]
    return hide


def configure_runtime(archipelago_dir: Path, user_dir: Path, explicit_stems: set[str]) -> set[str]:
    import sys
    sys.path.insert(0, str(archipelago_dir))
    os.chdir(archipelago_dir)
    import Utils  # type: ignore
    Utils.user_path.cached_path = str(user_dir)
    return install_builtin_world_filter(archipelago_dir, user_dir, explicit_stems)

# --- Darwin compatibility helpers for community APWorlds with vendored binary deps ---

import contextlib
import platform
import shutil
import subprocess
import sys

_DK64_GAME = "Donkey Kong 64"
_DK64_PILLOW_VERSION = "12.1.1"


def _apworld_manifest(path: Path) -> dict:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            manifest_name = next(
                (n for n in zf.namelist() if n.replace("\\", "/").endswith("archipelago.json")),
                None,
            )
            if not manifest_name:
                return {}
            raw = json.loads(zf.read(manifest_name).decode("utf-8-sig"))
            return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _session_has_dk64(user_dir: Path) -> bool:
    worlds_dir = user_dir / "worlds"
    if not worlds_dir.is_dir():
        return False
    for path in worlds_dir.glob("*.apworld"):
        if path.stem.casefold() == "dk64":
            return True
        manifest = _apworld_manifest(path)
        if str(manifest.get("game") or "").strip().casefold() == _DK64_GAME.casefold():
            return True
    return False


def _purge_pil_modules() -> None:
    for name in list(sys.modules):
        if name == "PIL" or name.startswith("PIL."):
            sys.modules.pop(name, None)


def _validate_dk64_binary_deps(cache_dir: Path) -> tuple[bool, str]:
    cache_text = str(cache_dir)
    if cache_text not in sys.path:
        sys.path.insert(0, cache_text)
    _purge_pil_modules()
    try:
        import PIL  # type: ignore
        from PIL import Image, ImageEnhance  # type: ignore
        from PIL import _imaging  # type: ignore  # noqa: F401
        # Do NOT require/import pyxdelta here. DK64 ships its own platform
        # vendor bundle and adds that extracted directory to sys.path during
        # world import. Darwin only needs to override the incompatible Pillow
        # binary that caused the original `_imaging` failure. Requiring
        # pyxdelta in Darwin's private cache incorrectly rejected otherwise
        # usable DK64 APWorlds.
        # Force the compiled Pillow core to be touched; merely importing
        # PIL/__init__.py is not enough to prove the wheel matches this ABI.
        _ = Image.core
        _ = ImageEnhance.Contrast
        version = str(getattr(PIL, "__version__", "unknown"))
        return True, f"Pillow {version} (_imaging OK)"
    except Exception as exc:
        _purge_pil_modules()
        return False, f"{type(exc).__name__}: {exc}"


def _dk64_dependency_cache() -> Path:
    py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    platform_tag = f"{platform.system().lower()}-{platform.machine().lower() or 'unknown'}"
    return Path(__file__).resolve().parent / "data" / "_runtime_deps" / f"dk64-{py_tag}-{platform_tag}"


def prime_known_apworld_dependencies(user_dir: Path) -> list[str]:
    """Preload compatible binary dependencies for APWorlds that vendor ABI-bound wheels.

    DK64's APWorld currently extracts ``vendor/windows.zip`` to a temporary folder and
    inserts that folder at the front of ``sys.path`` during import.  If the bundled
    Pillow binary was built for another CPython ABI, ``from PIL import Image`` fails
    with ``cannot import name '_imaging'``.  Darwin solves this without modifying the
    APWorld: it installs a Pillow wheel matching *the Python that is running Darwin*
    into a persistent Darwin-owned cache and imports it before DK64 can prepend its
    temporary vendor directory.  Python then reuses the already-loaded compatible PIL.
    """
    notes: list[str] = []
    if not _session_has_dk64(user_dir):
        return notes

    cache_dir = _dk64_dependency_cache()
    ok, detail = _validate_dk64_binary_deps(cache_dir)
    if ok:
        notes.append(f"DK64 Pillow listo ({detail})")
        return notes

    # Rebuild only Darwin's private cache. Never touch the APWorld or Archipelago tree.
    shutil.rmtree(cache_dir, ignore_errors=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "--only-binary=:all:",
        "--upgrade",
        "--target",
        str(cache_dir),
        f"Pillow=={_DK64_PILLOW_VERSION}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except Exception as exc:
        raise RuntimeError(
            "DK64 necesita una copia compatible de Pillow, pero Darwin no pudo preparar la dependencia: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    if proc.returncode != 0:
        tail = " ".join((proc.stdout or "").split())[-1400:]
        raise RuntimeError(
            "DK64 necesita Pillow compatible con la versión de Python que ejecuta Darwin. "
            f"La instalación automática de Pillow {_DK64_PILLOW_VERSION} falló. Detalle: {tail}"
        )

    ok, detail = _validate_dk64_binary_deps(cache_dir)
    if not ok:
        raise RuntimeError(
            "Darwin preparó Pillow para DK64, pero no pudo cargar correctamente el módulo compilado `_imaging`. "
            f"Python: {sys.version.split()[0]} · detalle: {detail}"
        )
    notes.append(f"DK64 Pillow instalado y precargado ({detail})")
    return notes


@contextlib.contextmanager
def protect_archipelago_binary_dependencies(archipelago_dir: Path):
    """Block a custom world from deleting shared Archipelago binary dependencies.

    DK64's loader removes PIL/pyxdelta folders from Archipelago's shared ``lib`` before
    preferring its own vendor ZIP. Darwin preloads only a compatible Pillow; DK64 remains
    responsible for its vendored pyxdelta and other dependencies. Darwin generations share one bundled AP runtime, so
    allowing that mutation makes later sessions/restarts unpredictable.  This guard is
    narrowly scoped to those dependency names inside plausible Archipelago lib folders.
    """
    roots = []
    for candidate in (archipelago_dir / "lib", archipelago_dir.parent / "lib"):
        try:
            roots.append(candidate.resolve())
        except Exception:
            pass

    protected_prefixes = ("pil", "pillow", "pyxdelta")
    protected_zip_names = {"windows.zip", "linux.zip"}

    def is_protected(path_obj) -> bool:  # type: ignore[no-untyped-def]
        try:
            p = Path(path_obj).resolve()
        except Exception:
            return False
        for root in roots:
            try:
                if p.parent == root:
                    folded = p.name.casefold()
                    return folded.startswith(protected_prefixes) or folded in protected_zip_names
            except Exception:
                continue
        return False

    real_rmtree = shutil.rmtree
    real_remove = os.remove
    real_unlink = os.unlink

    def guarded_rmtree(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if is_protected(path):
            return None
        return real_rmtree(path, *args, **kwargs)

    def guarded_remove(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if is_protected(path):
            return None
        return real_remove(path, *args, **kwargs)

    def guarded_unlink(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if is_protected(path):
            return None
        return real_unlink(path, *args, **kwargs)

    shutil.rmtree = guarded_rmtree  # type: ignore[assignment]
    os.remove = guarded_remove  # type: ignore[assignment]
    os.unlink = guarded_unlink  # type: ignore[assignment]
    try:
        yield
    finally:
        shutil.rmtree = real_rmtree  # type: ignore[assignment]
        os.remove = real_remove  # type: ignore[assignment]
        os.unlink = real_unlink  # type: ignore[assignment]

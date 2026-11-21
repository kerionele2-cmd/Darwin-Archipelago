"""Build the Windows distribution: one launcher and one program directory.

The source checkout keeps its development layout. Only this explicitly selected
runtime is exported; local settings, sessions and virtual environments stay out.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import tempfile
import zipfile

from runtime_common import REQUIRED_ARCHIPELAGO_RUNTIME_FILES


ROOT = Path(__file__).resolve().parent
APP_DIRECTORY = "Farol"
LAUNCHER = "Farol.exe"
APP_MODULES = (
    "apworld_metadata.py",
    "durable_json.py", "integrity_checks.py", "protection_tab.py",
    "launcher_assets.py",
    "desktop_entry.py",
    "startup_ui.py",
    "windows_host.py",
    "app_icon.py",
    "actualizador.py", "update_lock.py", "update_tab.py",
    "ap_client.py", "archipelago_webhost.py", "bootstrap_archipelago.py",
    "bot.py", "bot_runner.py", "bot_supervisor.py", "process_lifetime.py", "config.py", "darwin_panel.py",
    "diagnosticar_salas.py", "event_utils.py", "generation.py", "hint_parser.py",
    "iniciar_darwin.py", "ingest.py", "multidata_reader.py",
    "native_generate_runner.py", "oneshot_text_client.py", "preflight_runner.py",
    "readiness.py", "rom_requirements_runner.py", "runtime_common.py",
    "session_actions.py", "session_overview.py", "status_panel.py", "storage.py",
)
REQUIRED_ROOT_FILES = (LAUNCHER, "INICIAR.bat", "INICIAR.vbs", ".env.example", "requirements.txt", "Diagnosticar_salas.bat", *APP_MODULES)
ROM_SUFFIXES = frozenset({
    ".z64", ".n64", ".v64", ".sfc", ".smc", ".nes", ".gb", ".gbc", ".gba",
    ".nds", ".3ds", ".iso", ".cia", ".gcm", ".wbfs", ".rvz", ".nsp", ".xci",
    ".gen", ".sms", ".gg", ".pce", ".a26",
})
EXCLUDED_DIRECTORY_NAMES = frozenset({
    ".git", ".github", ".venv", "venv", "__pycache__", "node_modules",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "logs",
})
EXCLUDED_RUNTIME_PATHS = (
    PurePosixPath("output"), PurePosixPath("Players"), PurePosixPath("test"),
    PurePosixPath("tests"), PurePosixPath("docs"), PurePosixPath("deploy"),
    PurePosixPath("typings"),
)
PRIVATE_RUNTIME_FILENAMES = frozenset({
    ".env", "host.yaml", "_persistent_storage.yaml",
    ".archipelago-webhost-session.json", "status_panel.json", "lobby_panel.json",
})
TEMP_SUFFIXES = frozenset({".pyc", ".pyo", ".log", ".tmp", ".part"})


def _runtime_excluded(relative: PurePosixPath) -> bool:
    if any(part.startswith(".") or part in EXCLUDED_DIRECTORY_NAMES for part in relative.parts):
        return True
    if any(relative == part or part in relative.parents for part in EXCLUDED_RUNTIME_PATHS):
        return True
    if relative.name in PRIVATE_RUNTIME_FILENAMES:
        return True
    return relative.suffix.lower() in ROM_SUFFIXES | TEMP_SUFFIXES


def _safe_file(path: Path, source_root: Path) -> Path:
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"No se puede empaquetar un enlace: {path.relative_to(source_root)}")
    if not path.is_file():
        raise ValueError(f"Falta un archivo necesario: {path.relative_to(source_root)}")
    if not path.resolve().is_relative_to(source_root):
        raise ValueError("Un archivo queda fuera de la carpeta del programa.")
    return path


def _distribution_files(source_root: Path) -> list[tuple[Path, str]]:
    selected: list[tuple[Path, str]] = []
    for name in REQUIRED_ROOT_FILES:
        path = _safe_file(source_root / name, source_root)
        arcname = LAUNCHER if name == LAUNCHER else f"{APP_DIRECTORY}/{name}"
        selected.append((path, arcname))
    version = source_root / "VERSION.txt"
    if version.exists() or version.is_symlink():
        selected.append((_safe_file(version, source_root), f"{APP_DIRECTORY}/VERSION.txt"))

    runtime = source_root / "Archipelago"
    if runtime.is_symlink() or runtime.is_junction() or not runtime.is_dir():
        raise ValueError("Falta la carpeta runtime Archipelago o es un enlace.")
    for name in REQUIRED_ARCHIPELAGO_RUNTIME_FILES:
        if not (runtime / name).is_file():
            raise ValueError(f"El runtime de Archipelago está incompleto: falta {name}.")
    for directory, subdirs, filenames in os.walk(runtime, followlinks=False):
        parent = Path(directory)
        for name in list(subdirs):
            candidate = parent / name
            rel = PurePosixPath(candidate.relative_to(runtime).as_posix())
            if _runtime_excluded(rel):
                subdirs.remove(name)
            elif candidate.is_symlink() or candidate.is_junction():
                raise ValueError(f"No se puede empaquetar un enlace: Archipelago/{rel}")
        for name in filenames:
            candidate = parent / name
            rel = PurePosixPath(candidate.relative_to(runtime).as_posix())
            if _runtime_excluded(rel):
                continue
            selected.append((
                _safe_file(candidate, source_root),
                f"{APP_DIRECTORY}/Archipelago/{rel}",
            ))
    return sorted(selected, key=lambda item: item[1])


def empaquetar(source_root: Path | str, output_path: Path | str) -> Path:
    """Atomically write a clean ZIP and return its absolute path.

    Every required module must exist, including the first-start helper and the
    session overview. Symlinks/junctions in selected runtime paths are rejected,
    while ignored private directories are never traversed. Required binary and
    compressed resources are retained byte-for-byte.
    """
    source_root = Path(source_root).resolve(strict=True)
    output_path = Path(output_path).absolute()
    files = _distribution_files(source_root)
    if output_path.is_symlink() or output_path.is_junction():
        raise ValueError("La salida no puede ser un enlace.")
    if any(path.resolve() == output_path.resolve() for path, _ in files):
        raise ValueError("El ZIP de salida no puede reemplazar un archivo del programa.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent, delete=False,
        ) as handle:
            temporary = Path(handle.name)
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path, name in files:
                archive.write(path, name)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise ValueError("La comprobación de integridad del ZIP falló.")
        temporary.replace(output_path)
        return output_path
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origen", type=Path, default=ROOT)
    parser.add_argument("--salida", type=Path, default=ROOT / "actualizaciones" / "Farol_organizado.zip")
    args = parser.parse_args()
    result = empaquetar(args.origen, args.salida)
    print(f"Distribucion preparada: {result}")
    print(f"Tamano del ZIP: {result.stat().st_size / 1048576:.1f} MiB")
    print("Contenido visible: Farol.exe y carpeta Farol.")
    print("No incluye credenciales, sesiones, ROMs ni entornos virtuales.")


if __name__ == "__main__":
    main()

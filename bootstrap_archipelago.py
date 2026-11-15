from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import venv
from pathlib import Path

from runtime_common import missing_archipelago_runtime_files

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
AP_DIR = ROOT / "Archipelago"
EXPECTED_AP_VERSION = "0.6.8"


def check_python() -> None:
    if sys.version_info[:2] != (3, 12):
        raise SystemExit(
            "Este paquete esta configurado para Python 3.12.x de 64 bits. "
            f"Detectado: {sys.version.split()[0]}"
        )
    if sys.maxsize <= 2**32:
        raise SystemExit("Necesitas Python de 64 bits.")


def run(cmd: list[str], *, cwd: Path | None = None) -> None:
    print("\n> " + " ".join(cmd))
    env = dict(os.environ, PIP_NO_INPUT="1", PIP_DISABLE_PIP_VERSION_CHECK="1", GIT_TERMINAL_PROMPT="0")
    subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, check=True,
        stdin=subprocess.DEVNULL, env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )


def venv_python() -> Path:
    return VENV / "Scripts" / "python.exe" if os.name == "nt" else VENV / "bin" / "python"


def create_venv() -> None:
    py_path = venv_python()
    if py_path.exists():
        try:
            probe = subprocess.run(
                [str(py_path), "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor} {64 if sys.maxsize > 2**32 else 32}')"],
                capture_output=True,
                text=True,
                check=True,
                stdin=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(
                "No pude verificar el entorno .venv existente. No lo he borrado ni modificado. "
                "Conserva una copia o renombra esa carpeta antes de preparar un entorno nuevo."
            ) from exc
        if probe.stdout.strip() != "3.12 64":
            raise RuntimeError(
                "El entorno .venv existente no usa Python 3.12 de 64 bits. "
                "No lo he borrado ni modificado. Conserva una copia o renombra esa carpeta "
                "antes de preparar un entorno nuevo."
            )
    else:
        if VENV.exists() and any(VENV.iterdir()):
            raise RuntimeError(
                "La carpeta .venv existente no contiene el Python esperado para este sistema. "
                "No la he borrado ni modificado. Conserva una copia o renombrala antes de continuar."
            )
        print("Creando entorno virtual .venv con Python 3.12...")
        venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(VENV)
    py = str(py_path)
    run([py, "-m", "pip", "install", "--upgrade", "pip", "setuptools>=75,<81", "wheel"], cwd=ROOT)
    run([py, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], cwd=ROOT)


def detect_version() -> str:
    utils = AP_DIR / "Utils.py"
    if not utils.exists():
        return "desconocida"
    text = utils.read_text(encoding="utf-8", errors="replace")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return match.group(1) if match else "desconocida"


def verify_bundled_archipelago() -> None:
    missing = missing_archipelago_runtime_files(AP_DIR)
    if missing:
        shown = "\n".join(f"  - {rel}" for rel in missing)
        raise RuntimeError(
            "La copia incluida de Archipelago esta incompleta. No voy a descargar el ZIP de codigo fuente de GitHub "
            "porque no contiene todos los recursos runtime que necesita el generador.\n"
            f"Faltan:\n{shown}\n"
            "Vuelve a extraer el paquete Farol Archipelago REMAKE completo."
        )
    version = detect_version()
    if version != EXPECTED_AP_VERSION:
        raise RuntimeError(
            f"Farol REMAKE requiere Archipelago {EXPECTED_AP_VERSION}; la carpeta incluida reporta {version}."
        )


def install_archipelago_dependencies() -> None:
    py = str(venv_python())
    core_requirements = AP_DIR / "requirements.txt"
    if not core_requirements.is_file() or not (AP_DIR / "ModuleUpdate.py").is_file():
        raise RuntimeError("Faltan los requisitos o ModuleUpdate.py de Archipelago.")
    print("\nInstalando dependencias de Archipelago.")
    # ModuleUpdate invokes pip without propagating installation errors. Execute
    # each declared requirements file directly and keep its constraints/hashes.
    run([py, "-m", "pip", "install", "-r", str(core_requirements)], cwd=AP_DIR)
    for requirements in sorted((AP_DIR / "worlds").glob("*/requirements.txt")):
        run([
            py, "-m", "pip", "install", "-r", str(requirements),
            "--constraint", str(core_requirements),
        ], cwd=AP_DIR)
    run([py, "-m", "pip", "check"], cwd=ROOT)


def make_env() -> None:
    env = ROOT / ".env"
    example = ROOT / ".env.example"
    if not env.exists():
        shutil.copy2(example, env)
        print("\nSe creo la plantilla de configuracion. INICIAR.bat abrira el panel para continuar.")


def main() -> None:
    check_python()
    print(f"Python detectado: {sys.version.split()[0]} ({sys.executable})")
    verify_bundled_archipelago()
    print(f"Archipelago incluido y verificado: {detect_version()}")
    create_venv()
    install_archipelago_dependencies()
    make_env()
    print("\n============================================")
    print("INSTALACION TERMINADA")
    print("Ejecuta INICIAR.bat en la carpeta principal para abrir Farol Panel.")
    print("============================================")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nERROR: {exc}")
        raise

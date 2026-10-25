from __future__ import annotations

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
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)


def venv_python() -> Path:
    return VENV / "Scripts" / "python.exe"


def create_venv() -> None:
    if venv_python().exists():
        try:
            probe = subprocess.run(
                [str(venv_python()), "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                capture_output=True,
                text=True,
                check=True,
            )
            if probe.stdout.strip() != "3.12":
                print(f"El .venv existente usa Python {probe.stdout.strip()}; se recreara con Python 3.12...")
                shutil.rmtree(VENV)
        except Exception:
            print("El .venv existente no se pudo validar; se recreara con Python 3.12...")
            shutil.rmtree(VENV, ignore_errors=True)
    if not venv_python().exists():
        print("Creando entorno virtual .venv con Python 3.12...")
        venv.EnvBuilder(with_pip=True).create(VENV)
    py = str(venv_python())
    run([py, "-m", "pip", "install", "--upgrade", "pip", "setuptools", "wheel"])
    run([py, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])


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
            "Vuelve a extraer el paquete Darwin Archipelago REMAKE completo."
        )
    version = detect_version()
    if version != EXPECTED_AP_VERSION:
        raise RuntimeError(
            f"Darwin REMAKE requiere Archipelago {EXPECTED_AP_VERSION}; la carpeta incluida reporta {version}."
        )


def install_archipelago_dependencies() -> None:
    py = str(venv_python())
    module_update = AP_DIR / "ModuleUpdate.py"
    if not module_update.exists():
        raise RuntimeError("No encuentro ModuleUpdate.py en Archipelago.")
    print("\nInstalando dependencias de Archipelago.")
    print("Si Archipelago pide confirmacion, presiona ENTER para continuar.\n")
    run([py, str(module_update)], cwd=AP_DIR)


def make_env() -> None:
    env = ROOT / ".env"
    example = ROOT / ".env.example"
    if not env.exists():
        shutil.copy2(example, env)
        print("\nSe creo .env. Debes abrirlo y poner DISCORD_TOKEN y DISCORD_GUILD_ID.")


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
    print("1) Abre .env y configura Discord.")
    print("2) Ejecuta start.bat para iniciar el bot.")
    print("============================================")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nERROR: {exc}")
        raise

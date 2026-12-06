from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import venv
import zipfile
from pathlib import Path

from runtime_common import missing_archipelago_runtime_files

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
AP_DIR = ROOT / "Archipelago"
EXPECTED_AP_VERSION = "0.6.8"
RELEASE_TAG = f"archipelago-{EXPECTED_AP_VERSION}"
RELEASE_ASSET = f"archipelago-runtime-{EXPECTED_AP_VERSION}.zip"
MAX_RUNTIME_ARCHIVE_BYTES = 128 * 1024 * 1024
ALLOWED_DOWNLOAD_HOSTS = {
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
    "media.githubusercontent.com",
}


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        target = urllib.parse.urlsplit(new_url)
        if (
            target.scheme != "https"
            or target.hostname not in ALLOWED_DOWNLOAD_HOSTS
            or target.port not in (None, 443)
            or target.username
            or target.password
        ):
            raise RuntimeError("GitHub redirigió la descarga de Archipelago a una dirección no permitida.")
        redirected = super().redirect_request(request, response, code, message, headers, new_url)
        if redirected is not None and target.hostname != urllib.parse.urlsplit(request.full_url).hostname:
            redirected.remove_header("Authorization")
            redirected.remove_header("Accept")
        return redirected


def _open_github(url: str, *, accept: str, credential: dict | None, timeout: int = 60):
    headers = {"User-Agent": "Farol-Bootstrap/1", "Accept": accept}
    if credential and credential.get("password"):
        headers["Authorization"] = "Bearer " + credential["password"]
    request = urllib.request.Request(url, headers=headers)
    return urllib.request.build_opener(_ReleaseRedirect()).open(request, timeout=timeout)


def _download_bytes(url: str, *, accept: str, credential: dict | None, max_bytes: int) -> bytes:
    with _open_github(url, accept=accept, credential=credential, timeout=30) as response:
        length = response.headers.get("Content-Length")
        if length and int(length) > max_bytes:
            raise RuntimeError("La respuesta de GitHub supera el tamaño permitido.")
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise RuntimeError("La respuesta de GitHub supera el tamaño permitido.")
        return data


def _download_to_file(url: str, destination: Path, *, credential: dict | None) -> None:
    total = 0
    with _open_github(url, accept="application/octet-stream", credential=credential, timeout=180) as response:
        length = response.headers.get("Content-Length")
        if length and int(length) > MAX_RUNTIME_ARCHIVE_BYTES:
            raise RuntimeError("El archivo de Archipelago en GitHub supera el límite permitido.")
        with destination.open("wb") as stream:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_RUNTIME_ARCHIVE_BYTES:
                    raise RuntimeError("La descarga de Archipelago superó el límite permitido.")
                stream.write(chunk)


def _safe_extract_runtime(archive_path: Path, staging_dir: Path) -> Path:
    with zipfile.ZipFile(archive_path, "r") as archive:
        for info in archive.infolist():
            normalized = info.filename.replace("\\", "/")
            parts = [part for part in normalized.split("/") if part not in ("", ".")]
            mode = info.external_attr >> 16
            if (
                normalized.startswith("/")
                or ":" in normalized
                or ".." in parts
                or stat.S_ISLNK(mode)
            ):
                raise RuntimeError("El paquete de Archipelago contiene rutas o enlaces no válidos.")
        archive.extractall(staging_dir)

    nested = staging_dir / "Archipelago"
    if nested.is_dir() and (nested / "Utils.py").is_file():
        return nested
    if (staging_dir / "Utils.py").is_file():
        return staging_dir
    raise RuntimeError("El archivo descargado no contiene la estructura esperada de Archipelago.")


def download_archipelago_runtime() -> None:
    from actualizador import AuthRequired, REPOSITORY, _git_credential

    release_url = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{RELEASE_TAG}"
    credential = None
    try:
        credential = _git_credential(interactive=False)
    except AuthRequired:
        credential = None

    print(f"\nDescargando Archipelago {EXPECTED_AP_VERSION} desde GitHub Releases...", flush=True)
    try:
        raw_release = _download_bytes(
            release_url,
            accept="application/vnd.github+json",
            credential=credential,
            max_bytes=512 * 1024,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            try:
                credential = _git_credential(interactive=True)
                raw_release = _download_bytes(
                    release_url,
                    accept="application/vnd.github+json",
                    credential=credential,
                    max_bytes=512 * 1024,
                )
            except (AuthRequired, urllib.error.HTTPError) as retry_exc:
                raise RuntimeError(
                    "No se pudo acceder al lanzamiento de Archipelago en GitHub. "
                    "Inicia sesión con una cuenta de GitHub con acceso al repositorio."
                ) from retry_exc
        else:
            raise RuntimeError(
                f"GitHub devolvió un error ({exc.code}) al buscar el paquete de Archipelago."
            ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            "No se pudo conectar con GitHub para descargar Archipelago. Comprueba tu conexión a internet."
        ) from exc

    try:
        release = json.loads(raw_release.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError("GitHub devolvió información no válida del lanzamiento de Archipelago.") from exc

    assets = release.get("assets") if isinstance(release, dict) else None
    asset = next(
        (item for item in (assets or []) if isinstance(item, dict) and item.get("name") == RELEASE_ASSET),
        None,
    )
    if not asset or not asset.get("url"):
        raise RuntimeError(
            f"No se encontró el archivo {RELEASE_ASSET} dentro del lanzamiento {RELEASE_TAG} en GitHub."
        )

    with tempfile.TemporaryDirectory(prefix=".archipelago-dl-", dir=ROOT) as temporary:
        temp_root = Path(temporary)
        archive_path = temp_root / RELEASE_ASSET
        extract_dir = temp_root / "extracted"
        extract_dir.mkdir()
        try:
            _download_to_file(str(asset["url"]), archive_path, credential=credential)
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(
                "La descarga de Archipelago se interrumpió. Vuelve a intentarlo cuando tengas conexión estable."
            ) from exc

        print("Descomprimiendo Archipelago...", flush=True)
        extracted_ap = _safe_extract_runtime(archive_path, extract_dir)
        missing = missing_archipelago_runtime_files(extracted_ap)
        if missing:
            raise RuntimeError("El paquete descargado de Archipelago está incompleto.")

        if AP_DIR.exists():
            if AP_DIR.is_symlink() or AP_DIR.is_junction():
                raise RuntimeError("La carpeta Archipelago existente es un enlace y no se reemplazará.")
            shutil.rmtree(AP_DIR)
        shutil.move(str(extracted_ap), str(AP_DIR))
    print(f"Archipelago {EXPECTED_AP_VERSION} descargado correctamente.", flush=True)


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
    if missing_archipelago_runtime_files(AP_DIR):
        download_archipelago_runtime()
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

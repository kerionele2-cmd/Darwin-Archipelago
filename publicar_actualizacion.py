"""Build a deterministic bot-only update and publish its manifest last.

This developer command never reads local settings or sessions and does not log
in to GitHub. Commit the resulting manifest and content-named package together.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import zipfile

from crear_distribucion import APP_MODULES


ROOT = Path(__file__).resolve().parent
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_UNPACKED_BYTES = 24 * 1024 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
PYTHON_VERSION = "3.12"
ARCHIPELAGO_VERSION = "0.6.8"
_VERSION = re.compile(r"(?:Farol|Darwin) Archipelago REMAKE ((?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5}))")
_SAFE_NAMES = frozenset((*APP_MODULES, "VERSION.txt", ".env.example", "requirements.txt"))


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _require_plain_file(path: Path) -> None:
    if _is_link(path):
        raise ValueError(f"No se puede publicar un enlace: {path.name}")
    if not path.is_file():
        raise ValueError(f"Falta un archivo necesario: {path.name}")


def _validate_output_path(path: Path) -> None:
    for parent in (path, *path.parents):
        if _is_link(parent):
            raise ValueError("La carpeta de publicación no puede contener enlaces.")
    if path.exists() and not path.is_dir():
        raise ValueError("La salida debe ser una carpeta de publicación.")


def _validate_target(path: Path) -> None:
    if _is_link(path) or (path.exists() and not path.is_file()):
        raise ValueError(f"La salida no puede reemplazar un enlace o una carpeta: {path.name}")


def _read_payload(root: Path) -> dict[str, bytes]:
    # Import the installed updater contract, never a module from --origen. A
    # development fixture may contain a placeholder actualizador.py as data.
    from actualizador import UPDATABLE_FILES

    names = tuple(UPDATABLE_FILES)
    if (not all(isinstance(name, str) for name in names)
            or len(set(name.casefold() for name in names)) != len(names)
            or set(names) != _SAFE_NAMES):
        raise ValueError("La lista del actualizador no coincide con los módulos completos de Farol.")
    payload = {}
    for name in sorted(names):
        if Path(name).name != name or ":" in name or "\\" in name:
            raise ValueError("La actualización solo puede contener archivos conocidos del programa.")
        source = root / name
        _require_plain_file(source)
        if source.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"El archivo supera el límite de actualización: {name}")
        content = source.read_bytes()
        if len(content) > MAX_FILE_BYTES:
            raise ValueError(f"El archivo supera el límite de actualización: {name}")
        payload[name] = content
    if sum(map(len, payload.values())) > MAX_UNPACKED_BYTES:
        raise ValueError("Los archivos superan el límite descomprimido de actualización.")
    return payload


def _version(payload: dict[str, bytes]) -> str:
    try:
        lines = payload["VERSION.txt"].decode("utf-8-sig").splitlines()
    except UnicodeError as exc:
        raise ValueError("VERSION.txt debe contener una versión válida en UTF-8.") from exc
    match = _VERSION.fullmatch(lines[0].strip()) if lines else None
    if not match:
        raise ValueError("VERSION.txt debe indicar Farol Archipelago REMAKE y una versión como 1.4.0.")
    runtime = re.search(r"^Base Archipelago:\s*(\d+\.\d+\.\d+)\b", "\n".join(lines), re.MULTILINE)
    if runtime is None or runtime.group(1) != ARCHIPELAGO_VERSION:
        raise ValueError("Esta publicación automática requiere el runtime compatible de Archipelago 0.6.8.")
    return match.group(1)


def _archive(payload: dict[str, bytes]) -> bytes:
    # Keep Darwin/ and darwin-bot filenames: deployed 1.x clients validate these.
    # They are transport identifiers; visible branding is Farol.
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, content in sorted(payload.items()):
            info = zipfile.ZipInfo(f"Darwin/{name}", date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    body = stream.getvalue()
    if len(body) > MAX_PACKAGE_BYTES:
        raise ValueError("El paquete supera el límite de descarga de actualización.")
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        expected = {f"Darwin/{name}" for name in payload}
        if set(archive.namelist()) != expected or archive.testzip() is not None:
            raise ValueError("El paquete no pasó su comprobación de integridad.")
        for name, content in payload.items():
            if archive.read(f"Darwin/{name}") != content:
                raise ValueError("El paquete cambió el contenido de un módulo.")
    return body


def _atomic_write(path: Path, body: bytes) -> None:
    _validate_target(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _immutable_write(path: Path, body: bytes) -> None:
    _validate_target(path)
    if path.exists():
        if path.read_bytes() != body:
            raise ValueError("El paquete inmutable ya existe con otro contenido; no se reemplazará.")
        return
    created = False
    try:
        with path.open("xb") as stream:
            created = True
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        # A concurrent publisher may have completed the same deterministic ZIP.
        _validate_target(path)
        if path.read_bytes() != body:
            raise ValueError("Otro proceso publicó un paquete diferente en la misma ruta.") from None
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


def publicar(root: Path | str = ROOT, output_dir: Path | str | None = None, *, notas: str = "") -> dict:
    """Publish a code snapshot, a manual bootstrap ZIP, then update.json.

    The immutable artifact is addressed by version and SHA-256 prefix. The JSON
    refers to that path, never to the mutable manual-download alias. Existing
    manifests survive invalid input or a failure before their final replacement.
    """
    root = Path(root).resolve(strict=True)
    output = Path(output_dir).absolute() if output_dir is not None else root / "actualizaciones"
    if not isinstance(notas, str) or len(notas) > 4000:
        raise ValueError("Las notas deben ser texto de hasta 4000 caracteres.")
    payload = _read_payload(root)
    version = _version(payload)
    body = _archive(payload)
    digest = hashlib.sha256(body).hexdigest()
    name = f"darwin-bot-{version}-{digest[:12]}.zip"
    _validate_output_path(output)
    package_dir = output / "paquetes"
    _validate_output_path(package_dir)
    package = package_dir / name
    alias = output / "actualizaciones_automaticas.zip"
    manifest_path = output / "update.json"
    for target in (package, alias, manifest_path):
        _validate_target(target)
    package_dir.mkdir(parents=True, exist_ok=True)
    _immutable_write(package, body)
    if hashlib.sha256(package.read_bytes()).hexdigest() != digest:
        raise ValueError("La copia publicada del paquete no coincide con su checksum.")
    _atomic_write(alias, body)
    manifest = {
        "schema": 1,
        "version": version,
        "package": f"actualizaciones/paquetes/{name}",
        "sha256": digest,
        "size": len(body),
        "python": PYTHON_VERSION,
        "archipelago": ARCHIPELAGO_VERSION,
        "requirements_sha256": hashlib.sha256(payload["requirements.txt"]).hexdigest(),
        "notes": notas.strip(),
    }
    encoded = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    _atomic_write(manifest_path, encoded)  # advertise only a complete, verified artifact
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origen", type=Path, default=ROOT)
    parser.add_argument("--salida", type=Path, help="Carpeta de publicación; por defecto actualizaciones/ del origen")
    parser.add_argument("--notas", default="", help="Notas breves de esta versión")
    args = parser.parse_args()
    result = publicar(args.origen, args.salida, notas=args.notas)
    print(f"Actualización preparada: Farol {result['version']}")
    print(f"Paquete: {result['package']} ({result['size']} bytes)")
    print(f"SHA-256: {result['sha256']}")
    print("Publica update.json y su paquete juntos; el ZIP manual es actualizaciones_automaticas.zip.")


if __name__ == "__main__":
    main()

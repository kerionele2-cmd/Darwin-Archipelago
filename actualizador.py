"""Authenticated, staged code updates; user data and Archipelago stay untouched."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib


REPOSITORY = "kerionele2-cmd/Darwin-Archipelago"
MANIFEST_PATH = "actualizaciones/update.json"
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_UNPACKED_BYTES = 24 * 1024 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_FILES = 128
UPDATABLE_FILES = (
    "apworld_metadata.py",
    "durable_json.py", "integrity_checks.py", "protection_tab.py",
    "launcher_assets.py",
    "desktop_entry.py",
    "startup_ui.py",
    "windows_host.py",
    "app_icon.py",
    "ap_client.py", "archipelago_webhost.py", "bootstrap_archipelago.py",
    "bot.py", "bot_runner.py", "bot_supervisor.py", "process_lifetime.py", "config.py", "darwin_panel.py",
    "diagnosticar_salas.py", "event_utils.py", "generation.py", "hint_parser.py",
    "iniciar_darwin.py", "ingest.py", "multidata_reader.py", "native_generate_runner.py",
    "oneshot_text_client.py", "preflight_runner.py", "readiness.py", "rom_requirements_runner.py",
    "runtime_common.py", "session_actions.py", "session_overview.py", "status_panel.py", "storage.py",
    "actualizador.py", "update_lock.py", "update_tab.py", "VERSION.txt", ".env.example", "requirements.txt",
)
_VERSIONS = re.compile(r"^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$")
_HASH = re.compile(r"^[0-9a-f]{64}$")


def _allowed_name(name) -> bool:
    if not isinstance(name, str):
        return False
    if name in UPDATABLE_FILES:
        return True
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,80}\.py", name):
        return False
    return name[:-3].upper() not in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class UpdateError(RuntimeError):
    pass


class AuthRequired(UpdateError):
    pass


class IncompatibleUpdate(UpdateError):
    pass


class UpdateRecoveryRequired(UpdateError):
    pass


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _directory(path: Path) -> Path:
    if _linked(path) or (path.exists() and not path.is_dir()):
        raise UpdateError("La carpeta de actualizaciones no puede ser un enlace ni un archivo.")
    path.mkdir(exist_ok=True)
    return path


def _cache(root: Path) -> Path:
    return _directory(Path(root) / ".updates")


def _regular(path: Path) -> None:
    if _linked(path) or (path.exists() and not path.is_file()):
        raise UpdateError("Un archivo de actualización es un enlace o una ruta no válida.")


def _read_json(path: Path, default=None):
    _regular(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise UpdateError("No se pudo leer la información local de actualización.") from exc


def _write_json(path: Path, value) -> None:
    _regular(path)
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _version(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not _VERSIONS.fullmatch(value):
        raise UpdateError("La versión de actualización no es válida.")
    return tuple(map(int, value.split(".")))


def _version_text(text: str) -> str:
    match = re.search(r"(?:REMAKE\s+|^)([0-9]+\.[0-9]+\.[0-9]+)(?:\s|$)", text)
    if not match:
        raise UpdateError("No se reconoce la versión instalada de Farol.")
    _version(match[1])
    return match[1]


def current_version(root: Path) -> str:
    try:
        return _version_text((Path(root) / "VERSION.txt").read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise UpdateError("No se pudo leer VERSION.txt.") from exc


def preferences(root: Path) -> dict:
    try:
        value = _read_json(_cache(root) / "settings.json")
        if value is None:
            return {"automatic": True}
        return {"automatic": isinstance(value, dict) and value.get("automatic") is True}
    except (UpdateError, OSError):
        return {"automatic": False}


def set_automatic(root: Path, enabled: bool) -> None:
    _write_json(_cache(root) / "settings.json", {"automatic": bool(enabled)})


def last_result(root: Path) -> dict:
    try:
        value = _read_json(_cache(root) / "last_result.json", {})
        return value if isinstance(value, dict) else {}
    except (UpdateError, OSError):
        return {}


def _result(root: Path, status: str, message: str, **fields) -> dict:
    result = {"status": status, "message": message, **fields}
    _write_json(_cache(root) / "last_result.json", result)
    return result


def _best_result(root: Path, status: str, message: str, **fields) -> dict:
    result = {"status": status, "message": message, **fields}
    try:
        _result(root, status, message, **fields)
    except (OSError, UpdateError):
        pass
    return result


def validate_manifest(raw: dict) -> dict:
    if not isinstance(raw, dict) or type(raw.get("schema")) is not int or raw.get("schema") != 1:
        raise IncompatibleUpdate("Esta actualización requiere una instalación completa de Farol.")
    version = raw.get("version")
    _version(version)
    digest = raw.get("sha256")
    requirements_digest = raw.get("requirements_sha256")
    if not isinstance(digest, str) or not _HASH.fullmatch(digest):
        raise UpdateError("La verificación del paquete no es válida.")
    if not isinstance(requirements_digest, str) or not _HASH.fullmatch(requirements_digest):
        raise UpdateError("La verificación de dependencias no es válida.")
    package = raw.get("package")
    expected = f"actualizaciones/paquetes/darwin-bot-{version}-{digest[:12]}.zip"
    if package != expected:
        raise UpdateError("La ruta del paquete de actualización no es válida.")
    size = raw.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_PACKAGE_BYTES:
        raise UpdateError("El tamaño del paquete de actualización no es válido.")
    if raw.get("python") != "3.12" or raw.get("archipelago") != "0.6.8":
        raise IncompatibleUpdate("Esta versión necesita cambiar Python o Archipelago. Descarga la instalación completa.")
    notes = raw.get("notes", "")
    if not isinstance(notes, str) or len(notes) > 8000:
        raise UpdateError("Las notas de actualización no son válidas.")
    return {"schema": 1, "version": version, "package": package, "sha256": digest,
            "size": size, "python": "3.12", "archipelago": "0.6.8",
            "requirements_sha256": requirements_digest, "notes": notes}


def _compatible(root: Path, manifest: dict) -> None:
    if sys.version_info[:2] != (3, 12):
        raise IncompatibleUpdate("La actualización requiere Python 3.12. Usa la instalación completa.")
    try:
        requirements = (root / "requirements.txt").read_bytes()
        version_source = (root / "Archipelago" / "Utils.py").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise IncompatibleUpdate("No se pudo comprobar Archipelago y sus dependencias. Usa la instalación completa.") from exc
    found = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]', version_source, re.M)
    if not found or found[1] != manifest["archipelago"]:
        raise IncompatibleUpdate("La actualización requiere otro runtime de Archipelago. Usa la instalación completa.")
    if hashlib.sha256(requirements).hexdigest() != manifest["requirements_sha256"]:
        raise IncompatibleUpdate("Las dependencias cambiaron. Usa la instalación completa para actualizarlas.")


def _git_executable() -> str:
    found = shutil.which('git')
    if found:
        return found
    # A panel opened before Git was installed can still have the old PATH.
    # Check only standard installation locations; never run a shell search.
    for variable, suffix in (
        ('ProgramW6432', 'Git/cmd/git.exe'), ('ProgramFiles', 'Git/cmd/git.exe'),
        ('ProgramFiles(x86)', 'Git/cmd/git.exe'), ('LOCALAPPDATA', 'Programs/Git/cmd/git.exe'),
    ):
        prefix = os.environ.get(variable)
        if prefix:
            candidate = Path(prefix) / suffix
            if candidate.is_file():
                return str(candidate)
    raise AuthRequired(
        'No encuentro Git para Windows en este PC. Instálalo desde https://git-scm.com/download/win '
        'con Git Credential Manager y vuelve a abrir Farol.'
    )


def _git_options(environment: dict) -> dict:
    return dict(capture_output=True, text=True, encoding='utf-8', errors='replace', env=environment,
                **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))


def _credential_command(git: str, environment: dict) -> list[str]:
    options = _git_options(environment)
    try:
        configured = subprocess.run(
            [git, 'config', '--get-urlmatch', 'credential.helper', f'https://github.com/{REPOSITORY}.git'],
            stdin=subprocess.DEVNULL, timeout=5, **options,
        )
        if configured.returncode == 0 and configured.stdout.strip():
            return [git]
        if configured.returncode not in (0, 1):
            raise AuthRequired('Git no pudo leer su configuración. Repara la instalación de Git para Windows y vuelve a intentarlo.')
        for helper in ('manager', 'manager-core'):
            available = subprocess.run([git, f'credential-{helper}', '--version'],
                                       stdin=subprocess.DEVNULL, timeout=5, **options)
            if available.returncode == 0:
                # Configure this invocation only. Keep the user's global Git
                # configuration and other services' credentials unchanged.
                return [git, '-c', 'credential.helper=', '-c', f'credential.helper={helper}']
    except (OSError, subprocess.SubprocessError):
        raise AuthRequired('No pude comprobar el gestor de acceso de Git. Repara Git para Windows con Git Credential Manager y vuelve a intentarlo.') from None
    raise AuthRequired(
        'Git está instalado, pero no encuentro Git Credential Manager. '
        'Vuelve a ejecutar el instalador de Git para Windows y selecciona Git Credential Manager.'
    )


def _git_credential(*, interactive: bool = False) -> dict:
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0",
                       GCM_INTERACTIVE="Always" if interactive else "Never",
                       GCM_GUI_PROMPT='1' if interactive else '0')
    if interactive:
        # pythonw has no terminal. Request GCM's browser OAuth flow explicitly
        # rather than an invisible terminal or authentication-mode prompt.
        environment['GCM_GITHUB_AUTHMODES'] = 'browser'
    command = _credential_command(_git_executable(), environment)
    try:
        result = subprocess.run(
            [*command, '-c', f"credential.interactive={'true' if interactive else 'false'}", 'credential', 'fill'],
            input=f"protocol=https\nhost=github.com\npath={REPOSITORY}.git\n\n",
            timeout=300 if interactive else 10, **_git_options(environment),
        )
    except subprocess.TimeoutExpired:
        raise AuthRequired('Se agotó el tiempo para conectar GitHub. Pulsa Conectar GitHub y completa el inicio de sesión en el navegador.') from None
    except (OSError, subprocess.SubprocessError):
        raise AuthRequired('No pude ejecutar el acceso de Git. Repara Git para Windows con Git Credential Manager y vuelve a intentarlo.') from None
    fields = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in ("username", "password") and value and "\r" not in value and "\n" not in value:
            fields[key] = value
    if result.returncode != 0 or not fields.get("password"):
        # Helper output can contain credentials. Classify known causes without
        # ever showing stdout/stderr or an exception from the subprocess.
        error = (result.stderr or '').casefold()
        if any(word in error for word in ('cancelled', 'canceled', 'user cancelled', 'user canceled')):
            raise AuthRequired('El inicio de sesión en GitHub se canceló. Pulsa Conectar GitHub para volver a intentarlo.')
        if any(word in error for word in ('could not resolve', 'unable to resolve', 'unable to connect',
                                         'network is unreachable', 'connection timed out', 'certificate')):
            raise AuthRequired('Git no pudo establecer una conexión segura con GitHub. Comprueba la conexión y la fecha y hora de Windows.')
        if any(word in error for word in ('is not a git command', 'is not recognized', 'not found')):
            raise AuthRequired('El gestor de acceso configurado en Git no está disponible. Repara Git para Windows e incluye Git Credential Manager.')
        if not interactive:
            raise AuthRequired('Conecta GitHub para acceder a las actualizaciones del repositorio privado.')
        raise AuthRequired(
            'Git no pudo abrir o completar el acceso en el navegador. '
            'Repara Git para Windows con Git Credential Manager y vuelve a pulsar Conectar GitHub.'
        )
    fields['_git_command'] = command
    return fields


class _GithubRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        target = urllib.parse.urlsplit(new_url)
        allowed = {"api.github.com", "raw.githubusercontent.com", "objects.githubusercontent.com", "media.githubusercontent.com"}
        if (target.scheme != "https" or target.hostname not in allowed or target.port not in (None, 443)
                or target.username or target.password):
            raise UpdateError("GitHub redirigió la descarga a una dirección no permitida.")
        redirected = super().redirect_request(request, response, code, message, headers, new_url)
        if redirected is not None and target.hostname != urllib.parse.urlsplit(request.full_url).hostname:
            redirected.remove_header("Authorization")
        return redirected


def _request(url: str, credential: dict | None, max_bytes: int) -> bytes:
    media_type = ("application/vnd.github.raw+json" if "/contents/" in urllib.parse.urlsplit(url).path
                  else "application/vnd.github+json")
    headers = {"User-Agent": "Farol-Updater/1", "Accept": media_type}
    if credential and credential.get("password"):
        headers["Authorization"] = "Bearer " + credential["password"]
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.build_opener(_GithubRedirect()).open(request, timeout=20) as response:
            length = response.headers.get("Content-Length")
            if length and int(length) > max_bytes:
                raise UpdateError("La descarga supera el tamaño permitido.")
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise UpdateError("La descarga supera el tamaño permitido.")
            return data
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise AuthRequired("No se pudo acceder a la actualización privada. Conecta una cuenta de GitHub con acceso al repositorio.") from None
        raise UpdateError("GitHub no pudo entregar la actualización. Inténtalo más tarde.") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UpdateError("No se pudo descargar la actualización. Comprueba la conexión e inténtalo más tarde.") from None


def _fetch(path: str, credential: dict | None, max_bytes: int) -> bytes:
    quoted = urllib.parse.quote(path, safe="/")
    return _request(f"https://api.github.com/repos/{REPOSITORY}/contents/{quoted}?ref=main", credential, max_bytes)


def connect_github(root: Path) -> str:
    credential = _git_credential(interactive=True)
    _request(f"https://api.github.com/repos/{REPOSITORY}", credential, 1024 * 1024)
    # Git's normal credential approval stores it through the configured helper
    # (normally Windows Credential Manager); no token enters Farol's files.
    value = (f"protocol=https\nhost=github.com\npath={REPOSITORY}.git\n"
             f"username={credential.get('username', 'oauth2')}\npassword={credential['password']}\n\n")
    try:
        command = credential.get('_git_command') or [_git_executable()]
        environment = dict(os.environ, GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='Never', GCM_GUI_PROMPT='0')
        result = subprocess.run([*command, 'credential', 'approve'], input=value,
                                timeout=15, **_git_options(environment))
        if result.returncode != 0:
            raise OSError("credential approval failed")
    except (OSError, subprocess.SubprocessError):
        raise AuthRequired("GitHub respondió, pero Git no pudo guardar la sesión. Revisa Git Credential Manager.") from None
    return "GitHub conectado. Las próximas comprobaciones usarán tu sesión guardada."


def _archive_path(root: Path, manifest: dict) -> Path:
    return _directory(_cache(root) / "packages") / f"{manifest['sha256']}.zip"


def _payload(archive: bytes, manifest: dict) -> dict[str, bytes]:
    if len(archive) != manifest["size"] or hashlib.sha256(archive).hexdigest() != manifest["sha256"]:
        raise UpdateError("El paquete está incompleto o no coincide con su verificación SHA-256.")
    payload = {}
    seen = set()
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            if len(package.infolist()) > MAX_PACKAGE_FILES:
                raise UpdateError("El paquete contiene demasiados archivos.")
            for info in package.infolist():
                path = info.filename
                pieces = path.split("/")
                mode = info.external_attr >> 16
                if (len(pieces) != 2 or pieces[0] != "Darwin" or not _allowed_name(pieces[1])
                        or "\\" in path or ":" in path or info.is_dir()
                        or stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG))
                        or path.casefold() in seen or info.flag_bits & 1):
                    raise UpdateError("El paquete contiene rutas, enlaces o archivos no permitidos.")
                if info.file_size > MAX_FILE_BYTES:
                    raise UpdateError("Un archivo de actualización supera el tamaño permitido.")
                total += info.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise UpdateError("El paquete descomprimido supera el tamaño permitido.")
                seen.add(path.casefold())
                body = package.read(info)
                if pieces[1].endswith(".py"):
                    try:
                        compile(body, pieces[1], "exec")
                    except (SyntaxError, ValueError, UnicodeError) as exc:
                        raise UpdateError("Un módulo de la actualización no es compatible con este Python.") from exc
                payload[pieces[1]] = body
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError, ValueError) as exc:
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("El paquete de actualización no es un ZIP válido.") from exc
    if "VERSION.txt" not in payload or "requirements.txt" not in payload:
        raise UpdateError("El paquete no incluye la versión y las dependencias necesarias.")
    try:
        if _version_text(payload["VERSION.txt"].decode("utf-8")) != manifest["version"]:
            raise UpdateError("La versión del paquete no coincide con el manifiesto.")
    except UnicodeError as exc:
        raise UpdateError("La versión del paquete no es válida.") from exc
    if hashlib.sha256(payload["requirements.txt"]).hexdigest() != manifest["requirements_sha256"]:
        raise UpdateError("Las dependencias del paquete no coinciden con el manifiesto.")
    return payload


def pending_info(root: Path) -> dict | None:
    try:
        value = _read_json(_cache(root) / "pending.json")
        return validate_manifest(value) if value is not None else None
    except (UpdateError, OSError):
        return None


def check_and_stage(root: Path, *, interactive_login: bool = False) -> dict:
    root = Path(root).resolve()
    try:
        credential = _git_credential(interactive=interactive_login)
        raw = _fetch(MANIFEST_PATH, credential, 65536)
        try:
            manifest = validate_manifest(json.loads(raw))
        except (ValueError, TypeError) as exc:
            raise UpdateError("GitHub devolvió un manifiesto no válido.") from exc
        if _version(manifest["version"]) <= _version(current_version(root)):
            return {"status": "current", "version": current_version(root), "message": "Farol está actualizado."}
        _compatible(root, manifest)
        archive_path = _archive_path(root, manifest)
        _regular(archive_path)
        archive = None
        if archive_path.exists():
            try:
                if archive_path.stat().st_size != manifest["size"]:
                    raise UpdateError("El paquete guardado está incompleto.")
                archive = archive_path.read_bytes()
                _payload(archive, manifest)
            except UpdateError:
                # A failed disk write or a damaged cache must be repairable
                # with Buscar ahora, without making the user find hidden files.
                archive_path.unlink()
                archive = None
        if archive is None:
            archive = _fetch(manifest["package"], credential, manifest["size"])
            _payload(archive, manifest)
        if not archive_path.exists():
            temporary = archive_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            try:
                with temporary.open("xb") as stream:
                    stream.write(archive)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(archive_path)
            finally:
                temporary.unlink(missing_ok=True)
        _write_json(_cache(root) / "pending.json", manifest)
        return {"status": "ready", "version": manifest["version"], "notes": manifest["notes"],
                "message": f"Farol {manifest['version']} está descargado. Se instalará al volver a abrir con el bot apagado."}
    except AuthRequired as exc:
        return {"status": "auth_required", "message": str(exc)}
    except IncompatibleUpdate as exc:
        return {"status": "incompatible", "message": str(exc)}
    except (UpdateError, OSError) as exc:
        return {"status": "error", "message": str(exc) if isinstance(exc, UpdateError) else "No se pudo preparar la actualización."}


def _replace(source: Path, target: Path) -> None:
    source.replace(target)


def _journal_records(root: Path, journal: dict):
    if (not isinstance(journal, dict) or journal.get("schema") != 1
            or journal.get("state") not in ("applying", "committed")
            or not re.fullmatch(r"[0-9a-f]{32}", str(journal.get("backup", "")))
            or not isinstance(journal.get("files"), list)
            or not 2 <= len(journal["files"]) <= MAX_PACKAGE_FILES):
        raise UpdateRecoveryRequired("La recuperación necesita revisar el registro de actualización; no se abrirá una copia incompleta.")
    seen = set()
    for item in journal["files"]:
        if (not isinstance(item, dict) or not _allowed_name(item.get("name"))
                or not isinstance(item.get("existed"), bool) or item["name"].casefold() in seen
                or not _HASH.fullmatch(str(item.get("sha256", "")))):
            raise UpdateRecoveryRequired("El registro de recuperación no es válido.")
        seen.add(item["name"].casefold())
    if not {"version.txt", "requirements.txt"} <= seen:
        raise UpdateRecoveryRequired("El registro de recuperación está incompleto.")
    backup = _directory(_directory(_cache(root) / "backups") / journal["backup"])
    return backup, journal["files"]


def _finish_committed(root: Path) -> bool:
    try:
        cache = _cache(root)
        version = current_version(root)
    except (OSError, UpdateError):
        return False
    pending_clean = True
    try:
        pending = _read_json(cache / "pending.json")
        # A separate check may already have staged a subsequent version. Its
        # pending package belongs to that future update, not this transaction.
        if pending is not None and _version(validate_manifest(pending)["version"]) <= _version(version):
            (cache / "pending.json").unlink(missing_ok=True)
    except (OSError, UpdateError):
        pending_clean = False
    cleaned = False
    if pending_clean:
        try:
            (cache / "journal.json").unlink(missing_ok=True)
            cleaned = True
        except OSError:
            pass
    _best_result(root, "installed", f"Farol {version} está instalado.", version=version)
    return cleaned


def _recover(root: Path) -> str:
    cache = _cache(root)
    try:
        journal = _read_json(cache / "journal.json")
    except (UpdateError, OSError) as exc:
        raise UpdateRecoveryRequired("No se pudo leer el registro de recuperación. No se abrirá una copia incompleta.") from exc
    if journal is None:
        return "none"
    try:
        backup, records = _journal_records(root, journal)
    except (UpdateError, OSError) as exc:
        raise UpdateRecoveryRequired("No se pudo validar el registro de recuperación. No se abrirá una copia incompleta.") from exc
    if journal["state"] == "committed":
        try:
            valid = all(not _linked(root / item["name"])
                        and hashlib.sha256((root / item["name"]).read_bytes()).hexdigest() == item["sha256"]
                        for item in records)
        except OSError:
            valid = False
        if valid:
            return "committed" if _finish_committed(root) else "committed_retained"
        # A committed journal whose files do not match (e.g. a filesystem loss)
        # is restored, never advertised as an installed application.
        journal["state"] = "applying"
    try:
        for item in records:
            target = root / item["name"]
            _regular(target)
            if item["existed"]:
                saved = backup / item["name"]
                _regular(saved)
                if not saved.is_file():
                    raise OSError("missing recovery file")
                descriptor, temporary_name = tempfile.mkstemp(prefix=".darwin-restore-", dir=root)
                os.close(descriptor)
                temporary = Path(temporary_name)
                try:
                    shutil.copy2(saved, temporary)
                    _replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
            else:
                target.unlink(missing_ok=True)
        (cache / "journal.json").unlink()
        return "restored"
    except (OSError, UpdateError) as exc:
        raise UpdateRecoveryRequired(
            "No se pudo restaurar la versión anterior. Cierra las otras ventanas de Farol y vuelve a abrir; tus partidas están conservadas."
        ) from exc


def _trim_backups(root: Path) -> None:
    backups = _directory(_cache(root) / "backups")
    entries = sorted((p for p in backups.iterdir() if re.fullmatch(r"[0-9a-f]{32}", p.name)
                      and p.is_dir() and not _linked(p)), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in entries[3:]:
        shutil.rmtree(old)


def apply_pending(root: Path, automatic: bool = True) -> bool:
    from update_lock import InstallationBusy, InstallationLease
    root = Path(root).resolve()
    phase = "comprobar los archivos de actualización"
    # Determine recovery obligations before optional cache handling. A linked
    # cache or an unreadable journal must not disguise an interrupted commit as
    # an ordinary unavailable update and let the launcher import mixed files.
    try:
        directory = root / ".updates"
        if _linked(directory):
            raise UpdateRecoveryRequired("La carpeta de recuperación no puede ser un enlace. No se abrirá una copia incompleta.")
        try:
            (directory / "journal.json").lstat()
            has_journal = True
        except FileNotFoundError:
            has_journal = False
    except OSError as exc:
        raise UpdateRecoveryRequired("No se pudo comprobar el registro de recuperación. No se abrirá una copia incompleta.") from exc
    try:
        cache = _cache(root)
        journal_path = cache / "journal.json"
        if not has_journal and automatic and not preferences(root)["automatic"]:
            return False
        if not has_journal and not (cache / "pending.json").exists():
            return False
        with ExitStack() as leases:
            leases.enter_context(InstallationLease(root, "panel"))
            leases.enter_context(InstallationLease(root, "bot"))
            recovered = _recover(root)
            if recovered == "committed":
                return True
            if recovered == "committed_retained":
                # Files already match the committed update. Re-executing on
                # every launch while a cleanup file is locked would loop.
                return False
            if recovered == "restored":
                try:
                    (cache / "pending.json").unlink(missing_ok=True)
                except OSError:
                    pass
                _best_result(root, "rolled_back", "Se restauró la versión anterior después de un cierre interrumpido.")
                return True  # Reload old restored code before any app imports.
            if automatic and not preferences(root)["automatic"]:
                return False
            raw = _read_json(cache / "pending.json")
            if raw is None:
                return False
            manifest = validate_manifest(raw)
            if _version(manifest["version"]) <= _version(current_version(root)):
                try:
                    (cache / "pending.json").unlink(missing_ok=True)
                except OSError:
                    pass
                previous = last_result(root)
                if previous.get("status") != "installed" or previous.get("version") != current_version(root):
                    _best_result(root, "current", "La versión instalada ya es igual o más reciente.")
                return False
            _compatible(root, manifest)
            package = _archive_path(root, manifest)
            _regular(package)
            payload = _payload(package.read_bytes(), manifest)
            for name in payload:
                _regular(root / name)
            backup = _directory(_directory(cache / "backups") / uuid.uuid4().hex)
            records = []
            phase = "guardar el respaldo de la versión anterior"
            for name in payload:
                target = root / name
                exists = target.exists()
                if exists:
                    # Windows _commit/FlushFileBuffers requires a writable
                    # handle. Flushing a reopened "rb" backup aborts every
                    # installation on Windows before its journal is created.
                    saved = backup / name
                    with target.open("rb") as source, saved.open("xb") as destination:
                        shutil.copyfileobj(source, destination)
                        destination.flush()
                        os.fsync(destination.fileno())
                    shutil.copystat(target, saved)
                records.append({"name": name, "existed": exists,
                                "sha256": hashlib.sha256(payload[name]).hexdigest()})
            with tempfile.TemporaryDirectory(prefix="staging-", dir=cache) as temporary:
                phase = "preparar los archivos nuevos"
                stage = Path(temporary)
                for name, content in payload.items():
                    with (stage / name).open("xb") as stream:
                        stream.write(content)
                        stream.flush()
                        os.fsync(stream.fileno())
                journal = {"schema": 1, "state": "applying", "backup": backup.name, "files": records}
                _write_json(cache / "journal.json", journal)
                try:
                    phase = "sustituir los archivos del programa"
                    for name in sorted(payload, key=lambda value: (value == "VERSION.txt", value)):
                        _replace(stage / name, root / name)
                    journal["state"] = "committed"
                    _write_json(cache / "journal.json", journal)
                except (OSError, UpdateError):
                    _recover(root)
                    raise
            try:
                _finish_committed(root)
            except (OSError, UpdateError):
                pass
            try:
                _trim_backups(root)
            except (OSError, UpdateError):
                pass
            return True
    except InstallationBusy:
        if has_journal:
            raise UpdateRecoveryRequired("Otra ventana de Farol sigue usando una actualización pendiente de recuperación. Ciérrala y vuelve a abrir INICIAR.bat.") from None
        _best_result(root, "busy", "Cierra las otras ventanas de Farol y espera a que el bot esté apagado.")
        return False
    except UpdateRecoveryRequired as exc:
        _best_result(root, "recovery_required", str(exc))
        raise
    except IncompatibleUpdate as exc:
        _best_result(root, "incompatible", str(exc))
        return False
    except (UpdateError, OSError) as exc:
        if has_journal:
            raise UpdateRecoveryRequired("No se pudo completar la recuperación de una actualización. No se abrirá una copia incompleta.") from exc
        if isinstance(exc, UpdateError):
            message = str(exc)
        else:
            message = f"No se pudo instalar la actualización al {phase}; se conservó la versión anterior."
            code = getattr(exc, "winerror", None) or exc.errno
            if type(code) is int:
                message += f" Código del sistema: {code}."
            if isinstance(exc, PermissionError):
                message += " Cierra otras ventanas de Farol y comprueba que puedas escribir en su carpeta."
        _best_result(root, "error", message)
        return False


def _show_install_error(message: str) -> None:
    try:
        from tkinter import messagebox
        messagebox.showerror("Farol no se actualizó", message)
    except Exception:
        pass


def _install_and_open(root: Path) -> int:
    deadline = time.monotonic() + 15
    expected = pending_info(root)
    failed = False
    try:
        while True:
            installed = apply_pending(root, automatic=False)
            if installed or last_result(root).get("status") != "busy" or time.monotonic() >= deadline:
                break
            time.sleep(.25)
    except UpdateRecoveryRequired as exc:
        _show_install_error(str(exc))
        return 1
    except Exception:
        message = "La instalación se interrumpió. Vuelve a abrir INICIAR.bat para comprobar su recuperación; tus datos se conservan."
        _best_result(root, "error", message)
        _show_install_error(message)
        return 1
    result = last_result(root)
    try:
        complete = expected is not None and _version(current_version(root)) >= _version(expected["version"])
    except UpdateError:
        complete = False
    if not complete:
        failed = True
        message = result.get("message") if result.get("status") not in {"installed", "current"} else None
        message = message or "No había una actualización descargada para instalar. Busca una nueva versión en Actualizaciones."
        _show_install_error(str(message))
        if result.get("status") == "busy":
            return 1  # Never open another panel while an existing owner is busy.
    python = Path(sys.executable)
    if os.name == "nt" and python.with_name("pythonw.exe").is_file():
        python = python.with_name("pythonw.exe")
    subprocess.Popen([str(python), str(root / "iniciar_darwin.py"), "--panel"], cwd=root,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}))
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-and-open", action="store_true")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    arguments = parser.parse_args()
    raise SystemExit(_install_and_open(arguments.root.resolve()) if arguments.install_and_open else 0)

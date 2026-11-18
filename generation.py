from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from config import Config
from storage import SessionStore, StateError
from runtime_common import missing_archipelago_runtime_files
from multidata_reader import CATALOG_VERSION


_LOG_HEAD_BYTES = 256 * 1024
_LOG_TAIL_BYTES = 8 * 1024 * 1024
_CONSOLE_CHUNK_BYTES = 16 * 1024
console_log = logging.getLogger("darwin.generacion")
GENERATION_READ_POLL_SECONDS = 5.0
GENERATION_SILENCE_NOTICE_SECONDS = 60.0
_STAGE_MARKERS = (
    ("DARWIN_STAGE:runner_start", 18, "Arrancando el generador de Archipelago"),
    ("DARWIN_STAGE:checking_local_files", 20, "Comprobando archivos locales requeridos"),
    ("DARWIN_STAGE:preparing_dependencies", 21, "Preparando dependencias de los juegos"),
    ("DARWIN_STAGE:loading_runtime", 22, "Preparando el runtime de Archipelago"),
    ("DARWIN_STAGE:runtime_ready", 24, "Runtime de Archipelago preparado"),
    ("DARWIN_STAGE:generate_start", 30, "Cargando juegos de Archipelago {spoiler}"),
    ("Creating MultiWorld.", 36, "Creando regiones y ubicaciones"),
    ("Creating Items.", 42, "Creando los objetos de los jugadores"),
    ("Calculating Access Rules.", 48, "Calculando las reglas de acceso"),
    ("Running Item Plando.", 52, "Aplicando la configuración de plando"),
    ("Running Pre Main Fill.", 56, "Preparando el reparto de objetos"),
    ("Filling the multiworld with ", 62, "Repartiendo los objetos del multiworld"),
    ("Running pre-output steps.", 74, "Preparando los resultados"),
    ("Beginning output...", 80, "Creando archivos de salida"),
    ("Generating output files (", 84, "Generando archivos de los jugadores"),
    ("Calculating playthrough.", 88, "Calculando el recorrido de la seed"),
    ("Creating final archive at ", 92, "Creando el ZIP de la seed"),
    ("DARWIN_STAGE:generate_complete", 94, "Empaquetando resultado"),
)


class GenerationError(RuntimeError):
    def __init__(self, message: str, *, log_path: Path | None = None):
        super().__init__(message)
        self.log_path = log_path


class GenerationCancelled(GenerationError):
    """Raised when the organizer explicitly stops an in-progress generation."""


ProgressCallback = Callable[[int, str], Awaitable[None]]


@dataclass(frozen=True)
class GenerationResult:
    archive: Path
    elapsed_seconds: float
    log_tail: str
    attempts: int
    hint_catalog_ready: bool = True
    hint_catalog_error: str | None = None


class GenerationEngine:
    def __init__(self, config: Config, store: SessionStore):
        self.config = config
        self.store = store
        # Archipelago's source tree and custom_worlds scan are process-global at
        # import time. Child processes are isolated, but serialize staging/generation
        # to keep disk and CPU usage predictable on Windows.
        self._generation_lock = asyncio.Lock()
        # Track queued/running jobs so Discord can stop them safely.  The active
        # subprocess may be the preflight runner or Generate.py itself.
        self._active_keys: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._active_processes: dict[str, asyncio.subprocess.Process] = {}
        # Hint readers are optional and may run while the next seed is queued.
        # Never replace the generator's process handle with a reader's handle.
        self._hint_processes: dict[str, asyncio.subprocess.Process] = {}
        self._hint_build_locks: dict[str, asyncio.Lock] = {}
        self._hint_reader_lock = asyncio.Lock()

    def _prepare_workspace(self, key: str) -> tuple[Path, Path, Path, list[str], int]:
        runtime = self.store.runtime_dir(key)
        if runtime.exists():
            shutil.rmtree(runtime, ignore_errors=True)
        players = runtime / "Players"
        user_dir = runtime / "user"
        world_dir = user_dir / "worlds"
        out = self.store.output_dir(key)
        players.mkdir(parents=True, exist_ok=True)
        world_dir.mkdir(parents=True, exist_ok=True)
        out.mkdir(parents=True, exist_ok=True)
        yaml_records = self.store.yaml_records(key)
        if not yaml_records:
            raise GenerationError("No hay YAMLs cargados en esta sesión.")
        player_count = 0
        for rec in yaml_records:
            self._check_cancelled(key)
            src = self.store.yaml_path(key, rec.filename)
            if not src.exists():
                raise GenerationError(f"Falta el YAML `{rec.filename}` en disco.")
            self._copy_verified_input(src, players / rec.filename, rec.sha256)
            player_count += max(1, len(rec.slots))
        if player_count > self.config.max_players:
            raise GenerationError(f"La sesión tiene {player_count} slots y el máximo es {self.config.max_players}.")

        staged: dict[str, str] = {}
        override_stems: list[str] = []
        for rec in self.store.apworld_records(key):
            self._check_cancelled(key)
            src = self.store.apworld_path(key, rec.filename)
            if not src.exists():
                raise GenerationError(f"Falta el APWorld `{rec.filename}` en disco.")
            stage_name = f"{rec.package_root}.apworld" if rec.package_root else rec.filename
            # Keep the package's exact inferred root spelling. Do not repack or edit it.
            folded = stage_name.casefold()
            if folded in staged:
                raise GenerationError(
                    f"Dos APWorlds intentarían cargarse como `{stage_name}`: `{staged[folded]}` y `{rec.filename}`. "
                    "Quita una de las versiones."
                )
            staged[folded] = rec.filename
            self._copy_verified_input(src, world_dir / stage_name, rec.sha256)
            override_stems.append(Path(stage_name).stem)
        # Only retire a previous result after every input was copied and checked.
        # A missing/changed input must leave that previous archive available.
        for p in out.iterdir():
            if p.is_file():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p)
        return players, user_dir, out, override_stems, player_count

    @staticmethod
    def _copy_verified_input(source: Path, destination: Path, expected: str | None) -> None:
        digest = hashlib.sha256()
        try:
            with source.open('rb') as incoming, destination.open('wb') as outgoing:
                before = os.fstat(incoming.fileno())
                for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
                    digest.update(chunk)
                    outgoing.write(chunk)
                after = os.fstat(incoming.fileno())
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise GenerationError(f'El archivo `{source.name}` cambió durante la preparación. Vuelve a intentarlo cuando termine de copiarse.')
            if expected and re.fullmatch(r'[a-fA-F0-9]{64}', expected) and digest.hexdigest() != expected.lower():
                # Confirm a stable mismatch; never blame a transient read or a
                # changing file. Normal copies require no extra disk pass.
                again = hashlib.sha256()
                with source.open('rb') as incoming:
                    for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
                        again.update(chunk)
                current = source.stat()
                if (current.st_mtime_ns, current.st_size) != (after.st_mtime_ns, after.st_size) or again.digest() != digest.digest():
                    raise GenerationError(f'El archivo `{source.name}` está cambiando. Vuelve a intentarlo cuando termine de copiarse.')
                raise GenerationError(f'Comprobé dos veces que `{source.name}` no coincide con la copia recibida. Revisa Protección o vuelve a subir ese archivo. Los originales y el ZIP anterior se conservan.')
            shutil.copystat(source, destination)
        except BaseException as exc:
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise GenerationError(f'No se pudo leer o copiar `{source.name}`. Puede estar bloqueado; vuelve a intentarlo. Esto no confirma que esté dañado.') from exc
            raise

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def is_generating(self, key: str) -> bool:
        return key in self._active_keys

    def _check_cancelled(self, key: str) -> None:
        event = self._cancel_events.get(key)
        if event is not None and event.is_set():
            raise GenerationCancelled("Generación detenida por el organizador.")

    async def _terminate_process(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        # On Windows, taskkill /T also closes child processes/dialogs spawned by
        # community worlds.  Fall back to Process.kill everywhere else.
        if os.name == "nt" and process.pid:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=8)
            except Exception:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        else:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=8)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass

    async def cancel(self, key: str) -> bool:
        """Request cancellation of a queued/running generation for *key*."""
        if key not in self._active_keys:
            return False
        event = self._cancel_events.get(key)
        if event is not None:
            event.set()
        process = self._active_processes.get(key)
        if process is not None and process.returncode is None:
            await self._terminate_process(process)
        return True

    async def preflight(self, key: str, *, workspace: tuple[Path, Path, Path, list[str], int] | None = None) -> dict:
        players, user_dir, _out, override_stems, _count = workspace or await asyncio.to_thread(self._prepare_workspace, key)
        cmd = [
            sys.executable,
            str(Path(__file__).resolve().with_name("preflight_runner.py")),
            "--archipelago-dir", str(self.config.archipelago_dir),
            "--user-dir", str(user_dir),
            "--players-dir", str(players),
        ]
        for stem in override_stems:
            cmd += ["--override-world", stem]
        self._check_cancelled(key)
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(Path(__file__).resolve().parent),
            # The desktop supervisor reserves the bot's stdin as its lifetime
            # pipe. Workers must never inherit it or wait for console input.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=self._env(),
            limit=8 * 1024 * 1024,
        )
        self._active_processes[key] = process
        try:
            raw, _ = await asyncio.wait_for(process.communicate(), timeout=self.config.preflight_timeout_seconds)
        except asyncio.TimeoutError as exc:
            await self._terminate_process(process)
            raise GenerationError("El preflight de Archipelago tardó demasiado.") from exc
        finally:
            if self._active_processes.get(key) is process:
                self._active_processes.pop(key, None)
        self._check_cancelled(key)
        text = raw.decode("utf-8", errors="replace")
        marker = None
        for line in text.splitlines():
            if line.startswith("__DARWIN_PREFLIGHT__:"):
                marker = line[len("__DARWIN_PREFLIGHT__:"):]
        if marker:
            try:
                payload = json.loads(marker)
            except json.JSONDecodeError:
                payload = {"ok": False, "fatal": "Respuesta JSON inválida del preflight."}
        else:
            payload = {"ok": False, "fatal": text[-3500:] or f"preflight code {process.returncode}"}
        if not payload.get("ok"):
            missing = payload.get("missing") or []
            if missing:
                lines = ["Archipelago 0.6.8 no pudo encontrar/cargar el world solicitado por estos YAML:"]
                for item in missing[:8]:
                    line = f"• `{item.get('file')}` → **{item.get('game')}**"
                    if item.get("name"):
                        line += f" (slot `{item.get('name')}`)"
                    reason = str(item.get("reason") or "").strip()
                    if reason:
                        compact = " ".join(reason.split())[-500:]
                        line += f" — {compact}"
                    lines.append(line)
                lines.append("Farol no modificó el YAML ni el APWorld; revisa/elimina/reemplaza el archivo indicado.")
                raise GenerationError("\n".join(lines))
            fatal = str(payload.get("fatal") or text[-2500:] or "Preflight falló.")
            raise GenerationError(f"Preflight de Archipelago falló: {fatal}")
        return payload

    async def _run_attempt(
        self,
        *,
        key: str,
        players: Path,
        user_dir: Path,
        out: Path,
        override_stems: list[str],
        player_count: int,
        race: bool,
        spoiler: bool,
        seed: int | None,
        progress: ProgressCallback | None,
    ) -> tuple[int, str]:
        cmd = [
            sys.executable,
            # Archipelago's release build uses optimize=1 (setup.py). Match
            # that mode in this child instead of enabling source/debug-only
            # assertions that are absent from the official desktop generator.
            "-O",
            str(Path(__file__).resolve().with_name("native_generate_runner.py")),
            "--archipelago-dir", str(self.config.archipelago_dir),
            "--user-dir", str(user_dir),
            "--players-dir", str(players),
            "--output-dir", str(out),
            "--multi", str(player_count),
            "--spoiler", "2" if spoiler else "0",
        ]
        if race:
            cmd.append("--race")
        if seed is not None:
            cmd += ["--seed", str(seed)]
        for stem in override_stems:
            cmd += ["--override-world", stem]

        self._check_cancelled(key)
        generation_env = self._env()
        # Pin exactly level 1: an inherited -OO environment would also discard
        # docstrings that community worlds may use. The bot itself stays normal.
        generation_env["PYTHONOPTIMIZE"] = "1"
        console_log.info("Generación %s: iniciando el proceso de Archipelago (optimización 1).", key)
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(Path(__file__).resolve().parent),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=generation_env,
            limit=8 * 1024 * 1024,
        )
        self._active_processes[key] = process
        console_log.info("Generación %s: proceso creado, PID %s; esperando su primera salida.", key, process.pid)
        assert process.stdout is not None
        started = time.monotonic()
        # Buffer acotado: un multi grande puede escribir cientos de MB de log. Se conserva el
        # inicio (versión/worlds cargados) y el final (traceback), que es lo que sirve al diagnóstico.
        head_buf = bytearray()
        tail_buf = bytearray()
        dropped = 0
        tail = b""
        last_activity = started
        last_wait_notice = started
        stage_seen: set[str] = set()
        current_percent = 18
        current_label = "Esperando la primera salida del generador"

        # Some community worlds can spend several minutes doing CPU-heavy work
        # without writing anything to stdout. Silence is therefore not proof that
        # Archipelago is frozen. Older Farol builds killed a healthy generation
        # after 180 seconds with no output, which is especially common on large
        # multiworlds. Keep a generous hard cap for genuinely stuck processes, but
        # never terminate only because stdout is quiet.
        hard_timeout = max(float(self.config.generation_timeout_seconds), 3600.0)
        read_poll = GENERATION_READ_POLL_SECONDS

        while True:
            self._check_cancelled(key)
            now = time.monotonic()
            if now - started > hard_timeout:
                await self._terminate_process(process)
                self._active_processes.pop(key, None)
                partial = self._join_log(head_buf, tail_buf, dropped)
                log_path = self.store.generation_log_path(key)
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(
                    partial + f"\n\nDARWIN_TIMEOUT: generation exceeded {int(hard_timeout)} seconds.\n",
                    encoding="utf-8", errors="replace",
                )
                raise GenerationError(
                    f"La generación superó {int(hard_timeout // 60)} minutos. "
                    "Farol la canceló para evitar un proceso bloqueado; revisa `generation_error.log`.",
                    log_path=log_path,
                )

            # Keep the Discord progress message informative during long silent
            # phases without treating the silence as an error.
            if (now - last_activity >= GENERATION_SILENCE_NOTICE_SECONDS
                    and now - last_wait_notice >= GENERATION_SILENCE_NOTICE_SECONDS):
                last_wait_notice = now
                console_log.info(
                    "Generación %s: %s; %.0f s transcurridos, %.0f s sin salida. "
                    "Que el proceso siga abierto no confirma que avance.",
                    key, current_label, now - started, now - last_activity,
                )
                if progress:
                    elapsed_min = max(1, int((now - started) // 60))
                    silent_min = max(1, int((now - last_activity) // 60))
                    await progress(
                        current_percent,
                        f"{current_label} · {elapsed_min} min transcurridos · "
                        f"sin nueva salida {silent_min} min · avance sin confirmar; revisa CMD / Consola",
                    )

            try:
                chunk = await asyncio.wait_for(process.stdout.read(65536), timeout=read_poll)
            except asyncio.TimeoutError:
                continue
            if not chunk:
                break
            last_activity = time.monotonic()
            # Forward actual stdout/stderr to the panel while generation is
            # running. Oversized chunks keep their beginning and end for the
            # live view; the diagnostic buffer below retains the original.
            self._log_console_chunk(key, chunk)
            if len(head_buf) < _LOG_HEAD_BYTES:
                head_buf += chunk[: _LOG_HEAD_BYTES - len(head_buf)]
            tail_buf += chunk
            if len(tail_buf) > _LOG_TAIL_BYTES * 5 // 4:
                cut = len(tail_buf) - _LOG_TAIL_BYTES
                del tail_buf[:cut]
                dropped += cut
            # Solo se buscan los marcadores de etapa en bytes sobre el trozo nuevo más una cola
            # corta (sin decodificar 256 KiB a texto por cada lectura de 64 KiB).
            if len(stage_seen) < len(_STAGE_MARKERS):
                scan = tail + chunk
                for marker, pct, label in _STAGE_MARKERS:
                    if marker not in stage_seen and marker.encode() in scan:
                        stage_seen.add(marker)
                        if pct >= current_percent:
                            current_percent = pct
                            current_label = label.format(spoiler="con spoiler" if spoiler else "sin spoiler")
                            if progress:
                                await progress(current_percent, current_label)
                tail = scan[-64:]
        rc = await process.wait()
        if self._active_processes.get(key) is process:
            self._active_processes.pop(key, None)
        self._check_cancelled(key)
        log_text = self._join_log(head_buf, tail_buf, dropped)
        if rc != 0:
            # Native failures may produce no Python traceback at all. Preserve
            # the OS exit code, especially Windows NTSTATUS access violations.
            log_text += f"\nDARWIN_PROCESS_EXIT: returncode={rc} hex=0x{rc & 0xFFFFFFFF:08X}\n"
        return rc, log_text

    @staticmethod
    def _log_console_chunk(key: str, chunk: bytes) -> None:
        if len(chunk) > _CONSOLE_CHUNK_BYTES:
            half = _CONSOLE_CHUNK_BYTES // 2
            omitted = len(chunk) - _CONSOLE_CHUNK_BYTES
            chunk = (chunk[:half]
                     + f"\n[Consola: se omitieron {omitted} bytes de este bloque]\n".encode("utf-8")
                     + chunk[-half:])
        text = chunk.decode("utf-8", errors="replace").rstrip("\r\n")
        if text:
            console_log.info("Generación %s:\n%s", key, text)

    @staticmethod
    def _join_log(head: bytearray, tail: bytearray, dropped: int) -> str:
        """Reconstruye el log a partir del inicio guardado y del final guardado.

        `tail` cubre los bytes [dropped, total) del flujo y `head` los primeros len(head).
        """
        if dropped == 0:
            data = bytes(tail)
        elif dropped <= len(head):
            data = bytes(head) + bytes(tail[len(head) - dropped:])
        else:
            omitted = dropped - len(head)
            data = (
                bytes(head)
                + f"\n\n[... Farol omitió {omitted} bytes del medio del log ...]\n\n".encode()
                + bytes(tail)
            )
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _failure_signature(log_text: str) -> str:
        candidates = []
        for line in log_text.splitlines():
            s = line.strip()
            if any(k in s for k in ("FillError", "Exception:", "ValueError:", "OptionError:", "RuntimeError:")):
                candidates.append(s)
        return candidates[-1] if candidates else ""

    @staticmethod
    def _invalid_option_detail(compact: str) -> str:
        """Explica el KeyError típico de Options.from_text: valor que el APWorld no reconoce."""
        m = re.search(
            r'Could not find option "(?P<value>[^"\r\n]+)" for "(?P<option>[^"\r\n]+)", known options are (?P<known>[^\r\n]+)',
            compact,
        )
        if not m:
            return ""
        known = m.group("known").strip().rstrip("'\"").replace("\\'", "'")
        if len(known) > 400:
            known = known[:400].rsplit(",", 1)[0] + ", …"
        return (
            f"en la opción **{m.group('option')}** puso `{m.group('value')}`, que no existe en el APWorld cargado. "
            f"Valores válidos: `{known}`."
        )

    def _diagnose(self, key: str, log_text: str) -> str:
        compact = log_text[-16000:]

        # A previous Farol build disabled external weights with an empty
        # string. Archipelago resolves relative paths against Players/, so the
        # empty value became the Players directory and was then opened as a
        # YAML. Never blame a community APWorld for this internal runner error.
        if (
            re.search(r"Failed to read weights \([^\r\n]*[\\/]Players[\\/]?\)", compact, re.I)
            or re.search(r"ValueError: File [^\r\n]*[\\/]Players[\\/]? is invalid", compact, re.I)
        ):
            return (
                "Farol pasó por error la carpeta **Players** como si fuera un YAML de weights. "
                "Este es un fallo interno de la versión anterior, no de Sonic Mania ni de tus YAML/APWorlds. "
                "Actualiza `native_generate_runner.py`, reinicia Farol y vuelve a generar."
            )

        # DK64 v1.5.8 validates the base ROM during stage_assert_generate.
        # The traceback necessarily contains dk64.apworld, but in this case the
        # APWorld loaded correctly; the actual problem is the local ROM. Diagnose
        # that before the generic APWorld attribution below.
        if (
            "DARWIN_ERROR:dk64_rom_invalid" in compact
            or "Invalid DK64 ROM file" in compact
            or "Invalid DK64 ROM file, please make sure your ROM is a vanilla DK64 file in big endian" in compact
        ):
            m_crc = re.search(r"(?:DARWIN_ERROR:dk64_rom_invalid crc=|CRC32:\s*)([0-9A-Fa-f]{8})", compact)
            got = f" (CRC32 detectado: `{m_crc.group(1).upper()}`)" if m_crc else ""
            return (
                "El **APWorld de DK64 sí cargó**; el fallo es la ROM base de Donkey Kong 64" + got + ". "
                "DK64 v1.5.8 exige la ROM vanilla USA en **big endian** con CRC32 `D44B4FC6`. "
                "Coloca tu copia legal como `data/imports/dk64.z64` y vuelve a generar. "
                "Farol la validará antes de iniciar Archipelago."
            )
        if "DARWIN_ERROR:dk64_rom_missing" in compact or "No ROM file selected" in compact:
            return (
                "El **APWorld de DK64 sí cargó**, pero falta la ROM base requerida para generar. "
                "Coloca tu copia legal de Donkey Kong 64 USA, vanilla y big endian con CRC32 `D44B4FC6` "
                "como `data/imports/dk64.z64` y vuelve a generar."
            )

        if (
            "DARWIN_ERROR:oot_rom_missing" in compact
            or "Select Ocarina of Time ROM File" in compact
            or "DARWIN_INTERACTIVE_FILE_DIALOG_BLOCKED" in compact and "Ocarina of Time" in compact
        ):
            return (
                "La generación llegó correctamente a **Ocarina of Time**, pero falta su ROM base v1.0. "
                "Coloca tu copia legal de OoT dentro de `data/imports/` (el nombre puede ser cualquiera con "
                "extensión `.z64`, `.n64` o `.v64`). Farol validará automáticamente el MD5 aceptado por "
                "Archipelago y la preparará sin abrir ventanas ocultas."
            )

        # A console prompt cannot be answered through the desktop lifetime pipe.
        if "EOFError: EOF when reading a line" in compact:
            return (
                "El generador intentó pedir una respuesta por consola. Farol no puede contestar "
                "preguntas interactivas desde Discord; revisa la pregunta y el módulo que la hizo "
                "en CMD / Consola o en `generation_error.log`."
            )

        # Exact player/YAML path from Generate.py diagnostics.
        m = re.search(r"File ([^\r\n]+?\.(?:yaml|yml))(?: document #\d+)? .*? is invalid", compact, re.I)
        if not m:
            m = re.search(r"Exception reading settings in file ([^\r\n]+?\.(?:yaml|yml))", compact, re.I)
        if m:
            raw_name = Path(m.group(1).strip()).name
            session_yamls = {rec.filename.casefold(): rec.filename for rec in self.store.yaml_records(key)}
            actual_name = session_yamls.get(raw_name.casefold())
            if actual_name:
                detail = self._invalid_option_detail(compact)
                if detail:
                    return (
                        f"El generador rechazó el YAML **{actual_name}**: {detail} "
                        "Farol no lo modificó; corrige ese valor en el YAML (o usa la misma versión del APWorld con la "
                        "que se generó el YAML) y vuelve a generar."
                    )
                return (
                    f"El generador señala el YAML **{actual_name}**. Farol no lo modificó; "
                    "corrígelo o quítalo y vuelve a generar."
                )
            # Generate.py can inherit weights/meta paths from host.yaml.  Those
            # files are not session inputs and must never be blamed on a player.
            return (
                f"Archipelago intentó cargar el YAML externo **{raw_name}**, que no pertenece a este Archi. "
                "Farol aisló la generación para que no use weights/meta globales; reinicia el bot y vuelve a generar."
            )

        # Only attribute a generation failure to an APWorld when its filename
        # occurs inside the *final traceback*. Startup warnings (for example an
        # old/missing manifest warning) are not proof that the APWorld caused
        # the fatal exception.
        tb_pos = compact.rfind("Traceback (most recent call last):")
        fatal_region = compact[tb_pos:] if tb_pos >= 0 else ""
        ap_names = [rec.filename for rec in self.store.apworld_records(key)]
        for name in ap_names:
            if fatal_region and name.casefold() in fatal_region.casefold():
                rec = next((r for r in self.store.apworld_records(key) if r.filename == name), None)
                extra = f" · juego: **{rec.game}**" if rec and rec.game else ""
                version = f" · versión: `{rec.world_version}`" if rec and rec.world_version else ""
                return f"El error apunta al APWorld **{name}**{extra}{version}. Farol no lo reparó ni reempaquetó; revisa esa versión."

        # Fill errors usually include the affected slot in parentheses.
        m = re.search(r"Missing:.*?\(([^()\r\n]+)\)", compact, re.I | re.S)
        if m:
            slot = m.group(1).strip()
            for rec in self.store.yaml_records(key):
                if any(s.casefold() == slot.casefold() for s in rec.slots):
                    game = ""
                    try:
                        idx = [s.casefold() for s in rec.slots].index(slot.casefold())
                        if rec.games: game = rec.games[min(idx, len(rec.games)-1)]
                    except Exception:
                        pass
                    game_txt = f" ({game})" if game else ""
                    return f"El FillError afecta al slot **{slot}**{game_txt}, cargado desde **{rec.filename}**. Revisa ese YAML/APWorld; Farol no cambia su lógica."
        if "Fill.FillError" in compact:
            return "Archipelago produjo un **FillError**. Farol no altera items, reglas ni fillers; revisa los YAML/APWorlds indicados en `generation_error.log`."
        exit_code = re.search(r"DARWIN_PROCESS_EXIT: returncode=(-?\d+) hex=(0x[0-9A-F]{8})", compact)
        if exit_code and not fatal_region:
            return (
                f"El proceso de Archipelago terminó sin una excepción de Python registrada "
                f"(código {exit_code.group(1)} / {exit_code.group(2)}). "
                "Revisa `generation_error.log` para identificar la última fase; "
                "el registro no señala un YAML/APWorld concreto."
            )
        # The startup marker can precede megabytes of world/progress output.
        # Its absence from the traceback tail does not mean isolation failed.
        if "external_weights_meta=disabled_sentinel" not in log_text:
            return (
                "El generador terminó antes de confirmar su preparación. "
                "Revisa `generation_error.log` para identificar el error de arranque."
            )
        return "Archipelago rechazó la generación. Revisa `generation_error.log`; Farol conserva los YAML/APWorlds sin modificar su lógica."

    async def generate(
        self,
        key: str,
        *,
        race: bool = False,
        spoiler: bool = False,
        seed: int | None = None,
        progress: ProgressCallback | None = None,
    ) -> GenerationResult:
        if self.store.is_deleted(key):
            raise GenerationError("La sesión ya fue eliminada o se está limpiando.")
        if key in self._active_keys:
            raise GenerationError("Ya hay una generación en curso para este Archi.")
        self._active_keys.add(key)
        self._cancel_events[key] = asyncio.Event()
        try:
            async with self._generation_lock:
                self._check_cancelled(key)
                started = time.monotonic()
                missing_runtime = missing_archipelago_runtime_files(self.config.archipelago_dir)
                if missing_runtime:
                    shown = "\n".join(f"• `{rel}`" for rel in missing_runtime[:12])
                    raise GenerationError(
                        "La copia local de Archipelago 0.6.8 está incompleta; faltan recursos runtime:\n"
                        + shown
                        + "\nDarwin no intentará generar hasta que vuelvas a extraer el REMAKE completo."
                    )
                if progress: await progress(5, "Preparando archivos")
                # rmtree + copia de APWorlds (cientos de MB) fuera del event loop: antes congelaba
                # el bot (latidos del gateway, botones) durante la preparación.
                async with self.store.lock(key):
                    self.store.freeze_inputs(key)
                    preparation = asyncio.create_task(asyncio.to_thread(self._prepare_workspace, key))
                    try:
                        workspace = await asyncio.shield(preparation)
                    except asyncio.CancelledError:
                        # A cancelled await does not stop a disk-copy thread.
                        # Keep the session frozen until it actually finishes.
                        while not preparation.done():
                            try:
                                await asyncio.shield(preparation)
                            except asyncio.CancelledError:
                                continue
                            except Exception:
                                break
                        if not preparation.cancelled():
                            preparation.exception()
                        raise
                players, user_dir, out, override_stems, player_count = workspace
                # Modo rápido: no cargamos todos los APWorlds una segunda vez en un
                # proceso de preflight. Generate.py ya valida los mismos worlds/YAML y
                # produce un diagnóstico completo si algo falla. En multis grandes,
                # eliminar esa segunda importación reduce bastante el tiempo total.
                if progress: await progress(18, "Modo rápido: validación integrada en la generación")

                attempts = 1 if seed is not None else 3
                logs: list[str] = []
                previous_signature = ""
                for attempt in range(1, attempts + 1):
                    if progress:
                        await progress(26, f"Arrancando el generador · intento {attempt}/{attempts}")
                    rc, log_text = await self._run_attempt(
                        key=key, players=players, user_dir=user_dir, out=out,
                        override_stems=override_stems, player_count=player_count,
                        race=race, spoiler=spoiler, seed=seed, progress=progress,
                    )
                    logs.append(f"===== Intento {attempt}/{attempts} =====\n{log_text}")
                    if rc == 0:
                        archives = sorted(out.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
                        if not archives:
                            raise GenerationError("Archipelago terminó sin crear el ZIP de salida.")
                        archive = archives[0]
                        if archive.stat().st_size > self.config.max_generation_result_bytes:
                            raise GenerationError(
                                f"El ZIP generado supera el límite local de {self.config.max_generation_result_bytes // (1024*1024)} MB."
                            )
                        full_log = "\n\n".join(logs)
                        try: self.store.generation_log_path(key).unlink()
                        except FileNotFoundError: pass
                        self.store.set_generation(key, archive=archive)
                        # El catálogo de hints no es necesario para entregar/hostear
                        # la seed. /hint ya sabe construirlo bajo demanda. No hagamos
                        # esperar a todo el Discord por un paso opcional.
                        catalog_ready = self.hint_catalog(key) is not None
                        if progress: await progress(100, "Generación completada")
                        return GenerationResult(
                            archive=archive,
                            elapsed_seconds=time.monotonic() - started,
                            log_tail=full_log[-8000:],
                            attempts=attempt,
                            hint_catalog_ready=catalog_ready,
                            # Not prepared yet is normal lazy initialization,
                            # not a failed attempt to read the seed.
                            hint_catalog_error=None,
                        )

                    signature = self._failure_signature(log_text)
                    # Retry only stochastic Fill failures. Anything else is deterministic
                    # enough that retrying merely hides the real broken input.
                    retryable = "Fill.FillError" in log_text and seed is None
                    if not retryable:
                        break
                    if signature and signature == previous_signature:
                        break
                    previous_signature = signature

                full_log = "\n\n".join(logs)
                log_path = self.store.generation_log_path(key)
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(full_log, encoding="utf-8", errors="replace")
                raise GenerationError(self._diagnose(key, full_log), log_path=log_path)

            
        finally:
            process = self._active_processes.pop(key, None)
            if process is not None and process.returncode is None:
                await self._terminate_process(process)
            self._cancel_events.pop(key, None)
            self._active_keys.discard(key)
            self.store.unfreeze_inputs(key)

    def _catalog_source(self, key: str, archive: Path | None = None) -> dict | None:
        if self.store.is_deleted(key):
            return None
        try:
            current = self.store.generated_archive(key)
            if current is None:
                return None
            current = current.resolve(strict=True)
            if archive is not None and archive.resolve(strict=True) != current:
                return None
            stat = current.stat()
            generation = self.store.load(key).get("generation", {})
        except (OSError, ValueError, StateError):
            return None
        return {
            "archive": str(current), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "generation_created_at": generation.get("created_at"),
        }

    @staticmethod
    def _valid_hint_catalog(payload: object) -> bool:
        if not isinstance(payload, dict) or payload.get("catalog_version") != CATALOG_VERSION:
            return False
        slots, games = payload.get("slots"), payload.get("games")
        if not isinstance(slots, dict) or not slots or not isinstance(games, dict):
            return False
        return all(
            isinstance(name, str) and bool(name.strip()) and isinstance(entry, dict)
            and isinstance(entry.get("game"), str)
            and isinstance(entry.get("items", []), list)
            and isinstance(entry.get("fallback_items", []), list)
            for name, entry in slots.items()
        )

    async def build_hint_catalog(self, key: str, archive: Path, *, force: bool = False) -> dict:
        async with self._hint_build_locks.setdefault(key, asyncio.Lock()):
            source = self._catalog_source(key, archive)
            if source is None:
                raise GenerationError("No encuentro el ZIP de la generación actual para preparar las sugerencias de hints.")
            existing = self.hint_catalog(key)
            if existing is not None and not force:
                return existing
            # Existing multiworlds can all be restored at startup. Keep optional
            # readers serial instead of starting many large subprocesses at once.
            async with self._hint_reader_lock:
                if self._catalog_source(key, archive) != source:
                    raise GenerationError("La generación cambió antes de preparar los hints; se descartó la lectura anterior.")
                return await self._build_hint_catalog(key, archive, source)

    async def _build_hint_catalog(self, key: str, archive: Path, source: dict) -> dict:
        self._check_cancelled(key)
        cmd = [
            sys.executable,
            str(Path(__file__).resolve().with_name("multidata_reader.py")),
            "--archipelago-dir", str(self.config.archipelago_dir),
            "--archive", str(archive),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(Path(__file__).resolve().parent),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(),
            limit=8 * 1024 * 1024,
        )
        self._hint_processes[key] = proc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=45)
        except asyncio.CancelledError:
            await self._terminate_process(proc)
            raise
        except asyncio.TimeoutError:
            await self._terminate_process(proc)
            raise GenerationError("No pude construir el catálogo de hints a tiempo.")
        finally:
            if self._hint_processes.get(key) is proc:
                self._hint_processes.pop(key, None)
        self._check_cancelled(key)
        if proc.returncode != 0:
            detail = err.decode("utf-8", errors="replace")[-2000:]
            raise GenerationError(f"La seed se generó, pero no pude leer el `.archipelago` para hints: {detail}")
        try:
            payload = json.loads(out.decode("utf-8"))
        except Exception as exc:
            raise GenerationError("El catálogo de hints generado no es JSON válido.") from exc
        if not self._valid_hint_catalog(payload):
            raise GenerationError("El catálogo de hints no contiene una lista válida de slots y objetos.")
        if self._catalog_source(key, archive) != source:
            raise GenerationError("La generación cambió mientras se preparaban los hints; se descartó el catálogo anterior.")
        payload["_source"] = source
        target = self.store.hint_catalog_path(key)
        temporary: Path | None = None
        try:
            # Use a unique same-directory file; a partial JSON must never become
            # the live index, and failed reads must not overwrite a newer seed.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix=".hint-catalog-", suffix=".tmp",
                dir=target.parent, delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump(payload, output, ensure_ascii=False, indent=2)
            # No await between validation and replacement: session mutations
            # share this event loop, so publication cannot race another seed.
            if self._catalog_source(key, archive) != source:
                raise GenerationError("La generación cambió mientras se preparaban los hints; se descartó el catálogo anterior.")
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return payload

    def hint_catalog(self, key: str) -> dict | None:
        source = self._catalog_source(key)
        if source is None:
            return None
        path = self.store.hint_catalog_path(key)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not self._valid_hint_catalog(raw) or raw.get("_source") != source:
                return None
            return raw
        except Exception:
            return None

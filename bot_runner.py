"""Control del proceso del bot para la app de escritorio (sin tkinter, para poder probarlo)."""
from __future__ import annotations

import os
import queue
import subprocess
import threading
from pathlib import Path

from dotenv.main import DotEnv
from windows_host import desktop_python, host_environment

CONFLICT_EXIT_CODE = 3  # bot.py sale con 3 si otra copia ya está encendida
READY_MARKER = "Darwin listo"
STOP_FILE_NAME = "stop.request"  # la app lo crea; bot.py lo detecta y se apaga con calma
MAX_QUEUED_LINES = 3000
MAX_CONSOLE_LINE_CHARS = 4096


class RunnerError(RuntimeError):
    pass


def read_env(path: Path) -> dict[str, str]:
    """Read .env with the same parser/interpolation precedence as bot.py."""
    if os.environ.get("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}:
        return {}
    return {key: value for key, value in DotEnv(
        dotenv_path=path, override=False, encoding="utf-8",
    ).dict().items() if value is not None}


def runtime_environment(project_dir: Path) -> dict[str, str]:
    """Existing process variables win, as with load_dotenv(override=False)."""
    return {**read_env(project_dir / ".env"), **os.environ}


def resolve_data_dir(project_dir: Path, values: dict[str, str]) -> Path:
    path = Path(values.get("DATA_DIR", "./data"))
    return (path if path.is_absolute() else project_dir / path).resolve()


class BotRunner:
    def __init__(self, project_dir: Path, data_dir: Path | None = None, *, program: str = "bot"):
        if program not in {"bot", "stress"}:
            raise ValueError("El programa de Darwin no es válido.")
        if program == "stress" and data_dir is None:
            raise ValueError("La prueba necesita su propia carpeta de trabajo.")
        self.program = program
        self.project_dir = Path(project_dir).resolve()
        self._explicit_data_dir = (
            resolve_data_dir(self.project_dir, {"DATA_DIR": str(data_dir)})
            if data_dir is not None else None
        )
        self.environment = runtime_environment(self.project_dir)
        self.data_dir = self._explicit_data_dir or resolve_data_dir(self.project_dir, self.environment)
        self.proc: subprocess.Popen | None = None
        self.state = "off"  # off | starting | on | stopping
        self.exit_code: int | None = None
        self._lines: queue.Queue[str] = queue.Queue(maxsize=MAX_QUEUED_LINES)
        self._lines_lock = threading.Lock()
        self._dropped_lines = 0
        self._ready_seen = threading.Event()
        self._stop_lock = threading.Lock()
        self.instance_id: str | None = None

    # --- rutas ---
    def python_path(self) -> Path:
        return desktop_python(self.project_dir, 'bot') or self._plain_python_path()

    def _plain_python_path(self) -> Path:
        sub = Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"
        return self.project_dir / ".venv" / sub

    def check_ready(self) -> None:
        if not self.python_path().exists():
            raise RunnerError("No existe .venv. Ejecuta setup.bat primero.")
        if self.program == "bot" and not (self.project_dir / ".env").exists():
            raise RunnerError("No existe .env. Copia .env.example a .env y configura DISCORD_TOKEN.")
        if not (self.project_dir / "bot.py").exists():
            raise RunnerError("No encuentro bot.py en esta carpeta.")
        for helper in ("bot_supervisor.py", "process_lifetime.py", "update_lock.py"):
            if not (self.project_dir / helper).is_file():
                raise RunnerError(f"Falta {helper}. Reemplaza todos los archivos incluidos en la actualización.")
        if self.program == "stress":
            for helper in ("stress_runner.py", "resource_usage.py"):
                if not (self.project_dir / helper).is_file():
                    raise RunnerError(f"Falta {helper}. Instala la actualización completa.")

    # --- ciclo de vida ---
    def start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        self.check_ready()
        self.environment = runtime_environment(self.project_dir)
        self.data_dir = self._explicit_data_dir or resolve_data_dir(self.project_dir, self.environment)
        self.stop_file.unlink(missing_ok=True)  # una petición vieja no debe apagar la copia nueva
        self.instance_id = os.urandom(4).hex()
        env = dict(self.environment, DATA_DIR=str(self.data_dir),
                   PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8",
                   DARWIN_MANAGED_INSTANCE_ID=self.instance_id)
        command = [str(self.python_path()), "-u", "bot_supervisor.py"]
        native = Path(command[0]).name == 'DarwinBot.exe'
        if native:
            env = host_environment(env)
        if os.name == 'nt':
            self._queue_line(f'Proceso del bot en Windows: {Path(command[0]).name}')
        if self.program == "stress":
            command += ["--program", "stress"]
            env.update(DISCORD_TOKEN="offline-stress-test", DISCORD_GUILD_ID="",
                       ARCHIPELAGO_LOBBY_CHANNEL_ID="", ARCHIPELAGO_AUTO_HOST="0",
                       PYTHON_DOTENV_DISABLED="1")
        kwargs: dict = {}
        if os.name == "nt":
            # Sin ventana de consola, pero con grupo propio para poder mandarle Ctrl+Break (apagado limpio).
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        options = dict(
            cwd=str(self.project_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # Only this panel owns the write end. Terminating it closes the
            # pipe and makes the supervisor stop its exact bot process tree.
            stdin=subprocess.PIPE,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )
        try:
            self.proc = subprocess.Popen(command, **options)
        except OSError:
            if not native:
                raise
            # Keep Darwin usable if Windows blocks a locally prepared host.
            command = [str(self._plain_python_path()), *command[1:]]
            options['env'] = dict(env, DARWIN_PLAIN_HOST='1')
            self.proc = subprocess.Popen(command, **options)
            self._queue_line('Windows no pudo abrir DarwinBot.exe; se usa el intérprete habitual. El proceso aparecerá como Python.')
        self.exit_code = None
        self.state = "starting"
        self._ready_seen.clear()
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        previous = ""
        try:
            while True:
                # readline(size) also bounds a community world's output when it
                # writes an exceptionally long line without a newline.
                line = proc.stdout.readline(MAX_CONSOLE_LINE_CHARS)
                if not line:
                    break
                if READY_MARKER in previous + line:
                    self._ready_seen.set()
                previous = line[-len(READY_MARKER):]
                self._queue_line(line.rstrip("\r\n"))
        except (OSError, ValueError):
            self._queue_line("[Consola: se interrumpió la lectura de la salida del bot.]")

    def _queue_line(self, line: str) -> None:
        with self._lines_lock:
            if self._lines.full():
                self._lines.get_nowait()
                self._dropped_lines += 1
            self._lines.put_nowait(line)

    def tick(self) -> list[str]:
        """Llamar a menudo desde la interfaz: devuelve líneas nuevas y actualiza el estado."""
        lines: list[str] = []
        with self._lines_lock:
            if self._dropped_lines:
                lines.append(f"[Consola: se omitieron {self._dropped_lines} líneas antiguas por exceso de salida.]")
                self._dropped_lines = 0
            while True:
                try:
                    lines.append(self._lines.get_nowait())
                except queue.Empty:
                    break
        if self.state == "starting" and (self._ready_seen.is_set() or any(READY_MARKER in ln for ln in lines)):
            self.state = "on"
        if self.proc is not None and self.proc.poll() is not None and self._lines.empty():
            self.exit_code = self.proc.returncode
            self._close_owner_pipe(self.proc)
            self.proc = None
            self.state = "off"
        return lines

    @property
    def stop_file(self) -> Path:
        return self.data_dir / STOP_FILE_NAME

    @staticmethod
    def _close_owner_pipe(proc) -> None:
        stream = getattr(proc, "stdin", None)
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def stop(self, grace_seconds: float = 20.0) -> bool:
        with self._stop_lock:
            return self._stop(grace_seconds)

    def _stop(self, grace_seconds: float) -> bool:
        """Pide al bot que se apague solo (así cierra bien y avisa "apagado"); si no responde, lo mata."""
        proc = self.proc
        if proc is None or proc.poll() is not None:
            if proc is not None:
                self._close_owner_pipe(proc)
            self.state = "off"
            return True
        self.state = "stopping"
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.stop_file.write_text("stop", encoding="utf-8")
            proc.wait(timeout=grace_seconds)
        except (subprocess.TimeoutExpired, OSError):
            try:
                self._kill_tree(proc)
            except OSError:
                pass
        finally:
            try:
                self.stop_file.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            self.state = "on"
            return False
        if proc.poll() is None:
            self.state = "on"
            return False
        self.exit_code = proc.returncode
        self._close_owner_pipe(proc)
        self.state = "off"
        return True

    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        """Mata el bot Y sus procesos hijos (la generación corre en un subproceso aparte)."""
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
        if proc.poll() is None:
            proc.kill()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

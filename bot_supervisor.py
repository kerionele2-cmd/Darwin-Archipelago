"""Keep a desktop bot alive only while its owning panel is alive.

The panel owns a pipe to this process. EOF means its owner exited, including
Task Manager termination. Windows contains the bot and every generator in a
kill-on-close Job Object owned here; killing this supervisor also kills them.
No Discord login or executable code is started before containment is ready.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time

from update_lock import InstallationLease


ROOT = Path(__file__).resolve().parent
STOP_GRACE_SECONDS = 10.0
POLL_SECONDS = 0.1
START_MESSAGE = b"DARWIN_START\n"


def notice(message: str) -> None:
    try:
        print(message, flush=True)
    except (BrokenPipeError, OSError, ValueError):
        pass


def watch_owner(stream, ended: threading.Event) -> None:
    try:
        # A daemon must not hold Python's buffered stdin lock at interpreter
        # shutdown. Raw OS reads release the GIL without blocking finalization.
        descriptor = stream.fileno()
        while os.read(descriptor, 4096):
            pass
    except (OSError, ValueError):
        pass
    finally:
        ended.set()


def relay_output(source, destination) -> None:
    while True:
        chunk = source.read1(4096)
        if not chunk:
            return
        try:
            destination.write(chunk)
            destination.flush()
        except (BrokenPipeError, OSError, ValueError):
            # The panel may already be gone. Still drain the pipe while the
            # bot finishes its shutdown, so logs cannot prevent it from exiting.
            destination = None
        if destination is None:
            while source.read(4096):
                pass
            return


def release_owned_status(data_dir: Path, instance_id: str) -> None:
    from status_panel import release_panel
    channel = os.environ.get("ARCHIPELAGO_LOBBY_CHANNEL_ID", "")
    try:
        result = release_panel(
            token=os.environ.get("DISCORD_TOKEN", ""),
            channel_id=int(channel) if channel.isdigit() else None,
            state_path=data_dir / "status_panel.json",
            operator=os.environ.get("OPERATOR_NAME") or "este PC",
            expected_instance=instance_id,
            timeout=2.0,
        )
        notice(f"Darwin detenido: {result}.")
    except (OSError, ValueError):
        pass  # the local bot is already stopped, even when Discord is unreachable


def supervise(root: Path = ROOT, owner_stream=None, grace_seconds: float = STOP_GRACE_SECONDS, *, program: str = "bot") -> int:
    # Hold this until cleanup and the offline notification finish, not merely
    # until the owning panel disappears. An updater must not race that shutdown.
    if program not in {"bot", "stress"}:
        raise ValueError("El programa supervisado no es válido.")
    with InstallationLease(root, "bot"):
        _require_complete_installation(root)
        return (_supervise(root, owner_stream, grace_seconds) if program == "bot"
                else _supervise(root, owner_stream, grace_seconds, program=program))


def _require_complete_installation(root: Path) -> None:
    # Check while holding the bot lease, before loading any updatable worker
    # modules. Recovery itself belongs to INICIAR.bat and needs both leases.
    try:
        (root / ".updates" / "journal.json").lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise RuntimeError(
            "No se pudo comprobar una actualización pendiente. "
            "Abre INICIAR.bat para recuperar la instalación antes de encender Darwin."
        ) from None
    raise RuntimeError(
        "Hay una actualización interrumpida. "
        "Abre INICIAR.bat para recuperar la instalación antes de encender Darwin."
    )


def _supervise(root: Path, owner_stream, grace_seconds: float, *, program: str = "bot") -> int:
    from process_lifetime import BotProcessTree

    owner_stream = owner_stream if owner_stream is not None else sys.stdin.buffer
    owner_ended = threading.Event()
    threading.Thread(target=watch_owner, args=(owner_stream, owner_ended), daemon=True).start()
    # SIGTERM gives POSIX controllers the same shutdown path as a lost panel.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: owner_ended.set())
        signal.signal(signal.SIGINT, lambda *_: owner_ended.set())
    data_dir = Path(os.environ.get("DATA_DIR", str(root / "data")))
    if not data_dir.is_absolute():
        data_dir = (root / data_dir).resolve()
    instance_id = os.environ.get("DARWIN_MANAGED_INSTANCE_ID") or os.urandom(4).hex()
    environment = dict(os.environ, DARWIN_MANAGED_INSTANCE_ID=instance_id)
    memory_budget = 0
    if program == "stress":
        from resource_usage import memory_sample
        request_path = data_dir / "request.json"
        if request_path.stat().st_size > 8192:
            raise ValueError("La solicitud de prueba es demasiado grande.")
        limit = json.loads(request_path.read_text(encoding="utf-8")).get("ram_percent")
        if type(limit) is not int or not 50 <= limit <= 95:
            raise ValueError("El límite de RAM no es válido.")
        sample = memory_sample()
        memory_budget = int(sample.available - sample.total * (1 - limit / 100))
        if memory_budget < 128 * 2**20:
            raise RuntimeError("No hay margen de RAM suficiente para iniciar esta prueba.")
        if os.name == "nt":
            environment["DARWIN_STRESS_JOB_LIMIT_BYTES"] = str(memory_budget)
    tree = BotProcessTree(memory_budget) if memory_budget else BotProcessTree()
    child = None
    pump = None
    requested_stop = False
    try:
        if owner_ended.is_set():
            return 0
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        command = [sys.executable, "-u", str(Path(__file__).resolve()), "--child", "--root", str(root)]
        if program != "bot":
            command += ["--program", program]
        child = subprocess.Popen(
            command,
            cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=environment, **options,
        )
        tree.attach(child)
        # Nothing inside bot.py runs until the whole child tree is protected.
        child.stdin.write(START_MESSAGE)
        child.stdin.flush()
        pump = threading.Thread(target=relay_output, args=(child.stdout, sys.stdout.buffer), daemon=True)
        pump.start()
        deadline = None
        while child.poll() is None:
            if owner_ended.is_set() and deadline is None:
                notice("El panel se cerró; apagando Darwin y sus tareas.")
                requested_stop = True
                deadline = time.monotonic() + grace_seconds
                try:
                    data_dir.mkdir(parents=True, exist_ok=True)
                    (data_dir / "stop.request").write_text("stop", encoding="utf-8")
                except OSError:
                    pass
            if deadline is not None and time.monotonic() >= deadline:
                break
            owner_ended.wait(POLL_SECONDS) if deadline is None else time.sleep(POLL_SECONDS)
    finally:
        # Closing the private Windows job kills descendants even when bot.py
        # has already exited but an APWorld's generator is still running.
        tree.close()
        if child is not None:
            if child.poll() is None:
                child.kill()  # also covers failure to assign containment before START
            child.wait(timeout=5)
            child.stdin.close()
            if pump is not None:
                pump.join(timeout=1)
            child.stdout.close()
        if requested_stop:
            try:
                (data_dir / "stop.request").unlink(missing_ok=True)
            except OSError:
                pass
    if child is not None and program == "bot":
        release_owned_status(data_dir, instance_id)
    return child.returncode if child is not None else 0


def run_managed_child(root: Path = ROOT, *, program: str = "bot") -> int:
    # Fail closed if supervision never became ready, including a crash during
    # launch. Generators cannot escape the job during this initial handshake.
    if sys.stdin.buffer.readline() != START_MESSAGE:
        return 1
    if os.name == 'nt':
        from windows_host import normalize_base_executable
        normalize_base_executable()
    supervisor_ended = threading.Event()

    def orphan_guard():
        watch_owner(sys.stdin.buffer, supervisor_ended)
        if os.name == "nt":
            os._exit(1)  # the Windows job independently reclaims descendants
        else:
            os.killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=orphan_guard, daemon=True).start()
    if program not in {"bot", "stress"}:
        raise ValueError("El programa supervisado no es válido.")
    target = root / ("bot.py" if program == "bot" else "stress_runner.py")
    sys.argv = [str(target)]
    runpy.run_path(str(target), run_name="__main__")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--program", choices=("bot", "stress"), default="bot")
    parser.add_argument("--grace-seconds", type=float, default=STOP_GRACE_SECONDS)
    args = parser.parse_args()
    try:
        code = (run_managed_child(args.root, program=args.program) if args.child
                else supervise(args.root, grace_seconds=args.grace_seconds, program=args.program))
    except Exception as exc:
        notice(f"No se pudo proteger/iniciar Darwin: {exc}")
        code = 1
    raise SystemExit(code)

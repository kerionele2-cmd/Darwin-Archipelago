"""Keep a desktop bot alive only while its owning panel is alive.

The panel owns a pipe to this process. EOF means its owner exited, including
Task Manager termination. Windows contains the bot and every generator in a
kill-on-close Job Object owned here; killing this supervisor also kills them.
No Discord login or executable code is started before containment is ready.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time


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
            destination = None
        if destination is None:
            while source.read(4096):
                pass
            return


def supervise(root: Path = ROOT, owner_stream=None, grace_seconds: float = STOP_GRACE_SECONDS) -> int:
    from process_lifetime import BotProcessTree
    if os.name == 'nt':
        from windows_host import normalize_base_executable
        normalize_base_executable()

    owner_stream = owner_stream if owner_stream is not None else sys.stdin.buffer
    owner_ended = threading.Event()
    threading.Thread(target=watch_owner, args=(owner_stream, owner_ended), daemon=True).start()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: owner_ended.set())
        signal.signal(signal.SIGINT, lambda *_: owner_ended.set())
    data_dir = Path(os.environ.get("DATA_DIR", str(root / "data")))
    if not data_dir.is_absolute():
        data_dir = (root / data_dir).resolve()
    instance_id = os.environ.get("DARWIN_MANAGED_INSTANCE_ID") or os.urandom(4).hex()
    environment = dict(os.environ, DARWIN_MANAGED_INSTANCE_ID=instance_id)
    tree = BotProcessTree()
    child = None
    pump = None
    requested_stop = False
    try:
        if owner_ended.is_set():
            return 0
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        command = [sys.executable, "-u", str(Path(__file__).resolve()), "--child", "--root", str(root)]
        child = subprocess.Popen(
            command,
            cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=environment, **options,
        )
        tree.attach(child)
        child.stdin.write(START_MESSAGE)
        child.stdin.flush()
        pump = threading.Thread(target=relay_output, args=(child.stdout, sys.stdout.buffer), daemon=True)
        pump.start()
        deadline = None
        while child.poll() is None:
            if owner_ended.is_set() and deadline is None:
                notice("El panel se cerró; apagando Farol y sus tareas.")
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
        tree.close()
        if child is not None:
            if child.poll() is None:
                child.kill()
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
    return child.returncode if child is not None else 0


def run_managed_child(root: Path = ROOT) -> int:
    if sys.stdin.buffer.readline() != START_MESSAGE:
        return 1
    if os.name == 'nt':
        from windows_host import normalize_base_executable
        normalize_base_executable()
    supervisor_ended = threading.Event()

    def orphan_guard():
        watch_owner(sys.stdin.buffer, supervisor_ended)
        if os.name == "nt":
            os._exit(1)
        else:
            os.killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=orphan_guard, daemon=True).start()
    target = root / 'bot.py'
    sys.argv = [str(target)]
    runpy.run_path(str(target), run_name="__main__")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--grace-seconds", type=float, default=STOP_GRACE_SECONDS)
    args = parser.parse_args()
    try:
        code = (run_managed_child(args.root) if args.child
                else supervise(args.root, grace_seconds=args.grace_seconds))
    except Exception as exc:
        notice(f"No se pudo proteger/iniciar Farol: {exc}")
        code = 1
    raise SystemExit(code)

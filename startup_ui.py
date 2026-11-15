"""Personalized desktop welcome; preparation stays in an owned child process."""
from __future__ import annotations

import json
from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time


START = b"FAROL_PREPARE\n"
MIN_WELCOME_SECONDS = 2.0


@contextmanager
def _startup_files():
    directory = tempfile.TemporaryDirectory(prefix='farol-startup-')
    try:
        yield directory.name
    finally:
        # Windows may finish releasing inherited log handles just after a
        # terminated process signals. Wait briefly, without ignoring failures.
        for attempt in range(40):
            try:
                directory.cleanup()
                break
            except PermissionError:
                if attempt == 39:
                    raise
                time.sleep(.025)


def _watch_parent() -> None:
    # A daemon blocked on sys.stdin.buffer holds its BufferedReader lock and
    # can abort CPython during shutdown. Read a private raw descriptor instead;
    # the CLI worker exits immediately after preparing its result.
    descriptor = os.dup(sys.stdin.fileno())
    os.set_inheritable(descriptor, False)

    def parent_closed():
        try:
            while os.read(descriptor, 4096):
                pass
        except OSError:
            return
        finally:
            os.close(descriptor)
        if os.name == 'posix' and os.getpgrp() == os.getpid():
            os.killpg(os.getpgrp(), signal.SIGKILL)
        else:
            # Never signal a group this worker does not own. Windows Job also
            # closes all installer descendants when the welcome exits.
            os._exit(1)

    threading.Thread(target=parent_closed, daemon=True).start()


def operator_name(root: Path) -> str:
    value = os.environ.get('OPERATOR_NAME')
    if value is None:
        try:
            for line in (root / '.env').read_text(encoding='utf-8-sig').splitlines():
                key, separator, raw = line.lstrip().removeprefix('export ').partition('=')
                if separator and key.strip() == 'OPERATOR_NAME':
                    value = ' '.join(shlex.split(raw, comments=True, posix=True))
                    break
        except (OSError, ValueError):
            pass
    return ''.join(c for c in (value or '') if c.isprintable()).strip()[:64]


def prepare_worker(root: Path, result_path: Path) -> int:
    """Wait for containment before installing dependencies or preparing hosts."""
    if sys.stdin.buffer.readline() != START:
        return 1

    _watch_parent()
    try:
        from iniciar_darwin import preparar_entorno, python_del_entorno
        preparar_entorno(root)
        from windows_host import desktop_python
        native = desktop_python(root, 'panel')
        python = native or python_del_entorno(root)
        if native is None and os.name == 'nt' and python.with_name('pythonw.exe').is_file():
            python = python.with_name('pythonw.exe')
        result = {'python': str(python), 'native': native is not None}
    except Exception as exc:
        result_path.write_text(json.dumps({'error': str(exc)}, ensure_ascii=True), encoding='utf-8')
        return 1
    result_path.write_text(json.dumps(result, ensure_ascii=True), encoding='utf-8')
    return 0


def _save_failure_log(root: Path, log: Path) -> None:
    """Keep one bounded local log; never write through an existing link."""
    target = root / '.updates' / 'startup.log'
    if target.is_symlink() or target.is_junction() or target.is_dir():
        return
    temporary = None
    try:
        with log.open('rb') as stream:
            stream.seek(max(0, log.stat().st_size - 1024 * 1024))
            tail = stream.read()
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(tail)
        temporary.replace(target)
    except OSError:
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def welcome(root: Path) -> tuple[Path, bool] | None:
    """Own Tk on this thread and return only after the setup worker has exited."""
    import tkinter as tk
    from tkinter import messagebox, ttk
    from app_icon import _PNG_ICONS, apply_window_icon, set_taskbar_identity
    from process_lifetime import BotProcessTree

    set_taskbar_identity()
    window = tk.Tk()
    window.withdraw()
    window.title('Farol')
    window.configure(bg='#082d39')
    window.resizable(False, False)
    apply_window_icon(window)
    image = tk.PhotoImage(master=window, data=_PNG_ICONS[5], format='png')
    tk.Label(window, image=image, bg='#082d39').pack(pady=(24, 8))
    name = operator_name(root)
    tk.Label(window, text=f'Bienvenido, {name}' if name else 'Bienvenido',
             bg='#082d39', fg='#fff3cb', font=('Segoe UI', 18, 'bold'),
             wraplength=390).pack(padx=24, pady=(0, 8))
    tk.Label(window, text='Farol se está iniciando...', bg='#082d39', fg='white',
             font=('Segoe UI', 11)).pack(pady=(0, 16))
    progress = ttk.Progressbar(window, mode='indeterminate', length=280)
    progress.pack(padx=40, pady=(0, 28))
    progress.start(14)
    window.update_idletasks()
    width, height = window.winfo_reqwidth(), window.winfo_reqheight()
    window.geometry(f'{width}x{height}+{max(0, (window.winfo_screenwidth()-width)//2)}'
                    f'+{max(0, (window.winfo_screenheight()-height)//2)}')
    window.deiconify()
    window.update_idletasks()
    shown_at = time.monotonic()
    outcome = None
    process = None
    tree = None
    cancelled = False
    completion_timer = None

    def close():
        nonlocal cancelled
        cancelled = True
        if completion_timer is not None:
            window.after_cancel(completion_timer)
        window.quit()

    window.protocol('WM_DELETE_WINDOW', close)
    with _startup_files() as directory:
        result_path = Path(directory) / 'result.json'
        log = Path(directory) / 'startup.log'
        with log.open('wb') as output:
            try:
                tree = BotProcessTree()
                python = Path(sys.executable)
                if os.name == 'nt' and python.name.casefold() == 'pythonw.exe':
                    python = python.with_name('python.exe')
                options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
                process = subprocess.Popen(
                    [str(python), '-u', str(root / 'iniciar_darwin.py'), '--desktop-worker', str(result_path)],
                    cwd=root, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
                    env=dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1'),
                    **options,
                )
                tree.attach(process)
                process.stdin.write(START)
                process.stdin.flush()

                def poll():
                    nonlocal outcome, completion_timer, tree
                    if process.poll() is None:
                        window.after(60, poll)
                        return
                    if tree is not None:
                        tree.close()
                        tree = None
                    try:
                        result = json.loads(result_path.read_text(encoding='utf-8'))
                        if process.returncode or 'error' in result:
                            raise RuntimeError(result.get('error') or 'La preparación se interrumpió.')
                        outcome = (Path(result['python']), bool(result['native']))
                        remaining = MIN_WELCOME_SECONDS - (time.monotonic() - shown_at)
                        if remaining > 0:
                            completion_timer = window.after(int(remaining * 1000) + 1, window.quit)
                            return
                    except (OSError, ValueError, KeyError, RuntimeError) as exc:
                        _save_failure_log(root, log)
                        messagebox.showerror('Farol', f'No se pudo iniciar Farol. {exc}\n\n'
                                             'El registro está en .updates/startup.log.', parent=window)
                    window.quit()

                window.after(60, poll)
                window.mainloop()
            finally:
                # Closing this window, even during setup, stops only its worker.
                if tree is not None:
                    tree.close()
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
                    if process.stdin is not None:
                        process.stdin.close()
                    if os.name == 'nt':
                        process._handle.Close()
                progress.stop()
                window.destroy()
    return None if cancelled else outcome

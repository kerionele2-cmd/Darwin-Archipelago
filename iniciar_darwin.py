"""Single desktop entry point and local private setup for Farol."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent


def python_del_entorno(root: Path) -> Path:
    return root / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def entorno_disponible(root: Path) -> bool:
    from runtime_common import missing_archipelago_runtime_files
    if missing_archipelago_runtime_files(root / 'Archipelago'):
        return False
    python = python_del_entorno(root)
    if not python.is_file():
        return False
    try:
        result = subprocess.run(
            [str(python), '-c',
             'import sys; assert sys.version_info[:2] == (3,12); '
             'import discord,dotenv,yaml,aiohttp,tkinter,websockets,orjson; '
             'import platformdirs,jinja2,schema,jellyfish,bsdiff4,pathspec'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def preparar_entorno(root: Path) -> None:
    if entorno_disponible(root):
        return
    if sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32:
        raise RuntimeError('Instala Python 3.12 de 64 bits y abre otra vez Farol.')
    if not shutil.which('git'):
        raise RuntimeError(
            'La primera instalacion necesita Git para descargar dependencias oficiales. '
            'Instalalo desde https://git-scm.com/download/win y vuelve a abrir Farol.'
        )
    print('Preparando Farol. Esta instalacion solo se realiza la primera vez.', flush=True)
    subprocess.run(
        [sys.executable, str(root / 'bootstrap_archipelago.py')],
        cwd=root, check=True, stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    if not entorno_disponible(root):
        raise RuntimeError('El entorno no esta completo. Revisa el error de instalacion anterior.')


def configurada(root: Path) -> bool:
    from bot_runner import runtime_environment
    return bool(runtime_environment(root).get('DISCORD_TOKEN', '').strip())


def configurar(root: Path, parent=None, *, force: bool = False) -> bool:
    """Compact local setup: stores the Discord token encrypted with Windows DPAPI."""
    if not force and configurada(root):
        return True
    import tkinter as tk
    from tkinter import messagebox, ttk
    from bot_runner import runtime_environment
    from config import (
        LOCKED_ADMIN_USER_ID,
        LOCKED_GUILD_ID,
        LOCKED_LOBBY_CHANNEL_ID,
        save_admin_user_id,
        save_encrypted_token,
    )
    from app_icon import apply_window_icon, set_taskbar_identity
    from dotenv import set_key

    values = runtime_environment(root)
    values['DISCORD_GUILD_ID'] = str(LOCKED_GUILD_ID)
    values['ARCHIPELAGO_LOBBY_CHANNEL_ID'] = str(LOCKED_LOBBY_CHANNEL_ID)
    values['DISCORD_ADMIN_USER_ID'] = str(LOCKED_ADMIN_USER_ID)

    set_taskbar_identity()
    window = tk.Toplevel(parent) if parent is not None else tk.Tk()
    apply_window_icon(window)
    window.title('Configuración de Farol' if force else 'Preparar Farol')
    window.geometry('620x320')
    window.minsize(560, 300)
    frame = ttk.Frame(window, padding=20)
    frame.pack(fill='both', expand=True)

    ttk.Label(frame, text='Configuración local de Farol', font=('Segoe UI', 16, 'bold')).pack(anchor='w')
    ttk.Label(
        frame,
        text='El token se guarda encriptado con tu usuario de Windows (nunca en texto plano).\n'
             'El servidor, el canal y el administrador están bloqueados en el código.',
        wraplength=560,
    ).pack(anchor='w', pady=(6, 12))

    outcome = {'ok': False}
    entries = {}
    form = ttk.Frame(frame)
    form.pack(fill='x')
    form.columnconfigure(1, weight=1)

    locked_fields = {'DISCORD_GUILD_ID', 'ARCHIPELAGO_LOBBY_CHANNEL_ID', 'DISCORD_ADMIN_USER_ID'}
    for row, (name, label) in enumerate((
        ('DISCORD_TOKEN', 'Token de Discord'),
        ('DISCORD_GUILD_ID', 'ID del servidor'),
        ('ARCHIPELAGO_LOBBY_CHANNEL_ID', 'ID del canal del bot'),
        ('DISCORD_ADMIN_USER_ID', 'ID de administrador'),
    )):
        ttk.Label(form, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10), pady=4)
        value = tk.StringVar(value=values.get(name, ''))
        entry = ttk.Entry(form, textvariable=value, show='*' if name == 'DISCORD_TOKEN' else '')
        if name in locked_fields:
            entry.configure(state='disabled')
        entry.grid(row=row, column=1, sticky='ew', pady=4)
        entries[name] = value

    def save():
        token = entries['DISCORD_TOKEN'].get().strip()
        if not token:
            messagebox.showerror('Configuración', 'Introduce el token de Discord para continuar.', parent=window)
            return
        try:
            path = root / '.env'
            if not path.exists():
                example = root / '.env.example'
                if example.is_file():
                    shutil.copyfile(example, path)
                else:
                    path.write_text('', encoding='utf-8')
            save_encrypted_token(root, token)
            set_key(str(path), 'DISCORD_TOKEN', '')
            path.chmod(0o600)
            save_admin_user_id(root, '')
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror('No se pudo guardar la configuración', str(exc), parent=window)
            return
        outcome['ok'] = True
        window.destroy()

    ttk.Button(frame, text='Guardar y continuar', command=save).pack(anchor='e', pady=(14, 0))
    window.protocol('WM_DELETE_WINDOW', window.destroy)
    if parent is None:
        window.mainloop()
    else:
        window.transient(parent)
        window.grab_set()
        parent.wait_window(window)
    return outcome['ok']


def _launch_panel(python: Path, *, native: bool = False) -> None:
    options = {'cwd': ROOT}
    options.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    if native:
        from windows_host import host_environment
        options['env'] = host_environment(os.environ)
    command = [str(python), str(ROOT / 'iniciar_darwin.py'), '--panel']
    try:
        subprocess.Popen(command, **options)
    except OSError:
        if not native:
            raise
        fallback = python_del_entorno(ROOT)
        if fallback.with_name('pythonw.exe').is_file():
            fallback = fallback.with_name('pythonw.exe')
        command = [str(fallback), *command[1:]]
        options['env'] = dict(options['env'], DARWIN_PLAIN_HOST='1')
        subprocess.Popen(command, **options)


def _run_panel() -> int:
    preparar_entorno(ROOT)
    from windows_host import desktop_python
    target = desktop_python(ROOT, 'panel')
    if target is not None and target.resolve() != Path(sys.executable).resolve():
        _launch_panel(target, native=True)
        return 0
    if os.name == 'nt':
        from desktop_entry import install_entry
        install_entry(ROOT)
    if not configurar(ROOT):
        return 0
    import gc
    gc.collect()
    from darwin_panel import App
    App().run()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Abrir Farol.')
    parser.add_argument('--check', action='store_true', help='Comprobar dependencias sin abrir ni conectar el bot.')
    parser.add_argument('--preparar', action='store_true', help='Preparar dependencias sin abrir el panel.')
    parser.add_argument('--panel', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--welcome', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--desktop-worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.desktop_worker is not None:
        from startup_ui import prepare_worker
        return prepare_worker(ROOT, args.desktop_worker)
    if args.check:
        ready = entorno_disponible(ROOT)
        print('Entorno de Farol disponible.' if ready else 'Falta preparar el entorno de Farol.')
        return 0 if ready else 1
    if args.preparar:
        preparar_entorno(ROOT)
        return 0
    if os.name == 'nt' and not args.panel and not args.welcome:
        gui = python_del_entorno(ROOT).with_name('pythonw.exe')
        if not gui.is_file():
            gui = Path(sys.executable).with_name('pythonw.exe')
        if gui.is_file() and Path(sys.executable).name.casefold() != 'pythonw.exe':
            environment = dict(os.environ)
            for name in ('__PYVENV_LAUNCHER__', 'PYTHONEXECUTABLE'):
                environment.pop(name, None)
            subprocess.Popen(
                [str(gui), str(ROOT / 'iniciar_darwin.py'), '--welcome'],
                cwd=ROOT, env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return 0
        args.welcome = True
    if args.welcome:
        from startup_ui import welcome
        command = welcome(ROOT)
        if command is not None and os.name == 'nt':
            from desktop_entry import install_entry
            install_entry(ROOT)
        if command is not None:
            python, native = command
            _launch_panel(python, native=native)
        return 0
    if args.panel:
        return _run_panel()

    preparar_entorno(ROOT)
    python = python_del_entorno(ROOT)
    from windows_host import desktop_python
    native = desktop_python(ROOT, 'panel')
    if native is not None:
        python = native
    elif os.name == 'nt' and python.with_name('pythonw.exe').exists():
        python = python.with_name('pythonw.exe')
    _launch_panel(python, native=native is not None)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        message = 'No se pudo abrir Farol. ' + str(exc)
        if '--panel' in sys.argv or '--welcome' in sys.argv or sys.stdout is None:
            import tkinter.messagebox
            tkinter.messagebox.showerror('Farol', message)
        else:
            print(message)
        raise SystemExit(1)

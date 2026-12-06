"""Single desktop entry point, first setup and private installation import."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile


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
        raise RuntimeError('Instala Python 3.12 de 64 bits y abre otra vez INICIAR.bat.')
    if not shutil.which('git'):
        raise RuntimeError(
            'La primera instalacion necesita Git para descargar dependencias oficiales. '
            'Instalalo desde https://git-scm.com/download/win y vuelve a abrir INICIAR.bat.'
        )
    print('Preparando Farol. Esta instalacion solo se realiza la primera vez.', flush=True)
    subprocess.run(
        [sys.executable, str(root / 'bootstrap_archipelago.py')],
        cwd=root, check=True, stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    if not entorno_disponible(root):
        raise RuntimeError('El entorno no esta completo. Revisa el error de instalacion anterior.')


def _instalacion_origen(source: Path) -> Path:
    source = source.resolve()
    if not (source / '.env').is_file():
        for folder in ('Farol', 'Darwin'):
            if (source / folder / '.env').is_file():
                source /= folder
                break
    if not (source / '.env').is_file() or not (source / 'bot.py').is_file():
        raise ValueError('Selecciona la carpeta anterior que contiene bot.py y la configuracion .env.')
    return source


def importar_instalacion(source: Path, target: Path) -> dict[str, int]:
    """Copy private settings/data locally; never move or overwrite the old install."""
    from bot_runner import read_env, resolve_data_dir, runtime_environment
    from config import ADMIN_SETTINGS_FILENAME, load_admin_user_id
    from dotenv import set_key

    source, target = _instalacion_origen(Path(source)), Path(target).resolve()
    if source == target:
        raise ValueError('Selecciona la instalacion anterior, no la carpeta nueva.')
    original_data = resolve_data_dir(source, runtime_environment(source))
    destination_data = target / 'data'
    if not original_data.is_dir():
        raise ValueError('La instalacion seleccionada no tiene una carpeta de datos disponible.')
    if original_data == destination_data.resolve() or destination_data.resolve().is_relative_to(original_data):
        raise ValueError('La carpeta nueva debe estar fuera de los datos de la instalacion anterior.')
    if destination_data.exists() and any(destination_data.iterdir()):
        raise ValueError('La carpeta nueva ya tiene datos. No se reemplazaran; usa una carpeta nueva vacia.')
    target_env = target / '.env'
    if target_env.exists() and read_env(target_env).get('DISCORD_TOKEN', '').strip():
        raise ValueError('La carpeta nueva ya tiene una configuracion activa. No se reemplazara.')
    source_permissions, target_permissions = source / ADMIN_SETTINGS_FILENAME, target / ADMIN_SETTINGS_FILENAME
    if target_permissions.exists() or target_permissions.is_symlink() or target_permissions.is_junction():
        raise ValueError('La carpeta nueva ya tiene permisos de Discord configurados. No se reemplazaran.')
    if source_permissions.is_symlink() or source_permissions.is_junction():
        raise ValueError('El archivo de permisos antiguo es un enlace. No se importara.')
    if source_permissions.exists() and not source_permissions.is_file():
        raise ValueError('El archivo de permisos antiguo no es un archivo valido.')
    target.mkdir(parents=True, exist_ok=True)

    def ignore(directory: str, names: list[str]) -> set[str]:
        parent = Path(directory)
        relative = parent.relative_to(original_data)
        ignored = {'__pycache__'} & set(names)
        if relative == Path('.'):
            ignored.update({'_runtime_deps', 'stop.request'} & set(names))
        if len(relative.parts) == 2 and relative.parts[0] == 'sessions':
            ignored.update({'runtime', 'logs'} & set(names))
        for name in names:
            if name in ignored:
                continue
            path = parent / name
            if path.is_symlink() or path.is_junction():
                raise ValueError('Hay enlaces en los datos antiguos. No se importaran archivos de otras carpetas.')
        return ignored

    report = {'sesiones': 0, 'archivos': 0, 'rutas_actualizadas': 0}
    with tempfile.TemporaryDirectory(prefix='.importar-', dir=target) as temporary:
        staging = Path(temporary)
        staged_data, staged_env = staging / 'data', staging / '.env'
        staged_permissions = staging / ADMIN_SETTINGS_FILENAME
        shutil.copytree(original_data, staged_data, ignore=ignore)
        shutil.copyfile(source / '.env', staged_env)
        staged_env.chmod(0o600)
        if source_permissions.is_file():
            shutil.copyfile(source_permissions, staged_permissions)
            staged_permissions.chmod(0o600)
            load_admin_user_id(staging)
        set_key(str(staged_env), 'DATA_DIR', './data')
        old_runtime = read_env(source / '.env').get('ARCHIPELAGO_DIR', './Archipelago')
        if old_runtime.replace('\\', '/').rstrip('/') in ('Archipelago', './Archipelago'):
            set_key(str(staged_env), 'ARCHIPELAGO_DIR', './Archipelago')
        else:
            runtime = Path(old_runtime)
            if not runtime.is_absolute():
                set_key(str(staged_env), 'ARCHIPELAGO_DIR', str((source / runtime).resolve()))
        for state_file in (staged_data / 'sessions').glob('*/state.json'):
            report['sesiones'] += 1
            try:
                state = json.loads(state_file.read_text(encoding='utf-8-sig'))
                generation = state.get('generation', {})
                archive = generation.get('archive') if isinstance(generation, dict) else None
                if not isinstance(archive, str) or not archive:
                    continue
                filename = PureWindowsPath(archive).name if '\\' in archive else Path(archive).name
                local_archive = state_file.parent / 'output' / filename
                if local_archive.is_file():
                    relative = local_archive.relative_to(staged_data)
                    generation['archive'] = str(destination_data / relative)
                    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
                    report['rutas_actualizadas'] += 1
            except (ValueError, TypeError, AttributeError):
                # Preserve malformed old state verbatim; the panel reports it.
                continue
        report['archivos'] = sum(1 for p in staged_data.rglob('*') if p.is_file())
        if target_env.exists():
            backup = target / '.env.antes-de-importar'
            index = 1
            while backup.exists():
                backup = target / f'.env.antes-de-importar-{index}'
                index += 1
            shutil.copyfile(target_env, backup)
            backup.chmod(0o600)
        existed_empty = destination_data.exists()
        if existed_empty:
            destination_data.rmdir()
        staged_data.replace(destination_data)
        permissions_published = False
        try:
            if staged_permissions.is_file():
                staged_permissions.replace(target_permissions)
                permissions_published = True
            staged_env.replace(target_env)
        except BaseException:
            try:
                if permissions_published:
                    target_permissions.unlink()
            finally:
                destination_data.replace(staged_data)
                if existed_empty:
                    destination_data.mkdir()
            raise
    return report


def configurada(root: Path) -> bool:
    from bot_runner import runtime_environment
    return bool(runtime_environment(root).get('DISCORD_TOKEN', '').strip())


def configurar(root: Path, parent=None, *, force: bool = False) -> bool:
    """First-use form: import an old install or enter settings without finding files."""
    if not force and configurada(root):
        return True
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from bot_runner import runtime_environment
    from config import load_admin_user_id, parse_admin_user_id, save_admin_user_id
    from app_icon import apply_window_icon, set_taskbar_identity
    from dotenv import set_key

    values = runtime_environment(root)
    try:
        admin_id = load_admin_user_id(root, values.get('DISCORD_ADMIN_USER_ID', ''))
    except (OSError, RuntimeError, ValueError) as exc:
        messagebox.showerror(
            'Permisos de Discord',
            f'No se pudo leer permisos_discord.json.\n{exc}\n\nNo se guardaron cambios.',
            parent=parent,
        )
        return False
    values['DISCORD_ADMIN_USER_ID'] = str(admin_id) if admin_id is not None else ''

    set_taskbar_identity()
    window = tk.Toplevel(parent) if parent is not None else tk.Tk()
    apply_window_icon(window)
    window.title('Configuración de Farol' if force else 'Preparar Farol')
    window.geometry('740x590')
    window.minsize(680, 560)
    frame = ttk.Frame(window, padding=20)
    frame.pack(fill='both', expand=True)
    ttk.Label(frame, text='Bienvenido a Farol', font=('Segoe UI', 18, 'bold')).pack(anchor='w')
    ttk.Label(frame, text='Si ya lo usabas, importa la carpeta anterior con el bot apagado.\n'
              'Se copiaran tu configuracion, partidas y permisos; el original se conserva.').pack(anchor='w', pady=10)
    status = tk.StringVar(value='')
    outcome = {'ok': False, 'busy': False}

    def finish():
        outcome['ok'] = True
        window.destroy()

    def close():
        if not outcome['busy']:
            window.destroy()

    def imported(report):
        outcome['busy'] = False
        messagebox.showinfo('Datos importados',
            f"Se importaron {report['sesiones']} sesiones y sus archivos.\n"
            'La instalacion anterior sigue intacta.', parent=window)
        finish()

    def failed(error):
        outcome['busy'] = False
        import_button.configure(state='normal')
        save_button.configure(state='normal')
        status.set('La importacion no se completo. Los datos originales se conservan.')
        messagebox.showerror('No se pudo importar', error, parent=window)

    def choose_import():
        folder = filedialog.askdirectory(parent=window, title='Carpeta del bot anterior (debe estar apagado)')
        if not folder:
            return
        outcome['busy'] = True
        import_button.configure(state='disabled')
        save_button.configure(state='disabled')
        status.set('Copiando configuracion y partidas. Espera un momento...')

        try:
            # A separate process keeps long file copies and their garbage
            # collection away from Tcl/Tk's main thread.
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), '--importar', folder, '--destino', str(root)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding='utf-8',
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
        except OSError:
            failed('No se pudo iniciar la importacion. Los datos originales se conservan.')
            return

        def poll():
            if process.poll() is None:
                window.after(100, poll)
                return
            try:
                stdout, _stderr = process.communicate()
                result = json.loads(stdout)
                if process.returncode != 0 or not result.get('ok'):
                    failed(result.get('error') or 'No se completo la importacion.')
                    return
                imported(result['report'])
            except (ValueError, TypeError, KeyError):
                failed('La importacion no devolvio un resultado valido. Los datos originales se conservan.')
        window.after(100, poll)

    import_button = ttk.Button(frame, text='Importar instalacion anterior', command=choose_import)
    import_button.pack(anchor='w', pady=(0, 12))
    ttk.Separator(frame).pack(fill='x', pady=5)
    ttk.Label(frame, text='Configuración de la instalación:' if force else
              'O configura un bot por primera vez:').pack(anchor='w', pady=8)
    entries = {}
    form = ttk.Frame(frame)
    form.pack(fill='x')
    form.columnconfigure(1, weight=1)
    locked_fields = {"DISCORD_GUILD_ID", "ARCHIPELAGO_LOBBY_CHANNEL_ID", "DISCORD_ADMIN_USER_ID"}
    for row, (name, label) in enumerate((
        ('DISCORD_TOKEN', 'Token de Discord'), ('DISCORD_GUILD_ID', 'ID del servidor'),
        ('ARCHIPELAGO_LOBBY_CHANNEL_ID', 'ID del canal del bot'), ('OPERATOR_NAME', 'Tu nombre'),
        ('DISCORD_ADMIN_USER_ID', 'Tu ID de Discord (administrador)'),
    )):
        ttk.Label(form, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10), pady=4)
        value = tk.StringVar(value=values.get(name, ''))
        entry = ttk.Entry(form, textvariable=value, show='*' if name == 'DISCORD_TOKEN' else '')
        if name in locked_fields:
            entry.configure(state='disabled')
        entry.grid(row=row, column=1, sticky='ew', pady=4)
        entries[name] = value
    ttk.Label(
        frame,
        text='Esa cuenta tendrá los permisos del organizador en todas las sesiones. '
             'Déjalo vacío para usar solo el organizador de cada partida.\n'
             'Para copiar tu ID: Discord → Ajustes de usuario → Avanzado → Modo desarrollador; '
             'después, clic derecho en tu perfil → Copiar ID de usuario.',
        wraplength=620,
    ).pack(anchor='w', pady=(8, 0))

    def save():
        if not entries['DISCORD_TOKEN'].get().strip():
            messagebox.showerror('Configuracion', 'Introduce el token o importa la instalacion anterior.', parent=window)
            return
        for name in ('DISCORD_GUILD_ID', 'ARCHIPELAGO_LOBBY_CHANNEL_ID'):
            value = entries[name].get().strip()
            if value and not value.isdigit():
                messagebox.showerror('Configuracion', 'Los IDs del servidor y canal deben ser numeros.', parent=window)
                return
        try:
            parse_admin_user_id(entries['DISCORD_ADMIN_USER_ID'].get().strip())
        except (RuntimeError, ValueError) as exc:
            messagebox.showerror('Configuración', str(exc), parent=window)
            return
        try:
            from config import save_encrypted_token
            path = root / '.env'
            if not path.exists():
                shutil.copyfile(root / '.env.example', path)
            save_encrypted_token(root, entries['DISCORD_TOKEN'].get().strip())
            set_key(str(path), 'DISCORD_TOKEN', '')
            set_key(str(path), 'OPERATOR_NAME', entries['OPERATOR_NAME'].get().strip())
            path.chmod(0o600)
            save_admin_user_id(root, '')
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror('No se pudo guardar la configuración', str(exc), parent=window)
            return
        finish()

    save_button = ttk.Button(frame, text='Guardar y abrir el panel', command=save)
    save_button.pack(anchor='e', pady=12)
    ttk.Label(frame, textvariable=status, wraplength=620).pack(anchor='w')
    window.protocol('WM_DELETE_WINDOW', close)
    if parent is None:
        window.mainloop()
    else:
        window.transient(parent)
        window.grab_set()
        parent.wait_window(window)
    return outcome['ok']


def _update_recovery_pending() -> bool:
    directory = ROOT / '.updates'
    journal = directory / 'journal.json'
    try:
        if directory.is_symlink() or directory.is_junction():
            return True
        journal.lstat()  # also detects a dangling journal symlink
    except FileNotFoundError:
        return False
    except OSError:
        raise RuntimeError(
            'No se pudo comprobar la recuperación de una actualización. '
            'No se abrirá Farol hasta revisar sus archivos.'
        ) from None
    return True


def _apply_startup_update(original_args: list[str]) -> None:
    try:
        from actualizador import UpdateRecoveryRequired, apply_pending
    except ImportError:
        if _update_recovery_pending():
            # A half-installed updater may depend on a module not yet replaced.
            # Never fall through to importing a mixture of program versions.
            raise RuntimeError(
                'Hay una actualización interrumpida pendiente de recuperación. '
                'No se abrirá Farol hasta restaurar los archivos de esa actualización.'
            ) from None
        print('No se pudo cargar el actualizador; se abrirá la versión instalada.')
        return
    try:
        installed = apply_pending(ROOT, automatic=True)
    except UpdateRecoveryRequired:
        # Opening partially replaced files could start an inconsistent bot.
        # Leave the recovery journal intact and show the existing startup error.
        raise
    except Exception:
        if _update_recovery_pending():
            raise RuntimeError(
                'La recuperación de una actualización interrumpida no pudo completarse. '
                'No se abrirá Farol con archivos de distintas versiones.'
            ) from None
        # Updates are optional to startup: an unavailable update must never
        # prevent the already installed version from opening. The updater
        # records its detailed result locally, without printing credentials.
        print('No se pudo aplicar la actualización pendiente; se abrirá la versión instalada.')
        return
    if installed:
        # Replace this launcher's old in-memory code before importing any app
        # modules from the newly installed version. This never starts the bot.
        os.execv(sys.executable, [sys.executable, str(ROOT / 'iniciar_darwin.py'), *original_args])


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
    from update_lock import InstallationLease
    relaunch = None
    with InstallationLease(ROOT, 'panel'):
        preparar_entorno(ROOT)
        from windows_host import desktop_python
        target = desktop_python(ROOT, 'panel')
        if target is not None and target.resolve() != Path(sys.executable).resolve():
            relaunch = target
        else:
            if os.name == 'nt':
                from desktop_entry import install_entry
                install_entry(ROOT)
            if not configurar(ROOT):
                return 0
            import gc
            gc.collect()  # Release setup Tk objects on their owning thread.
            from darwin_panel import App
            App().run()
    # The replacement must acquire its own lease after this one is released.
    if relaunch is not None:
        _launch_panel(relaunch, native=True)
    return 0


def main(argv=None) -> int:
    original_args = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description='Abrir Farol desde INICIAR.bat.')
    parser.add_argument('--check', action='store_true', help='Comprobar dependencias sin abrir ni conectar el bot.')
    parser.add_argument('--preparar', action='store_true', help='Preparar dependencias sin abrir el panel.')
    parser.add_argument('--panel', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--welcome', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--desktop-worker', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--importar', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--destino', type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.desktop_worker is not None:
        if _update_recovery_pending():
            raise RuntimeError('Hay una actualización interrumpida. Abre Farol normalmente para recuperarla.')
        from startup_ui import prepare_worker
        return prepare_worker(ROOT, args.desktop_worker)
    if args.importar is not None:
        try:
            report = importar_instalacion(args.importar, args.destino)
        except Exception as exc:
            print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=True))
            return 1
        print(json.dumps({'ok': True, 'report': report}, ensure_ascii=True))
        return 0
    if args.check:
        ready = entorno_disponible(ROOT)
        print('Entorno de Farol disponible.' if ready else 'Falta preparar el entorno de Farol.')
        return 0 if ready else 1
    if args.preparar:
        preparar_entorno(ROOT)
        return 0
    if os.name == 'nt' and not args.panel and not args.welcome:
        # Older INICIAR.bat copies can immediately release their console too.
        gui = python_del_entorno(ROOT).with_name('pythonw.exe')
        if not gui.is_file():
            gui = Path(sys.executable).with_name('pythonw.exe')
        if gui.is_file() and Path(sys.executable).name.casefold() != 'pythonw.exe':
            environment = dict(os.environ)
            for name in ('__PYVENV_LAUNCHER__', 'PYTHONEXECUTABLE'):
                environment.pop(name, None)
            subprocess.Popen([str(gui), str(ROOT / 'iniciar_darwin.py'), '--welcome'],
                             cwd=ROOT, env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return 0
        args.welcome = True
    _apply_startup_update(original_args)
    if args.welcome:
        from update_lock import InstallationLease
        with InstallationLease(ROOT, 'panel'):
            from startup_ui import welcome
            command = welcome(ROOT)
            if command is not None and os.name == 'nt':
                from desktop_entry import install_entry
                install_entry(ROOT)
        # The real panel acquires its lease after the welcome releases it.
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

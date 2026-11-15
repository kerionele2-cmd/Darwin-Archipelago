"""Offline welcome, cancellation and actual Windows script-launch checks."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import venv

import iniciar_darwin as launcher
import startup_ui
from update_lock import InstallationBusy, InstallationLease


ROOT = Path(__file__).resolve().parents[1]


class WelcomeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='farol-welcome-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_greeting_reads_only_the_operator_and_honors_process_overrides(self):
        (self.root / '.env').write_text('DISCORD_TOKEN=never-show-this\nOPERATOR_NAME="keiron ñ" # comment\n', encoding='utf-8')
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(startup_ui.operator_name(self.root), 'keiron ñ')
        with patch.dict(os.environ, OPERATOR_NAME='Otro operador'):
            self.assertEqual(startup_ui.operator_name(self.root), 'Otro operador')
        with patch.dict(os.environ, OPERATOR_NAME=''):
            self.assertEqual(startup_ui.operator_name(self.root), '')
        (self.root / '.env').write_text('DISCORD_TOKEN=never-show-this\n')
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(startup_ui.operator_name(self.root), '')

    def test_worker_refuses_preparation_without_the_containment_handshake(self):
        result = self.root / 'result.json'
        with patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(b''))), \
                patch.object(launcher, 'preparar_entorno') as setup:
            self.assertEqual(startup_ui.prepare_worker(self.root, result), 1)
        setup.assert_not_called()
        self.assertFalse(result.exists())

    def test_contained_worker_prepares_the_panel_without_starting_a_bot(self):
        result = self.root / 'result.json'
        native = self.root / 'FarolArchipelago.exe'
        with patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(startup_ui.START))), \
                patch('startup_ui._watch_parent'), patch.object(launcher, 'preparar_entorno') as setup, \
                patch('windows_host.desktop_python', return_value=native):
            self.assertEqual(startup_ui.prepare_worker(self.root, result), 0)
        setup.assert_called_once_with(self.root)
        self.assertEqual(json.loads(result.read_text()), {'python':str(native), 'native':True})

    def real_worker(self, cancel):
        from process_lifetime import BotProcessTree
        result = self.root / 'worker-result.json'
        code = '''import sys,types,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import startup_ui
setup=types.ModuleType('iniciar_darwin')
setup.preparar_entorno=lambda root: time.sleep(60 if sys.argv[3]=='cancel' else 0)
setup.python_del_entorno=lambda root: Path(sys.executable)
sys.modules['iniciar_darwin']=setup
sys.modules['windows_host']=types.SimpleNamespace(desktop_python=lambda *args: None)
raise SystemExit(startup_ui.prepare_worker(Path(sys.argv[2]).parent,Path(sys.argv[2])))
'''
        options = {'creationflags':subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session':True}
        tree = BotProcessTree()
        process = None
        try:
            process = subprocess.Popen([sys.executable,'-u','-c',code,str(ROOT),str(result),
                                        'cancel' if cancel else 'ready'],
                                       stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,**options)
            tree.attach(process)
            process.stdin.write(startup_ui.START)
            process.stdin.flush()
            if cancel:
                process.stdin.close()
            process.wait(timeout=6)
            if cancel:
                self.assertNotEqual(process.returncode,0)
                self.assertFalse(result.exists())
            else:
                self.assertEqual(process.returncode,0,process.stderr.read().decode())
                self.assertFalse(json.loads(result.read_text())['native'])
        finally:
            tree.close()
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                if not process.stdin.closed:
                    process.stdin.close()
                process.stdout.close()
                process.stderr.close()

    def test_real_worker_exits_cleanly_while_its_parent_pipe_remains_open(self):
        self.real_worker(False)

    def test_real_worker_cancels_preparation_when_the_parent_pipe_closes(self):
        self.real_worker(True)

    def test_welcome_holds_the_installation_lease_and_releases_it_before_the_panel(self):
        events = []
        native = self.root / 'FarolArchipelago.exe'
        def welcome(root):
            events.append('welcome')
            with self.assertRaises(InstallationBusy):
                with InstallationLease(root, 'panel'):
                    pass
            return native, True
        def launch(path, *, native):
            events.append('panel')
            with InstallationLease(self.root, 'panel'):
                pass
        with patch.object(launcher, 'ROOT', self.root), \
                patch.object(launcher, '_apply_startup_update', side_effect=lambda args: events.append('recovery')), \
                patch('startup_ui.welcome', side_effect=welcome), \
                patch.object(launcher, '_launch_panel', side_effect=launch) as spawn:
            self.assertEqual(launcher.main(['--welcome']), 0)
        self.assertEqual(events, ['recovery','welcome','panel'])
        spawn.assert_called_once_with(native, native=True)

    def test_cancelled_welcome_never_launches_the_panel(self):
        with patch.object(launcher, 'ROOT', self.root), patch.object(launcher, '_apply_startup_update'), \
                patch('startup_ui.welcome', return_value=None), patch.object(launcher, '_launch_panel') as spawn:
            self.assertEqual(launcher.main(['--welcome']), 0)
        spawn.assert_not_called()

    def test_old_windows_batch_hands_off_immediately_to_gui_python(self):
        gui = self.root / '.venv' / 'Scripts' / 'pythonw.exe'
        gui.parent.mkdir(parents=True)
        gui.write_bytes(b'offline fixture')
        environment = {'__PYVENV_LAUNCHER__':'inherited', 'PYTHONEXECUTABLE':'inherited'}
        with patch.object(launcher, 'ROOT', self.root), \
                patch.object(launcher, 'os', SimpleNamespace(name='nt', environ=environment)), \
                patch.object(launcher.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                patch.object(launcher.subprocess, 'Popen') as spawn, \
                patch.object(launcher, '_apply_startup_update') as recovery:
            self.assertEqual(launcher.main([]), 0)
        recovery.assert_not_called()  # recovery happens in the GUI child
        self.assertEqual(spawn.call_args.args[0], [str(gui),str(self.root/'iniciar_darwin.py'),'--welcome'])
        self.assertEqual(spawn.call_args.kwargs['env'], {})
        self.assertEqual(spawn.call_args.kwargs['creationflags'], 0x08000000)

    def test_windowed_python_uses_the_welcome_without_requiring_new_launcher_arguments(self):
        gui = self.root / '.venv' / 'Scripts' / 'pythonw.exe'
        gui.parent.mkdir(parents=True)
        gui.write_bytes(b'offline fixture')
        with patch.object(launcher, 'ROOT', self.root), \
                patch.object(launcher, 'os', SimpleNamespace(name='nt', environ={})), \
                patch.object(sys, 'executable', str(gui)), \
                patch.object(launcher, '_apply_startup_update') as recovery, \
                patch('startup_ui.welcome', return_value=None) as welcome, \
                patch.object(launcher.subprocess, 'Popen') as spawn:
            self.assertEqual(launcher.main([]),0)
        recovery.assert_called_once_with([])
        welcome.assert_called_once_with(self.root)
        spawn.assert_not_called()


@unittest.skipUnless(os.name == 'nt' or os.environ.get('DISPLAY'), 'Desktop display required')
class WelcomeWindowTests(unittest.TestCase):
    def exercise(self, cancel, fail=False, prepared=False):
        import tkinter as tk
        with tempfile.TemporaryDirectory(prefix='farol-window-') as directory:
            root = Path(directory)
            (root / '.env').write_text('OPERATOR_NAME=keiron\n')
            (root / '.updates').mkdir()
            window = tk.Tk()
            real_spawn = subprocess.Popen
            spawned = []
            labels = []
            def spawn(command, **options):
                script = ('import sys,json,time; from pathlib import Path; '
                          'sys.stdin.buffer.readline(); ' +
                          ('time.sleep(60)' if cancel and not prepared else
                           'print("fixture diagnostic"); Path(sys.argv[1]).write_text(json.dumps({"error":"fixture setup failed"})); sys.exit(1)' if fail else
                           'Path(sys.argv[1]).write_text(json.dumps({"python":sys.executable,"native":False}))'))
                process = real_spawn([sys.executable,'-u','-c',script,command[-1]], **options)
                spawned.append(process)
                return process
            def inspect():
                labels.extend(str(child.cget('text')) for child in window.winfo_children()
                              if child.winfo_class() == 'Label' and child.cget('text'))
                if cancel:
                    window.tk.call(window.protocol('WM_DELETE_WINDOW'))
            window.after(180 if cancel else 20, inspect)
            with patch('tkinter.Tk', return_value=window), patch('startup_ui.subprocess.Popen', side_effect=spawn), \
                    patch('tkinter.messagebox.showerror') as error, patch.dict(os.environ, OPERATOR_NAME='keiron'):
                started = time.monotonic()
                result = startup_ui.welcome(root)
                elapsed = time.monotonic() - started
            self.assertIn('Bienvenido, keiron', labels)
            self.assertIn('Farol se está iniciando...', labels)
            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(spawned[0].poll())
            self.assertTrue(spawned[0].stdin.closed)
            if cancel or fail:
                self.assertIsNone(result)
            else:
                self.assertEqual(result, (Path(sys.executable), False))
                self.assertGreaterEqual(elapsed,1.9)
            if fail:
                error.assert_called_once()
                self.assertIn('fixture setup failed', error.call_args.args[1])
                self.assertIn('fixture diagnostic', (root/'.updates/startup.log').read_text())
            else:
                error.assert_not_called()

    def test_actual_window_shows_the_name_and_finishes_preparation(self):
        self.exercise(False)

    def test_closing_the_welcome_stops_its_owned_preparation_process(self):
        self.exercise(True)

    def test_failed_preparation_shows_an_error_and_keeps_a_local_log(self):
        self.exercise(False, fail=True)

    def test_closing_during_the_readable_welcome_delay_does_not_open_the_panel(self):
        self.exercise(True, prepared=True)


@unittest.skipUnless(os.name == 'nt', 'Actual Windows Script Host check')
class WindowsSilentEntryTests(unittest.TestCase):
    def test_preparation_commands_run_without_console_windows(self):
        import bootstrap_archipelago as bootstrap
        with tempfile.TemporaryDirectory(prefix='farol-console-probe-') as directory:
            root = Path(directory)
            script = '''import ctypes,json
from pathlib import Path
ctypes.windll.kernel32.GetConsoleWindow.restype=ctypes.c_void_p
Path('console.json').write_text(json.dumps({'console':ctypes.windll.kernel32.GetConsoleWindow()}))
'''
            bootstrap.run([sys.executable,'-c',script],cwd=root)
            self.assertFalse(json.loads((root/'console.json').read_text())['console'])
            (root/'console.json').unlink()
            (root/'bootstrap_archipelago.py').write_text(script,encoding='utf-8')
            with patch.object(launcher,'entorno_disponible',side_effect=[False,True]), \
                    patch.object(launcher.shutil,'which',return_value='offline-git-fixture'):
                launcher.preparar_entorno(root)
            self.assertFalse(json.loads((root/'console.json').read_text())['console'])

    def test_script_opens_pythonw_without_a_console_in_all_supported_layouts(self):
        for folder in ('Farol','Darwin',''):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory(prefix='Farol inicio ñ ') as directory:
                base = Path(directory).resolve()
                app = base / folder
                app.mkdir(exist_ok=True)
                (base / 'INICIAR.vbs').write_bytes((ROOT / 'INICIAR.vbs').read_bytes())
                venv.EnvBuilder(with_pip=False).create(app / '.venv')
                (app / 'iniciar_darwin.py').write_text('''
import ctypes,json,os,sys
from pathlib import Path
ctypes.windll.kernel32.GetConsoleWindow.restype=ctypes.c_void_p
Path(__file__).with_name('launched.json').write_text(json.dumps({
    'args':sys.argv[1:], 'console':ctypes.windll.kernel32.GetConsoleWindow(),
    'pid':os.getpid(), 'parent':os.getppid()}))
''', encoding='utf-8')
                from desktop_entry import install_entry
                self.assertEqual(install_entry(app),base/'INICIAR.vbs')
                host = Path(os.environ['SystemRoot']) / 'System32' / 'wscript.exe'
                subprocess.run([str(host), str(base / 'INICIAR.vbs')], check=True,
                               timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
                result = app / 'launched.json'
                deadline = time.monotonic() + 8
                while not result.exists() and time.monotonic() < deadline:
                    time.sleep(.03)
                self.assertTrue(result.is_file(), folder)
                data = json.loads(result.read_text())
                self.assertEqual(data['args'], [])
                self.assertFalse(data['console'])
                import ctypes
                from ctypes import wintypes
                api = ctypes.WinDLL('kernel32', use_last_error=True)
                api.OpenProcess.argtypes = [wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
                api.OpenProcess.restype = wintypes.HANDLE
                api.WaitForSingleObject.argtypes = [wintypes.HANDLE,wintypes.DWORD]
                api.CloseHandle.argtypes = [wintypes.HANDLE]
                api.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE,wintypes.DWORD,
                                                          wintypes.LPWSTR,ctypes.POINTER(wintypes.DWORD)]
                # The venv pythonw redirector outlives its real Python child.
                # Wait for that owned wrapper too before removing its .exe.
                for pid in (data['pid'],data['parent']):
                    handle = api.OpenProcess(0x100000 | 0x1000,False,pid)
                    if not handle:
                        continue
                    try:
                        if pid == data['parent']:
                            image = ctypes.create_unicode_buffer(32768)
                            length = wintypes.DWORD(len(image))
                            if not api.QueryFullProcessImageNameW(handle,0,image,ctypes.byref(length)):
                                continue
                            if not Path(image.value).resolve().is_relative_to(app.resolve()):
                                continue
                        self.assertEqual(api.WaitForSingleObject(handle,5000),0)
                    finally:
                        api.CloseHandle(handle)


if __name__ == '__main__':
    unittest.main()

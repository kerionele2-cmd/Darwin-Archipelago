"""Native Windows process identity, with no Discord connection or credentials."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from unittest.mock import patch

import windows_host as host


ROOT = Path(__file__).resolve().parents[1]


class ResourceDataTests(unittest.TestCase):
    def test_version_information_is_a_complete_native_block(self):
        data = host.version_resource('Darwin', 'DarwinArchipelago.exe', '1.5.7')
        length, value_length, kind = struct.unpack_from('<HHH', data)
        self.assertEqual((length, value_length, kind), (len(data), 52, 0))
        self.assertIn('Darwin\0'.encode('utf-16le'), data)
        self.assertIn('DarwinArchipelago.exe\0'.encode('utf-16le'), data)
        self.assertIn(struct.pack('<HH', 0x409, 1200), data)

    def test_icon_group_references_every_embedded_png(self):
        resources = host.icon_resources()
        icons = {name: data for kind, name, data in resources if kind == 3}
        group = next(data for kind, name, data in resources if kind == 14)
        self.assertEqual(struct.unpack_from('<HHH', group), (0, 1, 7))
        for index in range(7):
            width, height, _colors, _reserved, planes, bits, size, identifier = struct.unpack_from('<BBBBHHIH', group, 6 + 14 * index)
            self.assertEqual((planes, bits), (1, 32))
            self.assertEqual(size, len(icons[identifier]))
            self.assertEqual((width or 256, height or 256), struct.unpack('>II', icons[identifier][16:24]))

    def test_launcher_overrides_are_removed_without_changing_the_original_environment(self):
        environment = {'KEEP': 'value', '__PYVENV_LAUNCHER__': 'old.exe', 'PYTHONEXECUTABLE': 'old.exe'}
        self.assertEqual(host.host_environment(environment), {'KEEP': 'value'})
        self.assertEqual(environment['__PYVENV_LAUNCHER__'], 'old.exe')


@unittest.skipUnless(os.name == 'nt' and sys.version_info[:2] == (3, 12), 'Native Windows Python 3.12 check')
class NativeWindowsHostTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='Darwin prueba ñ ')
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name).resolve()
        (self.project / 'VERSION.txt').write_text('Darwin Archipelago REMAKE 1.5.7\n')
        venv.EnvBuilder(with_pip=False).create(self.project / '.venv')
        self.original = {path: host._sha(path) for path in (
            Path(sys.base_prefix) / 'python.exe', Path(sys.base_prefix) / 'pythonw.exe',
            Path(sys.base_prefix) / 'python312.dll', self.project / '.venv' / 'pyvenv.cfg',
            self.project / '.venv' / 'Scripts' / 'python.exe',
        )}
        self.hosts = host.prepare_windows_hosts(self.project)
        self.assertEqual(set(self.hosts), {'panel', 'bot'})

    def probe(self, role):
        report = self.project / (role + '-report.json')
        code = '''import ctypes,json,pathlib,sys
sys.path.insert(0,sys.argv[2])
import windows_host
api=ctypes.WinDLL('kernel32')
api.GetModuleFileNameW.argtypes=[ctypes.c_void_p,ctypes.c_wchar_p,ctypes.c_uint]
api.GetModuleFileNameW.restype=ctypes.c_uint
buffer=ctypes.create_unicode_buffer(32768)
assert api.GetModuleFileNameW(None,buffer,len(buffer))
data={'executable':sys.executable,'image':buffer.value,'prefix':sys.prefix,
      'base':sys.base_prefix,'base_executable':sys._base_executable,'version':list(sys.version_info[:2])}
shell=ctypes.WinDLL('shell32')
shell.GetCurrentProcessExplicitAppUserModelID.argtypes=[ctypes.POINTER(ctypes.c_void_p)]
shell.GetCurrentProcessExplicitAppUserModelID.restype=ctypes.c_long
identifier=ctypes.c_void_p()
assert shell.GetCurrentProcessExplicitAppUserModelID(ctypes.byref(identifier))==0
data['app_id']=ctypes.wstring_at(identifier)
ole=ctypes.WinDLL('ole32')
ole.CoTaskMemFree.argtypes=[ctypes.c_void_p]
ole.CoTaskMemFree.restype=None
ole.CoTaskMemFree(identifier)
if sys.argv[3]=='panel':
    import tkinter
    from app_icon import apply_window_icon,set_taskbar_identity
    assert set_taskbar_identity()
    root=tkinter.Tk()
    root.withdraw()
    assert apply_window_icon(root)
    data['icon_sizes']=[image.width() for image in root._darwin_icon_images]
    root.update()
    root.destroy()
pathlib.Path(sys.argv[1]).write_text(json.dumps(data),encoding='utf-8')
'''
        result = subprocess.run([str(self.hosts[role]), '-c', code, str(report), str(ROOT), role],
            env=host.host_environment(os.environ), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        self.assertTrue(report.is_file(), result.stderr.decode(errors='replace'))
        return json.loads(report.read_text(encoding='utf-8'))

    def test_bot_runs_as_darwin_and_uses_the_existing_virtual_environment(self):
        data = self.probe('bot')
        self.assertEqual(Path(data['executable']), self.hosts['bot'])
        self.assertEqual(Path(data['image']), self.hosts['bot'])
        self.assertEqual(Path(data['prefix']), self.project / '.venv')
        self.assertEqual(Path(data['base']), Path(sys.base_prefix))
        self.assertTrue(Path(data['base_executable']).is_file())
        self.assertEqual(data['version'], [3, 12])

    def test_panel_and_bot_share_the_executable_name_description_and_application_id(self):
        from app_icon import APP_USER_MODEL_ID
        self.assertEqual(self.hosts['panel'], self.hosts['bot'])
        self.assertEqual(self.hosts['panel'].name, 'DarwinArchipelago.exe')
        self.assertEqual(len(list(self.hosts['panel'].parent.glob('*.exe'))), 1)
        self.assertEqual(self.probe('panel')['app_id'], APP_USER_MODEL_ID)
        self.assertEqual(self.probe('bot')['app_id'], APP_USER_MODEL_ID)

    def test_panel_uses_the_native_darwin_image_and_tk_icons(self):
        data = self.probe('panel')
        self.assertEqual(Path(data['image']), self.hosts['panel'])
        self.assertEqual(Path(data['prefix']), self.project / '.venv')
        self.assertEqual(data['icon_sizes'], [16, 24, 32, 48, 64, 128, 256])

    def test_task_manager_file_description_is_darwin_for_both_roles(self):
        from ctypes import wintypes
        api = ctypes.WinDLL('version', use_last_error=True)
        api.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        api.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        api.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        api.GetFileVersionInfoW.restype = wintypes.BOOL
        api.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                      ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        api.VerQueryValueW.restype = wintypes.BOOL
        for role, path in self.hosts.items():
            size = api.GetFileVersionInfoSizeW(str(path), None)
            self.assertGreater(size, 0)
            data = ctypes.create_string_buffer(size)
            self.assertTrue(api.GetFileVersionInfoW(str(path), 0, size, data))
            value, length = ctypes.c_void_p(), wintypes.UINT()
            self.assertTrue(api.VerQueryValueW(data, '\\StringFileInfo\\040904B0\\FileDescription',
                                             ctypes.byref(value), ctypes.byref(length)))
            self.assertEqual(ctypes.wstring_at(value), host.ROLES[role][1])

    def test_windows_can_extract_the_darwin_icons_from_both_executables(self):
        from ctypes import wintypes
        shell = ctypes.WinDLL('shell32')
        shell.ExtractIconExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                       ctypes.POINTER(wintypes.HICON), ctypes.POINTER(wintypes.HICON), wintypes.UINT]
        shell.ExtractIconExW.restype = wintypes.UINT
        user = ctypes.WinDLL('user32')
        user.DestroyIcon.argtypes = [wintypes.HICON]
        user.DestroyIcon.restype = wintypes.BOOL
        for path in self.hosts.values():
            large, small = wintypes.HICON(), wintypes.HICON()
            self.assertEqual(shell.ExtractIconExW(str(path), 0, ctypes.byref(large), ctypes.byref(small), 1), 2)
            try:
                self.assertTrue(large.value)
                self.assertTrue(small.value)
            finally:
                if large.value:
                    user.DestroyIcon(large)
                if small.value:
                    user.DestroyIcon(small)

    def test_prepared_hosts_are_reused_and_original_python_files_are_untouched(self):
        before = {path: (path.stat().st_mtime_ns, host._sha(path)) for path in self.hosts.values()}
        self.assertEqual(host.prepare_windows_hosts(self.project), self.hosts)
        self.assertEqual(before, {path: (path.stat().st_mtime_ns, host._sha(path)) for path in self.hosts.values()})
        self.assertEqual(self.original, {path: host._sha(path) for path in self.original})

    def test_corrupt_private_host_is_not_executed(self):
        self.hosts['bot'].write_bytes(b'corrupt private fixture')
        self.assertIsNone(host.desktop_python(self.project, 'bot'))
        self.assertEqual(self.original, {path: host._sha(path) for path in self.original})

    def test_new_version_keeps_a_running_host_unchanged(self):
        before = host._sha(self.hosts['bot'])
        child = subprocess.Popen([str(self.hosts['bot']), '-c', 'import time;time.sleep(20)'],
            env=host.host_environment(os.environ), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            (self.project / 'VERSION.txt').write_text('Darwin Archipelago REMAKE 1.5.8\n')
            updated = host.prepare_windows_hosts(self.project)
            self.assertNotEqual(updated['bot'].parent, self.hosts['bot'].parent)
            self.assertEqual(host._sha(self.hosts['bot']), before)
            self.assertIsNone(child.poll())
        finally:
            child.kill()
            child.wait(timeout=5)

    def test_actual_supervisor_uses_darwin_identity_and_preserves_shutdown(self):
        from bot_runner import BotRunner
        for name in ('bot_supervisor.py', 'process_lifetime.py', 'update_lock.py', 'windows_host.py', 'app_icon.py'):
            shutil.copyfile(ROOT / name, self.project / name)
        (self.project / '.env').write_text('DISCORD_TOKEN=offline-native-test\n')
        (self.project / 'status_panel.py').write_text('def release_panel(**kwargs):\n    return "offline fixture stopped"\n')
        (self.project / 'bot.py').write_text('''import ctypes,json,os,sys,time
from pathlib import Path
directory=Path(os.environ['DATA_DIR'])
directory.mkdir(parents=True,exist_ok=True)
buffer=ctypes.create_unicode_buffer(32768)
api=ctypes.WinDLL('kernel32')
api.GetModuleFileNameW.argtypes=[ctypes.c_void_p,ctypes.c_wchar_p,ctypes.c_uint]
api.GetModuleFileNameW.restype=ctypes.c_uint
assert api.GetModuleFileNameW(None,buffer,len(buffer))
(directory/'native-worker.json').write_text(json.dumps({'pid':os.getpid(),'image':buffer.value,'executable':sys.executable}),encoding='utf-8')
print('Darwin listo (offline native process check)',flush=True)
while not (directory/'stop.request').exists():time.sleep(.02)
''', encoding='utf-8')
        data = self.project / 'data'
        values = {'DISCORD_TOKEN': 'offline-native-test', 'DATA_DIR': str(data),
                  'ARCHIPELAGO_LOBBY_CHANNEL_ID': '', 'PYTHON_DOTENV_DISABLED': '1'}
        with patch.dict(os.environ, values):
            runner = BotRunner(self.project)
            process = None
            try:
                runner.start()
                process = runner.proc
                deadline, output = time.monotonic() + 12, []
                while time.monotonic() < deadline and runner.state != 'on':
                    output.extend(runner.tick())
                    time.sleep(.03)
                self.assertEqual(runner.state, 'on', '\n'.join(output))
                record = json.loads((data / 'native-worker.json').read_text(encoding='utf-8'))
                self.assertEqual(Path(record['image']), self.hosts['bot'])
                self.assertEqual(Path(record['executable']), self.hosts['bot'])
                self.assertEqual(Path(runner.proc.args[0]), self.hosts['bot'])
                self.assertTrue(runner.stop(grace_seconds=5))
                self.assertEqual(runner.exit_code, 0, '\n'.join(runner.tick()))
            finally:
                runner.stop(grace_seconds=1)
                if process is not None and process.stdout is not None:
                    process.stdout.close()

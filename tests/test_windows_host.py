"""Native Windows process identity, with no Discord connection or credentials."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import venv

import windows_host as host


ROOT = Path(__file__).resolve().parents[1]


class ResourceDataTests(unittest.TestCase):
    def test_version_information_is_a_complete_native_block(self):
        data = host.version_resource('Darwin Panel', 'DarwinPanel.exe', '1.5.5')
        length, value_length, kind = struct.unpack_from('<HHH', data)
        self.assertEqual((length, value_length, kind), (len(data), 52, 0))
        self.assertIn('Darwin Panel\0'.encode('utf-16le'), data)
        self.assertIn('DarwinPanel.exe\0'.encode('utf-16le'), data)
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
        self.project = Path(directory.name)
        (self.project / 'VERSION.txt').write_text('Darwin Archipelago REMAKE 1.5.5\n')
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

    def test_prepared_hosts_are_reused_and_original_python_files_are_untouched(self):
        before = {path: (path.stat().st_mtime_ns, host._sha(path)) for path in self.hosts.values()}
        self.assertEqual(host.prepare_windows_hosts(self.project), self.hosts)
        self.assertEqual(before, {path: (path.stat().st_mtime_ns, host._sha(path)) for path in self.hosts.values()})
        self.assertEqual(self.original, {path: host._sha(path) for path in self.original})

    def test_corrupt_private_host_is_not_executed(self):
        self.hosts['bot'].write_bytes(b'corrupt private fixture')
        self.assertIsNone(host.desktop_python(self.project, 'bot'))
        self.assertEqual(self.original, {path: host._sha(path) for path in self.original})

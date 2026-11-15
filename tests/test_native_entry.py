"""Actual GUI executable startup; all child scripts are offline fixtures."""
import ctypes
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import unittest
import venv

from launcher_assets import HASHES, launcher_bytes


class NativeEntryAssetsTests(unittest.TestCase):
    def test_every_layout_contains_a_verified_x64_gui_application(self):
        import hashlib
        self.assertEqual(set(HASHES),{'auto','Farol','Darwin','flat'})
        for layout in HASHES:
            with self.subTest(layout=layout):
                data=launcher_bytes(layout)
                self.assertEqual(hashlib.sha256(data).hexdigest(),HASHES[layout])
                self.assertTrue(data.startswith(b'MZ'))
                pe=struct.unpack_from('<I',data,0x3c)[0]
                self.assertEqual(data[pe:pe+4],b'PE\0\0')
                self.assertEqual(struct.unpack_from('<H',data,pe+4)[0],0x8664)
                self.assertEqual(struct.unpack_from('<H',data,pe+24+68)[0],2)


@unittest.skipUnless(os.name=='nt','Native Windows executable check')
class NativeEntryWindowsTests(unittest.TestCase):
    def exercise(self,folder,layout='auto',ambiguous=False,legacy_hint=False):
        from ctypes import wintypes
        with tempfile.TemporaryDirectory(prefix='Farol exe ñ ') as directory:
            base=Path(directory).resolve()
            app=base/folder
            app.mkdir(exist_ok=True)
            (base/'Farol.exe').write_bytes(launcher_bytes(layout))
            venv.EnvBuilder(with_pip=False).create(app/'.venv')
            (app/'startup_ui.py').write_bytes(b'# offline feature marker')
            (app/'iniciar_darwin.py').write_text('''
import ctypes,json,os,sys
from pathlib import Path
api=ctypes.windll.kernel32
api.GetConsoleWindow.restype=ctypes.c_void_p
api.GetStdHandle.argtypes=[ctypes.c_ulong]
api.GetStdHandle.restype=ctypes.c_void_p
api.GetConsoleMode.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_ulong)]
def console_stream(kind):
    mode=ctypes.c_ulong()
    return bool(api.GetConsoleMode(api.GetStdHandle(kind),ctypes.byref(mode)))
Path(__file__).with_name('launched.json').write_text(json.dumps({
 'args':sys.argv[1:],'console':api.GetConsoleWindow(),
 'pid':os.getpid(),'parent':os.getppid(),'console_streams':[console_stream(i) for i in (-10,-11,-12)]}))
''',encoding='utf-8')
            if ambiguous:
                other=base/'Farol'
                other.mkdir()
                (other/'iniciar_darwin.py').write_bytes(b'# must not open this install')
            if legacy_hint:
                import desktop_entry
                (base/'INICIAR.vbs').write_bytes(desktop_entry._script('Darwin'))
            # GUI subsystem + direct CreateProcess: no cmd, PowerShell or
            # Windows Script Host participates in launching the fixture.
            subprocess.run([str(base/'Farol.exe')],check=True,timeout=10)
            target=app/'launched.json'
            deadline=time.monotonic()+8
            while not target.exists() and time.monotonic()<deadline:
                time.sleep(.03)
            self.assertTrue(target.is_file(),(folder,layout))
            data=json.loads(target.read_text())
            self.assertEqual(data['args'],['--welcome'])
            self.assertFalse(data['console'])
            # Windows CRT also calls NUL a tty; GetConsoleMode distinguishes
            # the harmless NUL streams from an actual inherited console.
            self.assertEqual(data['console_streams'],[False,False,False])
            api=ctypes.WinDLL('kernel32',use_last_error=True)
            api.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
            api.OpenProcess.restype=wintypes.HANDLE
            api.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
            api.CloseHandle.argtypes=[wintypes.HANDLE]
            api.QueryFullProcessImageNameW.argtypes=[wintypes.HANDLE,wintypes.DWORD,wintypes.LPWSTR,ctypes.POINTER(wintypes.DWORD)]
            for pid in (data['pid'],data['parent']):
                handle=api.OpenProcess(0x100000|0x1000,False,pid)
                if not handle:
                    continue
                try:
                    if pid==data['parent']:
                        name=ctypes.create_unicode_buffer(32768)
                        length=wintypes.DWORD(len(name))
                        if not api.QueryFullProcessImageNameW(handle,0,name,ctypes.byref(length)):
                            continue
                        if not Path(name.value).resolve().is_relative_to(app):
                            continue
                    self.assertEqual(api.WaitForSingleObject(handle,5000),0)
                finally:
                    api.CloseHandle(handle)

    def test_auto_entry_works_in_farol_darwin_and_flat_layouts(self):
        for folder in ('Farol','Darwin',''):
            with self.subTest(folder=folder):
                self.exercise(folder)

    def test_bound_entry_keeps_the_active_darwin_install_when_both_folders_exist(self):
        self.exercise('Darwin',layout='Darwin',ambiguous=True)

    def test_manual_entry_honors_the_old_active_install_without_executing_vbs(self):
        self.exercise('Darwin',ambiguous=True,legacy_hint=True)


if __name__=='__main__':
    unittest.main()

"""The visible entry must keep the active install and preserve every user file."""
from pathlib import Path
import tempfile
import unittest

import desktop_entry


ROOT = Path(__file__).resolve().parents[1]


class DesktopEntryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='farol-entry-')
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()

    def app(self, folder='Farol'):
        root = self.base / folder if folder else self.base
        root.mkdir(exist_ok=True)
        (root / 'iniciar_darwin.py').write_bytes(b'# offline fixture')
        self.protected = {
            '.env':b'OPERATOR_NAME=keiron\nDISCORD_TOKEN=offline-fixture\n',
            'data/sessions/1-2/state.json':b'{"partida":"conservada"}',
            'data/.archipelago-webhost-session.json':b'{"owner":"offline"}',
            '.venv/pyvenv.cfg':b'preserve-environment',
            'permisos_discord.json':b'{"admin_user_id":"7"}',
        }
        for name, data in self.protected.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return root

    def check_preserved(self, root):
        for name, data in self.protected.items():
            self.assertEqual((root/name).read_bytes(),data,name)

    def test_embedded_entry_matches_the_distributed_gui_script(self):
        self.assertEqual(desktop_entry.ENTRY_SCRIPT.replace(b'\r\n',b'\n'),
                         (ROOT/'INICIAR.vbs').read_bytes().replace(b'\r\n',b'\n'))

    def test_migration_leaves_one_gui_entry_and_backs_up_the_original_batch_bytes(self):
        root = self.app()
        batch = self.base / 'INICIAR.bat'
        original = (ROOT/'INICIAR.bat').read_bytes().replace(b'\r\n',b'\n').replace(b'\n',b'\r\n')
        batch.write_bytes(original)
        result = desktop_entry.install_entry(root)
        self.assertEqual(result,self.base/'Farol.exe')
        self.assertFalse(batch.exists())
        self.assertEqual({p.name for p in self.base.iterdir()}, {'Farol','Farol.exe'})
        backups = list((root/'inicio_anterior').glob('*.bat'))
        self.assertEqual(len(backups),1)
        self.assertEqual(backups[0].read_bytes(),original)
        self.check_preserved(root)
        self.assertEqual(desktop_entry.install_entry(root),result)
        self.assertEqual(len(list((root/'inicio_anterior').glob('*.bat'))),1)

    def test_flat_install_stays_flat_and_gets_its_own_gui_entry(self):
        root = self.app('')
        (root/'INICIAR.bat').write_bytes((ROOT/'INICIAR.bat').read_bytes())
        self.assertEqual(desktop_entry.install_entry(root),root/'Farol.exe')
        from launcher_assets import launcher_bytes
        self.assertEqual((root/'Farol.exe').read_bytes(),launcher_bytes('flat'))
        self.assertFalse((root/'INICIAR.bat').exists())
        self.check_preserved(root)

    def test_darwin_install_remains_selected_even_when_a_farol_folder_also_exists(self):
        root = self.app('Darwin')
        other = self.base/'Farol'
        other.mkdir()
        (other/'iniciar_darwin.py').write_bytes(b'# another installation')
        (self.base/'INICIAR.bat').write_bytes((ROOT/'INICIAR.bat').read_bytes())
        gui = desktop_entry.install_entry(root)
        self.assertEqual(gui,self.base/'Farol.exe')
        from launcher_assets import launcher_bytes
        self.assertEqual(gui.read_bytes(),launcher_bytes('Darwin'))
        self.check_preserved(root)

    def test_custom_launchers_are_preserved_without_changing_their_environment(self):
        root = self.app()
        custom = b'@echo off\nset DATA_DIR=X:\\my-private-data\n'
        (self.base/'INICIAR.bat').write_bytes(custom)
        (root/'INICIAR.bat').write_bytes(custom)
        self.assertIsNone(desktop_entry.install_entry(root))
        self.assertEqual((self.base/'INICIAR.bat').read_bytes(),custom)
        self.assertEqual((root/'INICIAR.bat').read_bytes(),custom)
        self.assertFalse((self.base/'Farol.exe').exists())
        self.assertFalse((root/'INICIAR.vbs').exists())
        self.check_preserved(root)

    def test_a_custom_gui_entry_is_not_overwritten(self):
        root = self.app('')
        custom = b'MsgBox "custom entry"\n'
        (root/'INICIAR.vbs').write_bytes(custom)
        (root/'INICIAR.bat').write_bytes((ROOT/'INICIAR.bat').read_bytes())
        self.assertIsNone(desktop_entry.install_entry(root))
        self.assertEqual((root/'INICIAR.vbs').read_bytes(),custom)
        self.assertTrue((root/'INICIAR.bat').exists())
        self.check_preserved(root)

    def test_native_entry_retires_the_known_vbs_without_using_its_file_association(self):
        root = self.app()
        original = desktop_entry._script('Farol')
        (self.base/'INICIAR.vbs').write_bytes(original)
        target = desktop_entry.install_entry(root)
        self.assertEqual(target,self.base/'Farol.exe')
        self.assertFalse((self.base/'INICIAR.vbs').exists())
        self.assertEqual({p.name for p in self.base.iterdir()},{'Farol','Farol.exe'})
        backups=list((root/'inicio_anterior').glob('*.vbs'))
        self.assertEqual(len(backups),1)
        self.assertEqual(backups[0].read_bytes(),original)
        self.check_preserved(root)

    def test_an_unrecognized_executable_is_preserved(self):
        root = self.app('')
        custom = b'MZ-custom-user-file'
        (root/'Farol.exe').write_bytes(custom)
        (root/'INICIAR.vbs').write_bytes(desktop_entry.ENTRY_SCRIPT)
        self.assertIsNone(desktop_entry.install_entry(root))
        self.assertEqual((root/'Farol.exe').read_bytes(),custom)
        self.assertTrue((root/'INICIAR.vbs').exists())
        self.check_preserved(root)

    def test_custom_parent_entry_keeps_the_internal_compatibility_script_in_place(self):
        root = self.app()
        custom = b'MsgBox "custom parent entry"\n'
        original = (ROOT/'INICIAR.bat').read_bytes()
        (self.base/'INICIAR.vbs').write_bytes(custom)
        (root/'INICIAR.bat').write_bytes(original)
        self.assertIsNone(desktop_entry.install_entry(root))
        self.assertEqual((root/'INICIAR.bat').read_bytes(),original)
        self.assertEqual((self.base/'INICIAR.vbs').read_bytes(),custom)
        self.assertFalse((root/'INICIAR.vbs').exists())

    def test_git_checkouts_do_not_move_tracked_source_files(self):
        root = self.app('')
        (root/'.git').mkdir()
        original = (ROOT/'INICIAR.bat').read_bytes()
        (root/'INICIAR.bat').write_bytes(original)
        self.assertIsNone(desktop_entry.install_entry(root))
        self.assertEqual((root/'INICIAR.bat').read_bytes(),original)
        self.assertFalse((root/'INICIAR.vbs').exists())


if __name__ == '__main__':
    unittest.main()

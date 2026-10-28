import json
import io
from contextlib import redirect_stdout
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dotenv import dotenv_values
from config import ADMIN_SETTINGS_FILENAME, load_admin_user_id

import iniciar_darwin as startup


class InstallationImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='darwin-import-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source, self.target = self.root / 'old bot', self.root / 'new' / 'Darwin'
        self.source.mkdir()
        self.target.mkdir(parents=True)
        (self.source / 'bot.py').write_text('# previous installation')
        (self.source / '.env').write_text(
            'DISCORD_TOKEN=offline-test-token\nDATA_DIR=./data\nARCHIPELAGO_DIR=./Archipelago\n',
            encoding='utf-8',
        )
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.data = self.source / 'data'
        self.session = self.data / 'sessions' / '123-456'
        (self.session / 'output').mkdir(parents=True)
        self.archive = self.session / 'output' / 'AP_seed.zip'
        self.archive.write_bytes(b'previous-seed-output')
        self.state = self.session / 'state.json'
        self.state.write_text(json.dumps({
            'event': {'name': 'Existing game'}, 'closed': False,
            'generation': {'archive': str(self.archive)},
        }))
        (self.data / '.archipelago-webhost-session.json').write_bytes(b'fake-private-owner-cookie')
        (self.session / 'hosted-room.json').write_bytes(b'fake-room-metadata')
        (self.session / 'Players').mkdir()
        (self.session / 'Players' / 'player.yaml').write_bytes(b'game: APQuest\n')
        (self.session / 'APWorlds').mkdir()
        (self.session / 'APWorlds' / 'game.apworld').write_bytes(b'fake-unchanged-input')

    def snapshot(self):
        return {str(p.relative_to(self.source)): p.read_bytes()
                for p in self.source.rglob('*') if p.is_file() and not p.is_symlink()}

    def test_import_preserves_original_owner_inputs_and_rebases_seed(self):
        before = self.snapshot()
        (self.target / '.env').write_text('DISCORD_TOKEN=\nDATA_DIR=./data\n')
        result = startup.importar_instalacion(self.source, self.target)
        self.assertEqual(result['sesiones'], 1)
        self.assertEqual(result['rutas_actualizadas'], 1)
        self.assertEqual(self.snapshot(), before)
        imported = self.target / 'data' / 'sessions' / '123-456'
        for name in ('hosted-room.json', 'Players/player.yaml', 'APWorlds/game.apworld'):
            self.assertEqual((imported / name).read_bytes(), (self.session / name).read_bytes())
        self.assertEqual((self.target / 'data' / '.archipelago-webhost-session.json').read_bytes(),
                         (self.data / '.archipelago-webhost-session.json').read_bytes())
        state = json.loads((imported / 'state.json').read_text())
        self.assertEqual(Path(state['generation']['archive']), imported / 'output' / 'AP_seed.zip')
        self.assertTrue(Path(state['generation']['archive']).is_file())
        config = dotenv_values(self.target / '.env')
        self.assertEqual(config['DATA_DIR'], './data')
        self.assertEqual(config['ARCHIPELAGO_DIR'], './Archipelago')
        self.assertEqual(config['DISCORD_TOKEN'], 'offline-test-token')
        self.assertTrue((self.target / '.env.antes-de-importar').is_file())

    def test_windows_absolute_archive_path_is_rebased_by_filename(self):
        self.state.write_text(json.dumps({'generation': {'archive': r'C:\old bot\data\sessions\123-456\output\AP_seed.zip'}}))
        startup.importar_instalacion(self.source, self.target)
        state = json.loads((self.target / 'data/sessions/123-456/state.json').read_text())
        self.assertEqual(Path(state['generation']['archive']), self.target / 'data/sessions/123-456/output/AP_seed.zip')

    def test_personal_discord_permissions_migrate_byte_exact_without_altering_source(self):
        content = b'{\n  "admin_user_id": "222222222222222222"\n}\n'
        (self.source / ADMIN_SETTINGS_FILENAME).write_bytes(content)
        before = self.snapshot()

        startup.importar_instalacion(self.source, self.target)

        self.assertEqual((self.target / ADMIN_SETTINGS_FILENAME).read_bytes(), content)
        self.assertEqual(load_admin_user_id(self.target, '111111111111111111'), 222222222222222222)
        self.assertEqual(self.snapshot(), before)

    def test_explicit_discord_administrator_revocation_migrates(self):
        (self.source / ADMIN_SETTINGS_FILENAME).write_bytes(b'{"admin_user_id": null}\n')
        with (self.source / '.env').open('a') as stream:
            stream.write('DISCORD_ADMIN_USER_ID=111111111111111111\n')

        startup.importar_instalacion(self.source, self.target)

        settings = dotenv_values(self.target / '.env')
        self.assertIsNone(load_admin_user_id(self.target, settings['DISCORD_ADMIN_USER_ID']))

    def test_old_install_without_permission_file_does_not_create_one(self):
        startup.importar_instalacion(self.source, self.target)
        self.assertFalse((self.target / ADMIN_SETTINGS_FILENAME).exists())

    def test_existing_target_discord_permissions_are_never_overwritten(self):
        target_permissions = self.target / ADMIN_SETTINGS_FILENAME
        content = b'{"admin_user_id": "333333333333333333"}\n'
        target_permissions.write_bytes(content)
        with self.assertRaisesRegex(ValueError, 'permisos de Discord configurados'):
            startup.importar_instalacion(self.source, self.target)
        self.assertEqual(target_permissions.read_bytes(), content)
        self.assertFalse((self.target / 'data').exists())
        self.assertFalse((self.target / '.env').exists())

    def test_permission_symlink_cannot_import_an_unrelated_account(self):
        unrelated = self.root / 'unrelated-permissions.json'
        unrelated.write_bytes(b'{"admin_user_id": "333333333333333333"}\n')
        try:
            (self.source / ADMIN_SETTINGS_FILENAME).symlink_to(unrelated)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        with self.assertRaisesRegex(ValueError, 'permisos antiguo es un enlace'):
            startup.importar_instalacion(self.source, self.target)
        self.assertFalse((self.target / ADMIN_SETTINGS_FILENAME).exists())
        self.assertFalse((self.target / 'data').exists())

    def test_invalid_or_uncopyable_permission_file_cannot_half_import(self):
        source_permissions = self.source / ADMIN_SETTINGS_FILENAME
        source_permissions.write_bytes(b'{malformed')
        with self.assertRaisesRegex(RuntimeError, 'configuración válida'):
            startup.importar_instalacion(self.source, self.target)
        self.assertFalse((self.target / 'data').exists())
        self.assertFalse((self.target / '.env').exists())
        self.assertFalse((self.target / ADMIN_SETTINGS_FILENAME).exists())

        source_permissions.write_bytes(b'{"admin_user_id": "222222222222222222"}\n')
        copyfile = startup.shutil.copyfile
        def fail_permission_copy(source, target, **kwargs):
            if Path(source) == source_permissions:
                raise OSError('simulated permission copy failure')
            return copyfile(source, target, **kwargs)
        with patch('iniciar_darwin.shutil.copyfile', side_effect=fail_permission_copy):
            with self.assertRaisesRegex(OSError, 'permission copy failure'):
                startup.importar_instalacion(self.source, self.target)
        self.assertFalse((self.target / 'data').exists())
        self.assertFalse((self.target / '.env').exists())
        self.assertFalse((self.target / ADMIN_SETTINGS_FILENAME).exists())

    def test_permission_or_env_publish_failure_restores_empty_target_and_old_env(self):
        (self.source / ADMIN_SETTINGS_FILENAME).write_bytes(b'{"admin_user_id": "222222222222222222"}\n')
        previous_env = b'# existing blank setup\nDISCORD_TOKEN=\nOPERATOR_NAME=kept-value\n'
        before = self.snapshot()
        replace = Path.replace
        for failing_name in (ADMIN_SETTINGS_FILENAME, '.env'):
            with self.subTest(failing_name=failing_name):
                (self.target / '.env').write_bytes(previous_env)
                (self.target / 'data').mkdir(exist_ok=True)
                def fail_publish(path, target):
                    if path.name == failing_name:
                        raise OSError('simulated settings lock')
                    return replace(path, target)
                with patch.object(Path, 'replace', fail_publish):
                    with self.assertRaisesRegex(OSError, 'settings lock'):
                        startup.importar_instalacion(self.source, self.target)
                self.assertEqual((self.target / '.env').read_bytes(), previous_env)
                self.assertTrue((self.target / 'data').is_dir())
                self.assertFalse(any((self.target / 'data').iterdir()))
                self.assertFalse((self.target / ADMIN_SETTINGS_FILENAME).exists())
                self.assertEqual(self.snapshot(), before)

    def test_external_data_directory_is_imported_instead_of_default(self):
        external = self.root / 'shared data'
        self.data.rename(external)
        (self.source / '.env').write_text(f"DISCORD_TOKEN=offline-test-token\nDATA_DIR='{external}'\n")
        report = startup.importar_instalacion(self.source, self.target)
        self.assertEqual(report['sesiones'], 1)
        self.assertEqual((self.target / 'data/.archipelago-webhost-session.json').read_bytes(),
                         (external / '.archipelago-webhost-session.json').read_bytes())

    def test_organized_outer_folder_is_accepted(self):
        outer = self.root / 'organized'
        outer.mkdir()
        moved = outer / 'Darwin'
        self.source.rename(moved)
        report = startup.importar_instalacion(outer, self.target)
        self.assertEqual(report['sesiones'], 1)

    def test_generated_caches_and_stop_request_are_not_imported(self):
        for name in ('_runtime_deps/platform/dependency.py', 'stop.request',
                     'sessions/123-456/runtime/user/base.rom', 'sessions/123-456/logs/old.log',
                     'sessions/123-456/__pycache__/old.pyc'):
            p = self.data / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('generated')
        startup.importar_instalacion(self.source, self.target)
        for p in (self.target / 'data').rglob('*'):
            self.assertFalse(p.name in ('_runtime_deps', 'stop.request', 'runtime', 'logs', '__pycache__'))

    def test_existing_user_data_or_active_configuration_are_never_replaced(self):
        new_data = self.target / 'data'
        new_data.mkdir()
        keep = new_data / 'keep.txt'
        keep.write_text('newer data')
        with self.assertRaisesRegex(ValueError, 'ya tiene datos'):
            startup.importar_instalacion(self.source, self.target)
        self.assertEqual(keep.read_text(), 'newer data')
        keep.unlink()
        (self.target / '.env').write_text('DISCORD_TOKEN=another-offline-token\n')
        with self.assertRaisesRegex(ValueError, 'configuracion activa'):
            startup.importar_instalacion(self.source, self.target)
        self.assertIn('another-offline-token', (self.target / '.env').read_text())

    def test_symlinks_cannot_copy_unrelated_private_files(self):
        secret = self.root / 'unrelated.txt'
        secret.write_text('outside-copy-boundary')
        try:
            (self.data / 'external').symlink_to(secret)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        with self.assertRaisesRegex(ValueError, 'enlaces'):
            startup.importar_instalacion(self.source, self.target)
        self.assertFalse((self.target / 'data').exists())
        self.assertFalse((self.target / '.env').exists())
        self.assertEqual(secret.read_text(), 'outside-copy-boundary')

    def test_configuration_commit_failure_rolls_back_new_data(self):
        original = Path.replace
        def fail_env(path, target):
            if path.name == '.env':
                raise OSError('simulated file lock')
            return original(path, target)
        before = self.snapshot()
        with patch.object(Path, 'replace', fail_env):
            with self.assertRaises(OSError):
                startup.importar_instalacion(self.source, self.target)
        self.assertFalse((self.target / 'data').exists())
        self.assertFalse((self.target / '.env').exists())
        self.assertEqual(self.snapshot(), before)


class StartupFlowTests(unittest.TestCase):
    def test_windows_readiness_probe_does_not_open_an_extra_console(self):
        root = Path('/unused')
        with patch.object(startup.os, 'name', 'nt'), \
                patch('iniciar_darwin.Path.is_file', return_value=True), \
                patch.object(startup.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                patch('iniciar_darwin.subprocess.run') as probe:
            probe.return_value.returncode = 0
            self.assertTrue(startup.entorno_disponible(root))
        self.assertEqual(probe.call_args.kwargs['creationflags'], 0x08000000)
        self.assertIn('Scripts/python.exe', probe.call_args.args[0][0].replace('\\', '/'))

    def test_import_worker_returns_only_result_without_opening_ui_or_installing(self):
        report = {'sesiones': 2, 'archivos': 4, 'rutas_actualizadas': 1}
        with patch.object(startup, 'importar_instalacion', return_value=report) as copy, \
                patch.object(startup, 'preparar_entorno') as install, \
                patch.object(startup, 'configurar') as ui, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(startup.main(['--importar', '/old', '--destino', '/new']), 0)
        self.assertEqual(json.loads(output.getvalue()), {'ok': True, 'report': report})
        copy.assert_called_once_with(Path('/old'), Path('/new'))
        install.assert_not_called()
        ui.assert_not_called()

    def test_import_worker_reports_failure_without_claiming_success(self):
        with patch.object(startup, 'importar_instalacion', side_effect=ValueError('No sobrescribir datos')), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(startup.main(['--importar', '/old', '--destino', '/new']), 1)
        self.assertEqual(json.loads(output.getvalue()), {'ok': False, 'error': 'No sobrescribir datos'})

    def test_existing_ready_environment_is_reused_without_installation(self):
        with patch.object(startup, 'entorno_disponible', return_value=True), \
                patch('iniciar_darwin.subprocess.run') as install:
            startup.preparar_entorno(Path('/unused'))
        install.assert_not_called()

    def test_missing_git_is_an_explicit_first_install_blocker(self):
        with patch.object(startup, 'entorno_disponible', return_value=False), \
                patch('iniciar_darwin.shutil.which', return_value=None), \
                patch('iniciar_darwin.subprocess.run') as install:
            with self.assertRaisesRegex(RuntimeError, 'Git'):
                startup.preparar_entorno(Path('/unused'))
        install.assert_not_called()

    def test_check_never_opens_ui_connects_or_installs(self):
        with patch.object(startup, 'entorno_disponible', return_value=True), \
                patch.object(startup, 'preparar_entorno') as install, \
                patch.object(startup, 'configurar') as config, \
                patch('iniciar_darwin.subprocess.Popen') as launch:
            self.assertEqual(startup.main(['--check']), 0)
        install.assert_not_called()
        config.assert_not_called()
        launch.assert_not_called()

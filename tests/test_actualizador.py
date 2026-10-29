"""Verified application updates preserve private data and recover interrupted writes."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import urllib.request
import warnings
import zipfile
from unittest.mock import patch

import actualizador as updater


SOURCE = Path(__file__).resolve().parents[1]
SECRET = 'offline-github-secret-do-not-store'


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='darwin-updater-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'Darwin'
        self.root.mkdir()
        self.requirements = b'discord.py==2.7.1\n'
        self.write('VERSION.txt', b'Darwin Archipelago REMAKE 1.3.10\n')
        self.write('requirements.txt', self.requirements)
        self.write('bot.py', b'# old bot\n')
        self.write('config.py', b'# old config\n')
        self.private = {
            '.env': b'DISCORD_TOKEN=offline-only\nDATA_DIR=./data\n',
            'permisos_discord.json': b'{"admin_user_id":"123456789012345678"}',
            'data/sessions/123-456/state.json': b'{"event":{"creator_user_id":7}}',
            'data/.archipelago-webhost-session.json': b'offline-owner-cookie',
            '.venv/keep.txt': b'existing Python environment',
            'Archipelago/Utils.py': b'__version__ = "0.6.8"\n',
            'Archipelago/worlds/custom.apworld': b'unchanged custom world',
            'Archipelago/host.yaml': b'unchanged local runtime settings',
        }
        for name, data in self.private.items():
            self.write(name, data)
        self.payload_files = {
            'bot.py': b'# new bot\n', 'config.py': b'# new config\n',
            'requirements.txt': self.requirements,
            'VERSION.txt': b'Darwin Archipelago REMAKE 1.4.0\n',
        }
        self.make_package()
        self.fetches = []
        self.credential_patch = patch('actualizador._git_credential', return_value={
            'username': 'offline-test', 'password': SECRET,
        })
        self.credential_patch.start()
        self.addCleanup(self.credential_patch.stop)
        self.fetch_patch = patch('actualizador._fetch', side_effect=self.fetch)
        self.fetch_patch.start()
        self.addCleanup(self.fetch_patch.stop)
        self.no_git = patch('actualizador.subprocess.run', side_effect=AssertionError('No real Git in updater tests'))
        self.no_git.start()
        self.addCleanup(self.no_git.stop)

    def write(self, name, data):
        path = self.root/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def make_package(self, *, extra=(), omit=(), version='1.4.0'):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, data in self.payload_files.items():
                if name not in omit:
                    archive.writestr('Darwin/'+name, data)
            for name, data in extra:
                archive.writestr(name, data)
        self.package = stream.getvalue()
        digest = hashlib.sha256(self.package).hexdigest()
        self.manifest = {
            'schema': 1, 'version': version,
            'package': f'actualizaciones/paquetes/darwin-bot-{version}-{digest[:12]}.zip',
            'sha256': digest, 'size': len(self.package), 'python': '3.12',
            'archipelago': '0.6.8',
            'requirements_sha256': hashlib.sha256(self.requirements).hexdigest(),
            'notes': 'Offline synthetic update',
        }

    def fetch(self, path, *args, **kwargs):
        self.fetches.append(path)
        if path.endswith('update.json'):
            return json.dumps(self.manifest).encode()
        if path == self.manifest['package']:
            return self.package
        raise AssertionError('Unexpected update source path: '+path)

    def stage(self):
        result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'ready', result)
        return result

    def assert_private_unchanged(self):
        for name, data in self.private.items():
            self.assertEqual((self.root/name).read_bytes(), data, name)
        for path in (self.root/'.updates').rglob('*') if (self.root/'.updates').exists() else ():
            if path.is_file():
                self.assertNotIn(SECRET.encode(), path.read_bytes(), str(path))

    def test_preferences_enable_automatic_updates_by_default_and_can_disable_them(self):
        self.assertTrue(updater.preferences(self.root)['automatic'])
        updater.set_automatic(self.root, False)
        self.assertFalse(updater.preferences(self.root)['automatic'])
        updater.set_automatic(self.root, True)
        self.assertTrue(updater.preferences(self.root)['automatic'])
        self.assert_private_unchanged()

    def test_installs_verified_code_and_keeps_private_configuration_games_and_runtime(self):
        self.stage()
        self.assertTrue(updater.apply_pending(self.root))
        self.assertEqual(updater.current_version(self.root), '1.4.0')
        self.assertEqual((self.root/'bot.py').read_bytes(), self.payload_files['bot.py'])
        self.assertEqual(updater.last_result(self.root)['status'], 'installed')
        self.assert_private_unchanged()

    def test_installation_never_flushes_a_read_only_backup_handle_on_windows(self):
        self.stage()
        fsync = os.fsync
        def windows_fsync(descriptor):
            if os.name == 'posix':
                import fcntl
                if fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                    raise OSError(9, 'Windows _commit cannot flush a read-only handle')
            return fsync(descriptor)
        with patch('actualizador.os.fsync', side_effect=windows_fsync):
            self.assertTrue(updater.apply_pending(self.root), updater.last_result(self.root))
        self.assertEqual(updater.current_version(self.root), '1.4.0')
        backups = list((self.root/'.updates/backups').glob('*/VERSION.txt'))
        self.assertEqual(len(backups), 1)
        self.assertIn(b'1.3.10', backups[0].read_bytes())
        self.assert_private_unchanged()

    def test_manual_install_reopens_the_updated_panel_only_after_verifying_version(self):
        self.stage()
        with patch('actualizador._show_install_error') as error, patch('actualizador.subprocess.Popen') as reopen:
            self.assertEqual(updater._install_and_open(self.root), 0)
        error.assert_not_called()
        self.assertEqual(updater.current_version(self.root), '1.4.0')
        self.assertEqual(reopen.call_args.args[0][-2:], [str(self.root/'iniciar_darwin.py'), '--panel'])
        self.assert_private_unchanged()

    def test_manual_install_failure_shows_the_reason_before_reopening_old_panel(self):
        self.stage()
        with patch('actualizador.shutil.copyfileobj', side_effect=PermissionError(13, SECRET)), \
                patch('actualizador._show_install_error') as error, patch('actualizador.subprocess.Popen') as reopen:
            self.assertEqual(updater._install_and_open(self.root), 1)
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        error.assert_called_once()
        message = error.call_args.args[0]
        self.assertIn('guardar el respaldo', message)
        self.assertIn('13', message)
        self.assertNotIn(SECRET, message)
        self.assertEqual(updater.last_result(self.root)['message'], message)
        reopen.assert_called_once()
        self.assert_private_unchanged()

    def test_busy_manual_install_reports_failure_without_opening_a_second_panel(self):
        from update_lock import InstallationLease
        self.stage()
        with InstallationLease(self.root, 'bot'), \
                patch('actualizador.time.monotonic', side_effect=[0, 16]), \
                patch('actualizador._show_install_error') as error, patch('actualizador.subprocess.Popen') as reopen:
            self.assertEqual(updater._install_and_open(self.root), 1)
        error.assert_called_once()
        self.assertIn('Cierra las otras ventanas', error.call_args.args[0])
        reopen.assert_not_called()
        self.assertEqual(updater.current_version(self.root), '1.3.10')

    def test_manual_recovery_of_old_version_is_not_mistaken_for_update_success(self):
        self.stage()
        updater._best_result(self.root, 'rolled_back', 'Se restauró la versión anterior.')
        with patch('actualizador.apply_pending', return_value=True), \
                patch('actualizador._show_install_error') as error, patch('actualizador.subprocess.Popen'):
            self.assertEqual(updater._install_and_open(self.root), 1)
        error.assert_called_once_with('Se restauró la versión anterior.')
        self.assertEqual(updater.current_version(self.root), '1.3.10')

    def test_unexpected_manual_install_failure_does_not_open_potentially_mixed_files(self):
        self.stage()
        with patch('actualizador.apply_pending', side_effect=RuntimeError(SECRET)), \
                patch('actualizador._show_install_error') as error, patch('actualizador.subprocess.Popen') as reopen:
            self.assertEqual(updater._install_and_open(self.root), 1)
        error.assert_called_once()
        self.assertNotIn(SECRET, error.call_args.args[0])
        reopen.assert_not_called()
        self.assert_private_unchanged()

    def test_disabled_automatic_updates_preserve_pending_package_for_explicit_install(self):
        self.stage()
        updater.set_automatic(self.root, False)
        self.assertFalse(updater.apply_pending(self.root, automatic=True))
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assertTrue(updater.apply_pending(self.root, automatic=False))
        self.assertEqual(updater.current_version(self.root), '1.4.0')
        self.assert_private_unchanged()

    def test_older_remote_version_does_not_download_or_downgrade(self):
        self.write('VERSION.txt', b'Darwin Archipelago REMAKE 1.4.1\n')
        result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'current', result)
        self.assertEqual(len(self.fetches), 1)
        self.assertEqual(updater.current_version(self.root), '1.4.1')
        self.assert_private_unchanged()

    def test_pending_package_cannot_downgrade_a_newer_installation(self):
        self.stage()
        self.write('VERSION.txt', b'Darwin Archipelago REMAKE 1.4.1\n')
        self.assertFalse(updater.apply_pending(self.root))
        self.assertEqual(updater.current_version(self.root), '1.4.1')
        self.assertEqual((self.root/'bot.py').read_bytes(), b'# old bot\n')

    def test_sha_and_download_size_must_both_match_before_staging(self):
        for field, value in (('sha256', '0'*64), ('size', len(self.package)+1)):
            with self.subTest(field=field):
                self.make_package()
                self.manifest[field] = value
                result = updater.check_and_stage(self.root)
                self.assertEqual(result['status'], 'error', result)
                self.assertFalse((self.root/'.updates/pending.json').exists())
                self.assertEqual(updater.current_version(self.root), '1.3.10')
                self.assert_private_unchanged()

    def test_cached_archive_is_reverified_before_any_install_write(self):
        self.stage()
        package = self.root/'.updates/packages'/f"{self.manifest['sha256']}.zip"
        package.write_bytes(b'tampered package')
        self.assertFalse(updater.apply_pending(self.root))
        self.assertEqual(updater.last_result(self.root)['status'], 'error')
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assertEqual((self.root/'bot.py').read_bytes(), b'# old bot\n')
        self.assert_private_unchanged()

    def test_failed_new_download_keeps_the_previous_verified_pending_update(self):
        self.stage()
        self.payload_files['VERSION.txt'] = b'Darwin Archipelago REMAKE 1.4.1\n'
        self.make_package(version='1.4.1')
        self.package = b'broken new download'
        result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'error', result)
        self.assertTrue(updater.apply_pending(self.root))
        self.assertEqual(updater.current_version(self.root), '1.4.0')
        self.assert_private_unchanged()

    def test_corrupt_download_cache_is_replaced_on_the_next_check(self):
        self.stage()
        package = self.root/'.updates/packages'/f"{self.manifest['sha256']}.zip"
        damaged = bytearray(self.package)
        damaged[-1] ^= 1
        package.write_bytes(damaged)
        self.fetches.clear()
        self.stage()
        self.assertIn(self.manifest['package'], self.fetches)
        self.assertEqual(package.read_bytes(), self.package)
        self.assertTrue(updater.apply_pending(self.root))
        self.assert_private_unchanged()

    def test_github_metadata_and_file_requests_use_their_supported_media_types(self):
        for url, media in (
            ('https://api.github.com/repos/offline/repo', 'application/vnd.github+json'),
            ('https://api.github.com/repos/offline/repo/contents/update.json?ref=main',
             'application/vnd.github.raw+json'),
        ):
            with self.subTest(url=url):
                response = unittest.mock.MagicMock()
                response.__enter__.return_value.headers = {}
                response.__enter__.return_value.read.return_value = b'{}'
                opener = unittest.mock.Mock()
                opener.open.return_value = response
                with patch('actualizador.urllib.request.build_opener', return_value=opener):
                    self.assertEqual(updater._request(url, None, 100), b'{}')
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_header('Accept'), media)

    def test_changed_requirements_and_runtime_are_reported_as_incompatible(self):
        cases = [('requirements.txt', b'new-dependency==9\n'),
                 ('Archipelago/Utils.py', b'__version__ = "0.7.0"\n')]
        for name, body in cases:
            with self.subTest(name=name):
                original = (self.root/name).read_bytes()
                self.write(name, body)
                result = updater.check_and_stage(self.root)
                self.assertEqual(result['status'], 'incompatible', result)
                self.assertEqual(updater.current_version(self.root), '1.3.10')
                self.write(name, original)
        self.assert_private_unchanged()

    def test_package_version_cannot_disagree_with_its_manifest(self):
        self.payload_files['VERSION.txt'] = b'Darwin Archipelago REMAKE 1.2.0\n'
        self.make_package()
        result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'error', result)
        self.assertFalse((self.root/'.updates/pending.json').exists())
        self.assert_private_unchanged()

    def test_unsafe_and_private_archive_paths_are_rejected(self):
        bad_paths = (
            '../outside.py', 'Darwin/../bot.py', '/Darwin/bot.py',
            'Darwin/data/stolen.py', 'Darwin/.env', 'Darwin/permisos_discord.json',
            'Darwin/Archipelago/Utils.py', 'Darwin/.venv/alter.py',
            'Darwin/bot.py:stream', 'Darwin/subdirectory/evil.py',
            'Darwin\\evil.py',
        )
        for name in bad_paths:
            with self.subTest(name=name):
                self.make_package(extra=[(name, b'unsafe')])
                result = updater.check_and_stage(self.root)
                self.assertEqual(result['status'], 'error', result)
                self.assertFalse((self.root/'.updates/pending.json').exists())
                self.assert_private_unchanged()

    def test_duplicate_and_casefold_duplicate_members_are_rejected(self):
        for name in ('Darwin/bot.py', 'Darwin/BOT.py'):
            with self.subTest(name=name):
                with warnings.catch_warnings():
                    warnings.filterwarnings('ignore', message='Duplicate name:', category=UserWarning)
                    self.make_package(extra=[(name, b'repeated')])
                result = updater.check_and_stage(self.root)
                self.assertEqual(result['status'], 'error', result)
                self.assertFalse((self.root/'.updates/pending.json').exists())
        self.assert_private_unchanged()

    def test_symlink_archive_member_cannot_replace_code(self):
        info = zipfile.ZipInfo('Darwin/config.py')
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.make_package(extra=[(info, b'../../private.txt')], omit=['config.py'])
        result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'error', result)
        self.assert_private_unchanged()

    def test_missing_package_version_or_requirements_cannot_stage(self):
        for name in ('VERSION.txt', 'requirements.txt'):
            with self.subTest(name=name):
                self.make_package(omit=[name])
                result = updater.check_and_stage(self.root)
                self.assertEqual(result['status'], 'error', result)
                self.assertFalse((self.root/'.updates/pending.json').exists())
        self.assert_private_unchanged()

    def test_linked_update_cache_is_refused_without_touching_its_target(self):
        outside = self.root.parent/'outside'
        outside.mkdir()
        try:
            (self.root/'.updates').symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'error', result)
        self.assertFalse(any(outside.iterdir()))

    def test_linked_application_target_cannot_redirect_an_install(self):
        self.stage()
        outside = self.root.parent/'outside.py'
        outside.write_bytes(b'outside program')
        target = self.root/'bot.py'
        target.unlink()
        try:
            target.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        self.assertFalse(updater.apply_pending(self.root))
        self.assertEqual(outside.read_bytes(), b'outside program')
        self.assertEqual(updater.current_version(self.root), '1.3.10')

    def test_failed_final_write_rolls_back_code_and_removes_new_files(self):
        self.payload_files['future_feature.py'] = b'# newly introduced module\n'
        self.make_package()
        self.stage()
        replace = updater._replace
        failed = False
        written = []
        def fail_once(source, target):
            nonlocal failed
            target = Path(target)
            if target.parent == self.root:
                written.append(target.name)
            if target == self.root/'VERSION.txt' and not failed:
                failed = True
                raise OSError('simulated Windows file lock')
            return replace(source, target)
        with patch('actualizador._replace', side_effect=fail_once):
            self.assertFalse(updater.apply_pending(self.root))
        self.assertIn('bot.py', written)
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assertEqual((self.root/'bot.py').read_bytes(), b'# old bot\n')
        self.assertEqual((self.root/'config.py').read_bytes(), b'# old config\n')
        self.assertFalse((self.root/'future_feature.py').exists())
        self.assertEqual(updater.last_result(self.root)['status'], 'error')
        self.assert_private_unchanged()

    def test_new_flat_python_module_can_be_added_by_a_verified_update(self):
        self.payload_files['future_feature.py'] = b'NEW_FEATURE = True\n'
        self.make_package()
        self.stage()
        self.assertTrue(updater.apply_pending(self.root))
        self.assertEqual((self.root/'future_feature.py').read_bytes(), b'NEW_FEATURE = True\n')
        self.assert_private_unchanged()

    def test_malformed_recovery_journal_blocks_starting_a_possibly_mixed_install(self):
        self.stage()
        (self.root/'.updates/journal.json').write_bytes(b'{malformed')
        with self.assertRaises(updater.UpdateRecoveryRequired):
            updater.apply_pending(self.root)
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assertEqual((self.root/'bot.py').read_bytes(), b'# old bot\n')
        self.assert_private_unchanged()

    def test_busy_recovery_does_not_let_the_launcher_open_mixed_files(self):
        from update_lock import InstallationLease
        self.stage()
        (self.root/'.updates/journal.json').write_bytes(b'{pending-transaction')
        for role in ('panel', 'bot'):
            with self.subTest(role=role), InstallationLease(self.root, role):
                with self.assertRaises(updater.UpdateRecoveryRequired):
                    updater.apply_pending(self.root)
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assert_private_unchanged()

    def test_cache_failure_with_recovery_journal_is_not_an_optional_update_error(self):
        self.stage()
        (self.root/'.updates/journal.json').write_bytes(b'{pending-transaction')
        with patch('actualizador._cache', side_effect=PermissionError('locked recovery directory')):
            with self.assertRaises(updater.UpdateRecoveryRequired):
                updater.apply_pending(self.root)

    def test_inaccessible_journal_cannot_be_treated_as_absent(self):
        original = Path.lstat
        def inaccessible(path):
            if path == self.root/'.updates/journal.json':
                raise PermissionError('cannot inspect journal')
            return original(path)
        with patch.object(Path, 'lstat', inaccessible):
            with self.assertRaises(updater.UpdateRecoveryRequired):
                updater.apply_pending(self.root)

    def test_linked_cache_cannot_bypass_recovery(self):
        outside = self.root.parent/'outside-cache'
        outside.mkdir()
        (outside/'journal.json').write_bytes(b'{pending-transaction')
        try:
            (self.root/'.updates').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('directory symlinks unavailable')
        with self.assertRaises(updater.UpdateRecoveryRequired):
            updater.apply_pending(self.root)

    def test_committed_update_remains_successful_when_pending_cleanup_is_temporarily_locked(self):
        self.stage()
        unlink = Path.unlink
        def locked_cleanup(path, *args, **kwargs):
            if path == self.root/'.updates/pending.json' and updater.current_version(self.root) == '1.4.0':
                raise PermissionError('simulated antivirus cleanup lock')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', locked_cleanup):
            self.assertTrue(updater.apply_pending(self.root))
            self.assertFalse(updater.apply_pending(self.root), 'Persistent cleanup locks must not request endless launcher restarts')
        self.assertEqual(updater.current_version(self.root), '1.4.0')
        self.assertEqual((self.root/'bot.py').read_bytes(), b'# new bot\n')
        self.assertEqual(updater.last_result(self.root)['status'], 'installed')
        updater.apply_pending(self.root)
        self.assertFalse((self.root/'.updates/journal.json').exists())
        self.assert_private_unchanged()

    def test_unwritable_optional_cache_disables_update_without_blocking_the_installed_app(self):
        with patch('actualizador._cache', side_effect=PermissionError('read-only install')):
            self.assertFalse(updater.preferences(self.root)['automatic'])
            self.assertEqual(updater.last_result(self.root), {})
            self.assertFalse(updater.apply_pending(self.root))
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assert_private_unchanged()

    def test_active_bot_lease_blocks_installation_without_touching_program(self):
        from update_lock import InstallationLease
        self.stage()
        with InstallationLease(self.root, 'bot'):
            self.assertFalse(updater.apply_pending(self.root))
        self.assertEqual(updater.last_result(self.root)['status'], 'busy')
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assertEqual((self.root/'bot.py').read_bytes(), b'# old bot\n')
        self.assert_private_unchanged()

    def test_active_panel_lease_blocks_installation_without_touching_program(self):
        from update_lock import InstallationLease
        self.stage()
        with InstallationLease(self.root, 'panel'):
            self.assertFalse(updater.apply_pending(self.root))
        self.assertEqual(updater.last_result(self.root)['status'], 'busy')
        self.assertEqual(updater.current_version(self.root), '1.3.10')

    def test_authentication_failure_does_not_store_tokens_or_prevent_the_old_app(self):
        with patch('actualizador._git_credential', side_effect=updater.AuthRequired('Conecta GitHub')), \
                patch('actualizador._fetch', side_effect=updater.AuthRequired('Repositorio privado')):
            result = updater.check_and_stage(self.root)
        self.assertEqual(result['status'], 'auth_required', result)
        self.assertEqual(updater.current_version(self.root), '1.3.10')
        self.assert_private_unchanged()

    def test_background_git_credential_lookup_cannot_open_an_interactive_prompt(self):
        self.credential_patch.stop()
        response = SimpleNamespace(returncode=0, stdout=f'username=offline-test\npassword={SECRET}\n\n', stderr='')
        with patch('actualizador.subprocess.run', return_value=response) as command:
            credential = updater._git_credential(interactive=False)
        self.assertEqual(credential['password'], SECRET)
        arguments = command.call_args.args[0]
        self.assertIn('credential.interactive=false', arguments)
        self.assertNotIn(SECRET, ' '.join(arguments))
        environment = command.call_args.kwargs['env']
        self.assertEqual(environment['GIT_TERMINAL_PROMPT'], '0')
        self.assertEqual(environment['GCM_INTERACTIVE'].casefold(), 'never')
        self.assert_private_unchanged()

    def test_failed_git_lookup_does_not_expose_credential_helper_output(self):
        self.credential_patch.stop()
        response = SimpleNamespace(returncode=1, stdout=SECRET, stderr=SECRET)
        with patch('actualizador.subprocess.run', return_value=response):
            with self.assertRaises(updater.AuthRequired) as failure:
                updater._git_credential(interactive=False)
        self.assertNotIn(SECRET, str(failure.exception))
        self.assert_private_unchanged()

    def test_invalid_manifest_cannot_change_download_host_or_choose_local_files(self):
        cases = (
            {'schema': 2}, {'version': 'not-a-version'}, {'size': True}, {'size': 10**12},
            {'package': 'https://evil.example/steal.zip'},
            {'package': '../private.zip'}, {'sha256': 'not-a-hash'},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                candidate = dict(self.manifest, **changes)
                with self.assertRaises(updater.UpdateError):
                    updater.validate_manifest(candidate)

    def test_cross_host_download_redirect_does_not_forward_the_github_token(self):
        request = urllib.request.Request(
            'https://api.github.com/repos/offline/repo/contents/update.zip',
            headers={'Authorization': 'Bearer '+SECRET},
        )
        redirected = updater._GithubRedirect().redirect_request(
            request, None, 302, 'Found', {},
            'https://raw.githubusercontent.com/offline/repo/main/update.zip',
        )
        self.assertIsNone(redirected.get_header('Authorization'))
        self.assertEqual(request.get_header('Authorization'), 'Bearer '+SECRET)

    def test_external_insecure_or_credential_bearing_redirects_are_rejected(self):
        request = urllib.request.Request('https://api.github.com/repos/offline/repo/contents/update.zip',
                                         headers={'Authorization': 'Bearer '+SECRET})
        for target in ('https://evil.example/update.zip', 'http://raw.githubusercontent.com/update.zip',
                       'https://api.github.com.evil.example/update.zip', 'https://user:secret@api.github.com/update.zip'):
            with self.subTest(target=target), self.assertRaises(updater.UpdateError):
                updater._GithubRedirect().redirect_request(request, None, 302, 'Found', {}, target)

    def test_process_crash_during_update_is_recovered_before_the_next_install(self):
        self.stage()
        program = '''
import os,sys
from pathlib import Path
import actualizador
root=Path(sys.argv[1])
replace=actualizador._replace
def crash(source,target):
    result=replace(source,target)
    if Path(target)==root/'bot.py': os._exit(31)
    return result
actualizador._replace=crash
actualizador.apply_pending(root)
raise SystemExit('Expected injected hard interruption')
'''
        child = subprocess.Popen([sys.executable, '-c', program, str(self.root)], cwd=SOURCE,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            self.assertEqual(child.wait(timeout=8), 31, child.stdout.read().decode())
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()
        self.assertTrue((self.root/'.updates/journal.json').exists())
        updater.apply_pending(self.root)
        pair = updater.current_version(self.root), (self.root/'bot.py').read_bytes()
        self.assertIn(pair, (('1.3.10', b'# old bot\n'), ('1.4.0', b'# new bot\n')))
        self.assertFalse((self.root/'.updates/journal.json').exists())
        self.assert_private_unchanged()


if __name__ == '__main__':
    unittest.main()

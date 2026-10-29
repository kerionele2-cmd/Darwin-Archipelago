"""Real OS leases and startup ordering, with no network or Discord login."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
import errno
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import bot_supervisor
import iniciar_darwin as startup
import update_lock
from update_lock import InstallationBusy, InstallationLease


ROOT = Path(__file__).resolve().parents[1]


class LegacyBotLeaseTests(unittest.TestCase):
    """Exercise the real bot entry point without importing Discord or logging in."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='darwin-legacy-lease-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ('bot.py', 'update_lock.py'):
            shutil.copyfile(ROOT / name, self.root / name)

    def launch(self, *, managed=False, import_only=False, deny_journal=False):
        # Stop at the first third-party import. This checks that the actual
        # entry point takes its lease before any bot dependencies can load.
        program = '''
import atexit, builtins, os, runpy, sys
from pathlib import Path
from update_lock import InstallationBusy, InstallationLease
root = Path(sys.argv[1])
if sys.argv[3] == 'deny-journal':
    original_lstat = Path.lstat
    def guarded_lstat(path, *args, **kwargs):
        if path.name == 'journal.json':
            raise PermissionError('offline journal access denial')
        return original_lstat(path, *args, **kwargs)
    Path.lstat = guarded_lstat
original_import = builtins.__import__
def protected():
    try:
        with InstallationLease(root, 'bot'):
            return False
    except InstallationBusy:
        return True
def import_hook(name, *args, **kwargs):
    if name == 'discord':
        print('IMPORT_LOCKED=' + str(protected()), flush=True)
        # A bot shutdown handler registered after entry must run before release.
        atexit.register(lambda: print('EXIT_LOCKED=' + str(protected()), flush=True))
        raise SystemExit(0)
    return original_import(name, *args, **kwargs)
builtins.__import__ = import_hook
runpy.run_path(str(root / 'bot.py'), run_name=sys.argv[2])
'''
        environment = dict(os.environ)
        environment.pop('DARWIN_MANAGED_INSTANCE_ID', None)
        if managed:
            environment['DARWIN_MANAGED_INSTANCE_ID'] = 'offline-supervisor-fixture'
        return subprocess.run(
            [sys.executable, '-c', program, str(self.root),
             'offline_import' if import_only else '__main__',
             'deny-journal' if deny_journal else 'normal'],
            cwd=self.root, env=environment, capture_output=True, text=True, timeout=10,
        )

    def test_direct_bot_protected_before_dependencies_and_through_shutdown(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['IMPORT_LOCKED=True', 'EXIT_LOCKED=True'])
        with InstallationLease(self.root, 'bot'):
            pass

    def test_direct_bot_busy_installation_never_imports_dependencies(self):
        with InstallationLease(self.root, 'bot'):
            result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('IMPORT_LOCKED=', result.stdout)
        self.assertIn('InstallationBusy', result.stderr)

    def test_managed_worker_uses_supervisor_lease(self):
        with InstallationLease(self.root, 'bot'):
            result = self.launch(managed=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['IMPORT_LOCKED=True', 'EXIT_LOCKED=True'])

    def test_module_import_does_not_hold_a_process_lease(self):
        result = self.launch(import_only=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['IMPORT_LOCKED=False', 'EXIT_LOCKED=False'])

    def test_direct_bot_rejects_recovery_journal_before_loading_dependencies(self):
        journal = self.root / '.updates/journal.json'
        journal.parent.mkdir()
        journal.write_bytes(b'not even a complete journal')
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('IMPORT_LOCKED=', result.stdout)
        self.assertIn('INICIAR.bat', result.stderr)
        self.assertEqual(journal.read_bytes(), b'not even a complete journal')
        with InstallationLease(self.root, 'bot'):
            pass

    def test_direct_bot_rejects_dangling_recovery_journal(self):
        journal = self.root / '.updates/journal.json'
        journal.parent.mkdir()
        try:
            journal.symlink_to(self.root / 'missing-journal')
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('IMPORT_LOCKED=', result.stdout)
        self.assertIn('INICIAR.bat', result.stderr)
        self.assertTrue(journal.is_symlink())

    def test_direct_bot_cannot_ignore_an_inaccessible_recovery_journal(self):
        result = self.launch(deny_journal=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('IMPORT_LOCKED=', result.stdout)
        self.assertIn('INICIAR.bat', result.stderr)

    def test_supervisor_checks_recovery_before_importing_worker_dependencies(self):
        # Deliberately omit process_lifetime.py: a half-updated dependency must
        # not import before the supervisor reports the required recovery.
        shutil.copyfile(ROOT / 'bot_supervisor.py', self.root / 'bot_supervisor.py')
        journal = self.root / '.updates/journal.json'
        journal.parent.mkdir()
        journal.write_bytes(b'interrupted update')
        result = subprocess.run(
            [sys.executable, str(self.root / 'bot_supervisor.py'), '--root', str(self.root)],
            cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn('INICIAR.bat', result.stdout)
        self.assertNotIn('ModuleNotFoundError', result.stderr)


class InstallationLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='darwin-update-lease-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_same_role_is_exclusive_and_both_roles_can_coexist(self):
        with InstallationLease(self.root, 'panel') as panel:
            self.assertFalse(os.get_inheritable(panel._descriptor))
            with self.assertRaises(InstallationBusy):
                with InstallationLease(self.root, 'panel'):
                    self.fail('A second panel acquired the same install')
            with InstallationLease(self.root, 'bot'):
                with self.assertRaises(InstallationBusy):
                    with InstallationLease(self.root, 'bot'):
                        self.fail('A second bot acquired the same install')
        with InstallationLease(self.root, 'panel'), InstallationLease(self.root, 'bot'):
            pass

    def test_partial_two_role_acquisition_releases_panel_when_bot_is_busy(self):
        with InstallationLease(self.root, 'bot'):
            with self.assertRaises(InstallationBusy):
                with ExitStack() as leases:
                    leases.enter_context(InstallationLease(self.root, 'panel'))
                    leases.enter_context(InstallationLease(self.root, 'bot'))
            with InstallationLease(self.root, 'panel'):
                pass

    def test_crashed_owner_releases_real_operating_system_lock(self):
        program = (
            'import sys,time;from pathlib import Path;from update_lock import InstallationLease;'
            'lease=InstallationLease(Path(sys.argv[1]),"bot");lease.__enter__();'
            'print("LEASE_READY",flush=True);time.sleep(60)'
        )
        child = subprocess.Popen([sys.executable, '-u', '-c', program, str(self.root)], cwd=ROOT,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            self.assertEqual(child.stdout.readline(), b'LEASE_READY\n')
            with self.assertRaises(InstallationBusy):
                with InstallationLease(self.root, 'bot'):
                    self.fail('A live process lost its lease')
            child.kill()
            child.wait(timeout=5)
            with InstallationLease(self.root, 'bot'):
                pass
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stdout.close()

    def test_child_does_not_keep_a_parent_lease_alive(self):
        child = None
        try:
            with InstallationLease(self.root, 'bot'):
                child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'], close_fds=False)
            self.assertIsNone(child.poll())
            with InstallationLease(self.root, 'bot'):
                pass
        finally:
            if child is not None:
                child.kill()
                child.wait(timeout=5)

    def test_exception_releases_lease_without_touching_settings_or_sessions(self):
        settings = self.root / '.env'
        state = self.root / 'data/sessions/123-456/state.json'
        settings.write_bytes(b'DISCORD_TOKEN=offline-fixture\n')
        state.parent.mkdir(parents=True)
        state.write_bytes(b'{"event":{"name":"kept"}}')
        with self.assertRaisesRegex(ValueError, 'offline fixture'):
            with InstallationLease(self.root, 'bot'):
                raise ValueError('offline fixture')
        with InstallationLease(self.root, 'bot'):
            pass
        self.assertEqual(settings.read_bytes(), b'DISCORD_TOKEN=offline-fixture\n')
        self.assertEqual(state.read_bytes(), b'{"event":{"name":"kept"}}')
        self.assertEqual((self.root / '.updates/bot.lock').stat().st_size, 1)

    def test_linked_directory_or_file_is_rejected_without_modifying_target(self):
        outside = self.root / 'outside'
        outside.mkdir()
        target = outside / 'bot.lock'
        target.write_bytes(b'PRIVATE_UNCHANGED')
        directory = self.root / '.updates'
        try:
            directory.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        with self.assertRaises(RuntimeError):
            with InstallationLease(self.root, 'bot'):
                pass
        directory.unlink()
        directory.mkdir()
        (directory / 'bot.lock').symlink_to(target)
        with self.assertRaises(RuntimeError):
            with InstallationLease(self.root, 'bot'):
                pass
        self.assertEqual(target.read_bytes(), b'PRIVATE_UNCHANGED')

    def test_hardlinked_lock_is_rejected_without_modifying_target(self):
        outside = self.root / 'outside'
        outside.write_bytes(b'PRIVATE_UNCHANGED')
        directory = self.root / '.updates'
        directory.mkdir()
        try:
            os.link(outside, directory / 'bot.lock')
        except (OSError, NotImplementedError):
            self.skipTest('hardlinks unavailable')
        with self.assertRaises(RuntimeError):
            with InstallationLease(self.root, 'bot'):
                pass
        self.assertEqual(outside.read_bytes(), b'PRIVATE_UNCHANGED')

    def test_invalid_kind_cannot_select_an_arbitrary_path(self):
        for kind in ('../private', '', 'updater', 'bot/extra'):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                InstallationLease(self.root, kind)
        self.assertFalse((self.root / '.updates').exists())

    def test_windows_backend_locks_exactly_one_byte_nonblocking(self):
        locking = Mock()
        api = SimpleNamespace(locking=locking, LK_NBLCK=2, LK_UNLCK=0)
        with patch.object(update_lock, '_WINDOWS', True), patch.dict(sys.modules, {'msvcrt': api}):
            with InstallationLease(self.root, 'bot') as lease:
                descriptor = lease._descriptor
                self.assertFalse(os.get_inheritable(descriptor))
                locking.assert_called_once_with(descriptor, 2, 1)
            self.assertEqual(locking.call_args.args, (descriptor, 0, 1))


class LifecycleLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='darwin-lease-flow-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def assert_locked(self, kind):
        with self.assertRaises(InstallationBusy):
            with InstallationLease(self.root, kind):
                self.fail(f'{kind} lease was not held')

    def updater(self, *, result=False, error=None):
        class RecoveryRequired(RuntimeError):
            pass
        return SimpleNamespace(
            UpdateRecoveryRequired=RecoveryRequired,
            apply_pending=Mock(return_value=result, side_effect=error),
        )

    def test_supervisor_lease_covers_entire_worker_and_releases_after_failure(self):
        def worker(*args):
            self.assert_locked('bot')
            raise ValueError('worker stopped')
        with patch.object(bot_supervisor, '_supervise', side_effect=worker):
            with self.assertRaisesRegex(ValueError, 'worker stopped'):
                bot_supervisor.supervise(self.root)
        with InstallationLease(self.root, 'bot'):
            pass

    def test_busy_supervisor_never_reaches_child_creation(self):
        with InstallationLease(self.root, 'bot'), patch.object(bot_supervisor, '_supervise') as worker:
            with self.assertRaises(InstallationBusy):
                bot_supervisor.supervise(self.root)
        worker.assert_not_called()

    def test_supervisor_rejects_interrupted_update_before_worker_creation(self):
        journal = self.root / '.updates/journal.json'
        journal.parent.mkdir()
        journal.write_bytes(b'incomplete journal')
        with patch.object(bot_supervisor, '_supervise') as worker:
            with self.assertRaisesRegex(RuntimeError, 'INICIAR.bat'):
                bot_supervisor.supervise(self.root)
        worker.assert_not_called()
        with InstallationLease(self.root, 'bot'):
            pass

    def test_supervisor_cannot_ignore_an_inaccessible_recovery_journal(self):
        original = Path.lstat
        def check(path, *args, **kwargs):
            if path.name == 'journal.json':
                raise PermissionError('offline journal access denial')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'lstat', check), patch.object(bot_supervisor, '_supervise') as worker:
            with self.assertRaisesRegex(RuntimeError, 'INICIAR.bat'):
                bot_supervisor.supervise(self.root)
        worker.assert_not_called()

    def test_panel_lease_precedes_bootstrap_configuration_and_window(self):
        def check(*args):
            self.assert_locked('panel')
            return True
        app = SimpleNamespace(run=Mock(side_effect=check))
        panel_module = SimpleNamespace(App=Mock(return_value=app))
        updater = self.updater()
        def recovery(*args, **kwargs):
            # Recovery must run before the panel lease, so it can acquire both
            # leases itself without being blocked by this newly opening panel.
            with InstallationLease(self.root, 'panel'), InstallationLease(self.root, 'bot'):
                pass
            return False
        updater.apply_pending.side_effect = recovery
        with patch.object(startup, 'ROOT', self.root), \
                patch.object(startup, 'preparar_entorno', side_effect=check), \
                patch.object(startup, 'configurar', side_effect=check), \
                patch.dict(sys.modules, {'darwin_panel': panel_module, 'actualizador': updater}):
            self.assertEqual(startup.main(['--panel']), 0)
        updater.apply_pending.assert_called_once_with(self.root, automatic=True)
        with InstallationLease(self.root, 'panel'):
            pass

    def test_helper_modes_never_apply_pending_updates(self):
        updater = self.updater()
        for arguments in (['--check'], ['--preparar'], ['--importar', '/old']):
            with self.subTest(arguments=arguments), patch.object(startup, 'ROOT', self.root), \
                    patch.object(startup, 'entorno_disponible', return_value=True), \
                    patch.object(startup, 'preparar_entorno'), \
                    patch.object(startup, 'importar_instalacion', return_value={}), \
                    patch.dict(sys.modules, {'actualizador': updater}), redirect_stdout(io.StringIO()):
                self.assertEqual(startup.main(arguments), 0)
        updater.apply_pending.assert_not_called()

    def test_pending_update_reexecutes_before_bootstrap_or_window_launch(self):
        updater = self.updater(result=True)
        with patch.object(startup, 'ROOT', self.root), \
                patch.dict(sys.modules, {'actualizador': updater}), \
                patch.object(startup.os, 'execv', side_effect=SystemExit(17)) as replace, \
                patch.object(startup, 'preparar_entorno') as setup, \
                patch.object(startup.subprocess, 'Popen') as launch:
            with self.assertRaises(SystemExit) as outcome:
                startup.main([])
        self.assertEqual(outcome.exception.code, 17)
        updater.apply_pending.assert_called_once_with(self.root, automatic=True)
        replace.assert_called_once_with(sys.executable, [sys.executable, str(self.root / 'iniciar_darwin.py')])
        setup.assert_not_called()
        launch.assert_not_called()

    def test_direct_panel_update_reexecutes_before_acquiring_panel_lease(self):
        updater = self.updater(result=True)
        with patch.object(startup, 'ROOT', self.root), \
                patch.dict(sys.modules, {'actualizador': updater}), \
                patch.object(startup.os, 'execv', side_effect=SystemExit(17)) as replace, \
                patch.object(startup, '_run_panel') as panel:
            with self.assertRaises(SystemExit):
                startup.main(['--panel'])
        updater.apply_pending.assert_called_once_with(self.root, automatic=True)
        replace.assert_called_once_with(sys.executable, [sys.executable, str(self.root / 'iniciar_darwin.py'), '--panel'])
        panel.assert_not_called()

    def test_unimportable_updater_with_recovery_journal_blocks_all_normal_starts(self):
        journal = self.root / '.updates/journal.json'
        journal.parent.mkdir()
        # Missing the imported names reproduces a half-installed updater that
        # cannot import its newly required helper module yet.
        broken_updater = SimpleNamespace()
        for arguments in ([], ['--panel']):
            for linked in (False, True):
                with self.subTest(arguments=arguments, linked=linked):
                    if linked:
                        try:
                            journal.symlink_to(self.root / 'missing-journal')
                        except (OSError, NotImplementedError):
                            continue
                    else:
                        journal.write_bytes(b'{"recovery":"required"}')
                    try:
                        with patch.object(startup, 'ROOT', self.root), \
                                patch.dict(sys.modules, {'actualizador': broken_updater}), \
                                patch.object(startup, 'preparar_entorno') as setup, \
                                patch.object(startup, '_run_panel') as panel, \
                                patch.object(startup.subprocess, 'Popen') as launch:
                            with self.assertRaisesRegex(RuntimeError, 'interrumpida'):
                                startup.main(arguments)
                        setup.assert_not_called()
                        panel.assert_not_called()
                        launch.assert_not_called()
                    finally:
                        journal.unlink(missing_ok=True)

    def test_unimportable_updater_without_journal_can_open_installed_copy(self):
        with patch.object(startup, 'ROOT', self.root), \
                patch.dict(sys.modules, {'actualizador': SimpleNamespace()}), \
                patch.object(startup, '_run_panel', return_value=0) as panel, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(startup.main(['--panel']), 0)
        panel.assert_called_once()

    def test_unexpected_apply_error_with_journal_does_not_open_installed_code(self):
        journal = self.root / '.updates/journal.json'
        journal.parent.mkdir()
        journal.write_text('{"recovery":"required"}')
        for error in (ImportError('missing new updater helper'), RuntimeError('unexpected updater failure')):
            with self.subTest(error=error):
                updater = self.updater(error=error)
                with patch.object(startup, 'ROOT', self.root), \
                        patch.dict(sys.modules, {'actualizador': updater}), \
                        patch.object(startup, 'preparar_entorno') as setup, \
                        patch.object(startup, '_run_panel') as panel:
                    with self.assertRaisesRegex(RuntimeError, 'interrumpida'):
                        startup.main(['--panel'])
                setup.assert_not_called()
                panel.assert_not_called()

    def test_inaccessible_recovery_path_is_not_treated_as_no_journal(self):
        updater = self.updater(error=RuntimeError('unexpected updater failure'))
        with patch.object(startup, 'ROOT', self.root), \
                patch.dict(sys.modules, {'actualizador': updater}), \
                patch.object(Path, 'lstat', side_effect=PermissionError('offline access denial')), \
                patch.object(startup, '_run_panel') as panel:
            with self.assertRaisesRegex(RuntimeError, 'recuperación'):
                startup.main(['--panel'])
        panel.assert_not_called()

    def test_ordinary_update_failure_still_opens_installed_panel(self):
        updater = self.updater(error=OSError('offline fixture'))
        with patch.object(startup, 'ROOT', self.root), \
                patch.dict(sys.modules, {'actualizador': updater}), \
                patch.object(startup, 'preparar_entorno') as setup, \
                patch.object(startup.subprocess, 'Popen') as launch, redirect_stdout(io.StringIO()):
            self.assertEqual(startup.main([]), 0)
        setup.assert_called_once_with(self.root)
        self.assertEqual(launch.call_args.args[0][-1], '--panel')

    def test_incomplete_recovery_must_not_open_mixed_program_files(self):
        updater = self.updater()
        updater.apply_pending.side_effect = updater.UpdateRecoveryRequired('recovery required')
        with patch.object(startup, 'ROOT', self.root), \
                patch.dict(sys.modules, {'actualizador': updater}), \
                patch.object(startup, 'preparar_entorno') as setup, \
                patch.object(startup.subprocess, 'Popen') as launch:
            with self.assertRaises(updater.UpdateRecoveryRequired):
                startup.main([])
        setup.assert_not_called()
        launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()

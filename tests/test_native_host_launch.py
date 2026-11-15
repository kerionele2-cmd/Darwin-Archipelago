"""Desktop rebasing keeps the installation lease and safe Python fallback."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bot_runner import BotRunner
import iniciar_darwin as launcher
from update_lock import InstallationLease


class NativeHostLaunchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='darwin-native-launch-')
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name).resolve()

    def test_failed_native_bot_launch_uses_the_original_environment_and_reports_it(self):
        (self.project / '.env').write_text('DATA_DIR=./data\n')
        native = self.project / '.venv' / '.darwin-host-fixture' / 'DarwinArchipelago.exe'
        fake = SimpleNamespace(stdout=iter(()), poll=lambda: None)
        with patch.dict(os.environ, {}, clear=True):
            runner = BotRunner(self.project)
            with patch.object(runner, 'check_ready'), patch('bot_runner.desktop_python', return_value=native), \
                    patch('bot_runner.subprocess.Popen', side_effect=[OSError('blocked fixture'), fake]) as spawn, \
                    patch('bot_runner.threading.Thread'):
                runner.start()
            self.assertEqual(Path(spawn.call_args_list[0].args[0][0]), native)
            self.assertEqual(Path(spawn.call_args_list[1].args[0][0]), runner._plain_python_path())
            self.assertEqual(spawn.call_args_list[1].kwargs['env']['DARWIN_PLAIN_HOST'], '1')
            self.assertEqual(runner.data_dir, self.project / 'data')
            self.assertTrue(any('se usa el intérprete habitual' in line for line in runner.tick()))

    def test_failed_native_panel_launch_can_open_the_existing_panel(self):
        native = self.project / 'DarwinArchipelago.exe'
        with patch.object(launcher, 'ROOT', self.project), \
                patch('iniciar_darwin.subprocess.Popen', side_effect=[OSError('blocked fixture'), Mock()]) as spawn:
            launcher._launch_panel(native, native=True)
        self.assertEqual(Path(spawn.call_args_list[0].args[0][0]), native)
        self.assertNotEqual(Path(spawn.call_args_list[1].args[0][0]), native)
        self.assertEqual(spawn.call_args_list[1].kwargs['env']['DARWIN_PLAIN_HOST'], '1')
        self.assertEqual(spawn.call_args_list[1].args[0][-1], '--panel')

    def test_replacement_panel_is_launched_after_releasing_the_old_lease(self):
        native = self.project / 'DarwinArchipelago.exe'
        def launch(path, *, native):
            with InstallationLease(self.project, 'panel'):
                pass
        with patch.object(launcher, 'ROOT', self.project), \
                patch.object(launcher, 'preparar_entorno'), \
                patch.object(launcher, 'configurar') as configure, \
                patch('windows_host.desktop_python', return_value=native), \
                patch.object(launcher, '_launch_panel', side_effect=launch) as spawn:
            self.assertEqual(launcher._run_panel(), 0)
        configure.assert_not_called()
        spawn.assert_called_once_with(native, native=True)

    def test_a_panel_already_using_the_native_host_is_not_relaunched(self):
        native = self.project / 'DarwinArchipelago.exe'
        with patch.object(launcher, 'ROOT', self.project), \
                patch.object(launcher, 'preparar_entorno'), \
                patch.object(launcher, 'configurar', return_value=False) as configure, \
                patch('windows_host.desktop_python', return_value=native), \
                patch('iniciar_darwin.sys.executable', str(native)), \
                patch.object(launcher, '_launch_panel') as spawn:
            self.assertEqual(launcher._run_panel(), 0)
        configure.assert_called_once_with(self.project)
        spawn.assert_not_called()

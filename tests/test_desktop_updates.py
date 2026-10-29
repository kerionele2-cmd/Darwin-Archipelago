"""Updates never stop a live game or start the bot after replacing files."""
from pathlib import Path
from types import SimpleNamespace
import subprocess
import unittest
from unittest.mock import Mock, patch

from darwin_panel import App, ROOT
from update_tab import UpdatesTab


class DesktopUpdateTests(unittest.TestCase):
    def app(self, *, running=False):
        app = App.__new__(App)
        app.runner = SimpleNamespace(running=running, python_path=lambda: Path('/offline/python'), start=Mock())
        app.stopping = False
        app._pending_action = None
        app._configuring = False
        app._closing = False
        app._update_restarting = False
        app.root = Mock()
        app.updates = SimpleNamespace(closed=False)
        return app

    def test_install_does_not_stop_or_close_a_running_bot(self):
        app = self.app(running=True)
        with patch('darwin_panel.subprocess.Popen') as spawn:
            app.install_update()
        spawn.assert_not_called()
        app.root.destroy.assert_not_called()
        self.assertFalse(app._update_restarting)

    def test_pending_session_action_and_configuration_block_install(self):
        for name, value in (('_pending_action', {'request_id': 'offline'}), ('_configuring', True),
                            ('stopping', True), ('_closing', True), ('_update_restarting', True)):
            with self.subTest(name=name):
                app = self.app()
                setattr(app, name, value)
                with patch('darwin_panel.subprocess.Popen') as spawn:
                    app.install_update()
                spawn.assert_not_called()
                app.root.destroy.assert_not_called()

    def test_stopped_install_starts_only_installer_then_closes_the_panel(self):
        app = self.app()
        with patch('darwin_panel.subprocess.Popen') as spawn:
            app.install_update()
        command = spawn.call_args.args[0]
        self.assertEqual(command, [str(app.runner.python_path()), str(ROOT/'actualizador.py'),
                                   '--install-and-open', '--root', str(ROOT)])
        self.assertEqual(spawn.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertTrue(app._update_restarting)
        self.assertTrue(app.updates.closed)
        app.root.destroy.assert_called_once()
        app.runner.start.assert_not_called()

    def test_failed_installer_spawn_preserves_open_panel_and_allows_retry(self):
        app = self.app()
        with patch('darwin_panel.subprocess.Popen', side_effect=OSError('offline fixture')), \
                patch('darwin_panel.messagebox.showerror') as error:
            app.install_update()
        self.assertFalse(app._update_restarting)
        self.assertFalse(app._closing)
        app.root.destroy.assert_not_called()
        error.assert_called_once()

    def test_queued_start_cannot_race_the_update_restart(self):
        app = self.app()
        app._update_restarting = True
        app.turn_on()
        app.runner.start.assert_not_called()

    def test_update_control_checks_bot_state_before_requesting_install(self):
        tab = UpdatesTab.__new__(UpdatesTab)
        tab.closed, tab.busy, tab.pending = False, False, True
        tab.can_install, tab.install = Mock(return_value=False), Mock()
        tab.status = Mock()
        tab.install_now()
        tab.install.assert_not_called()
        tab.can_install.return_value = True
        tab.install_now()
        tab.install.assert_called_once()


if __name__ == '__main__':
    unittest.main()

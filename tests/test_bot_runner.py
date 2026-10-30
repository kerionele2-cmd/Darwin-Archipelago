"""Process-control tests: no real bot, credentials, or Discord connection."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bot_runner import BotRunner, read_env


class RunnerConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-runner-")
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "new-bot"
        self.project.mkdir()
        self.env_patch = patch.dict(os.environ, {}, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def write_env(self, text):
        (self.project / ".env").write_text(text, encoding="utf-8")

    def test_default_and_relative_data_dirs_are_anchored_to_the_bot(self):
        runner = BotRunner(self.project)
        self.assertEqual(runner.data_dir, self.project / "data")
        self.write_env("DATA_DIR=../old-bot/data\n")
        runner = BotRunner(self.project)
        self.assertEqual(runner.data_dir, self.project.parent / "old-bot" / "data")
        self.assertEqual(runner.stop_file, runner.data_dir / "stop.request")

    def test_absolute_dotenv_path_is_used(self):
        old_data = self.project.parent / "old bot" / "data"
        self.write_env(f"DATA_DIR='{old_data}'\n")
        self.assertEqual(BotRunner(self.project).data_dir, old_data)

    def test_process_environment_wins_over_dotenv(self):
        self.write_env("DATA_DIR=from-file\nOPERATOR_NAME=from-file\n")
        os.environ.update(DATA_DIR="from-process", OPERATOR_NAME="process-operator")
        runner = BotRunner(self.project)
        self.assertEqual(runner.data_dir, self.project / "from-process")
        self.assertEqual(runner.environment["OPERATOR_NAME"], "process-operator")

    def test_dotenv_export_comments_and_interpolation_match_bot_precedence(self):
        self.write_env('DATA_ROOT=from-file\nexport DATA_DIR="${DATA_ROOT}/data" # local\n')
        os.environ["DATA_ROOT"] = "from-process"
        self.assertEqual(read_env(self.project / ".env")["DATA_DIR"], "from-process/data")
        self.assertEqual(BotRunner(self.project).data_dir, self.project / "from-process" / "data")

    def test_explicit_empty_data_dir_matches_config_project_root(self):
        self.write_env("DATA_DIR=\n")
        self.assertEqual(BotRunner(self.project).data_dir, self.project)

    def test_disabled_dotenv_is_not_loaded(self):
        self.write_env("DATA_DIR=ignored\n")
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        self.assertEqual(BotRunner(self.project).data_dir, self.project / "data")

    def test_explicit_data_dir_is_relative_to_the_project(self):
        self.write_env("DATA_DIR=ignored\n")
        self.assertEqual(BotRunner(self.project, Path("chosen")).data_dir, self.project / "chosen")

    def test_start_refreshes_configuration_and_passes_the_exact_stop_directory(self):
        self.write_env("DATA_DIR=initial\n")
        runner = BotRunner(self.project)
        self.write_env("DATA_DIR=../previous/data\n")
        fake_proc = SimpleNamespace(stdout=iter(()), poll=lambda: None)
        with patch.object(runner, "check_ready"), \
                patch("bot_runner.subprocess.Popen", return_value=fake_proc) as launch, \
                patch("bot_runner.threading.Thread"):
            runner.start()
        expected = self.project.parent / "previous" / "data"
        self.assertEqual(runner.data_dir, expected)
        self.assertEqual(launch.call_args.kwargs["env"]["DATA_DIR"], str(expected))
        self.assertEqual(Path(launch.call_args.kwargs["cwd"]), self.project)
        self.assertEqual(launch.call_args.args[0][-1], 'bot_supervisor.py')
        self.assertEqual(launch.call_args.kwargs['stdin'], subprocess.PIPE)
        self.assertEqual(launch.call_args.kwargs['env']['DARWIN_MANAGED_INSTANCE_ID'], runner.instance_id)
        # Edits made while the bot is running must not redirect its stop request.
        self.write_env("DATA_DIR=unrelated\n")
        self.assertEqual(runner.stop_file, expected / "stop.request")

    def test_stress_runner_uses_a_private_stop_directory_and_strips_discord_access(self):
        self.write_env('DISCORD_TOKEN=private-token\nDISCORD_GUILD_ID=123\nARCHIPELAGO_LOBBY_CHANNEL_ID=456\n')
        run = self.project/'data/stress-tests/test'
        run.mkdir(parents=True)
        runner = BotRunner(self.project, run, program='stress')
        fake_proc = SimpleNamespace(stdout=iter(()), poll=lambda: None)
        with patch.object(runner, 'check_ready'), patch('bot_runner.subprocess.Popen', return_value=fake_proc) as launch, \
                patch('bot_runner.threading.Thread'):
            runner.start()
        env = launch.call_args.kwargs['env']
        self.assertEqual(env['DATA_DIR'], str(run))
        self.assertNotEqual(env['DISCORD_TOKEN'], 'private-token')
        self.assertEqual(env['DISCORD_GUILD_ID'], '')
        self.assertEqual(env['ARCHIPELAGO_LOBBY_CHANNEL_ID'], '')
        self.assertEqual(env['ARCHIPELAGO_AUTO_HOST'], '0')
        self.assertEqual(launch.call_args.args[0][-2:], ['--program', 'stress'])
        self.assertEqual(runner.stop_file, run/'stop.request')
        with self.assertRaises(ValueError):
            BotRunner(self.project, program='stress')


class RunnerStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-stop-")
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        self.env_patch = patch.dict(os.environ, {}, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_stop_request_reaches_the_same_external_data_dir_and_child_exits(self):
        old_data = self.project / "previous-installation" / "data"
        (self.project / ".env").write_text(f"DATA_DIR='{old_data}'\n")
        runner = BotRunner(self.project)
        child = subprocess.Popen([
            sys.executable, "-c",
            "import pathlib,sys,time; flag=pathlib.Path(sys.argv[1]); "
            "\nwhile not flag.exists(): time.sleep(0.01)\n",
            str(old_data / "stop.request"),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        runner.proc = child
        runner.state = "on"
        try:
            with patch.object(runner, "_kill_tree", side_effect=AssertionError("clean stop must suffice")):
                self.assertTrue(runner.stop(grace_seconds=3))
            self.assertEqual(child.returncode, 0)
            self.assertEqual(runner.state, "off")
            self.assertFalse(runner.stop_file.exists())
            self.assertFalse((self.project / "data").exists())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_runner_without_its_own_child_does_not_signal_or_kill_anything(self):
        runner = BotRunner(self.project)
        runner.data_dir.mkdir()
        runner.stop_file.write_text("belongs to a different controller")
        with patch.object(runner, "_kill_tree") as kill:
            self.assertTrue(runner.stop())
        kill.assert_not_called()
        self.assertEqual(runner.stop_file.read_text(), "belongs to a different controller")

    def test_failed_stop_keeps_the_process_marked_on(self):
        runner = BotRunner(self.project)
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired("isolated-test-child", 0)
        runner.proc = child
        runner.state = "on"
        with patch.object(runner, "_kill_tree") as kill:
            self.assertFalse(runner.stop(grace_seconds=0))
        kill.assert_called_once_with(child)
        self.assertEqual(runner.state, "on")
        self.assertTrue(runner.running)
        self.assertFalse(runner.stop_file.exists())


class PanelStopReportingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Importing tkinter does not create a window or require a display.
        try:
            from darwin_panel import App
        except (ImportError, SystemExit):
            raise unittest.SkipTest("desktop panel requires the optional tkinter module")
        cls.App = App

    def make_app(self, stopped):
        app = self.App.__new__(self.App)
        app.runner = SimpleNamespace(stop=Mock(return_value=stopped))
        app.root = Mock()
        app.root.after.side_effect = lambda _, callback: callback()
        app._announce_off = Mock(return_value="panel marked off")
        app.write = Mock()
        app.render = Mock()
        app.stopping = True
        return app

    def test_failed_stop_does_not_announce_or_report_that_bot_is_off(self):
        app = self.make_app(False)
        app._stop_worker()
        app._announce_off.assert_not_called()
        self.assertIn("No pude apagar Darwin", app.write.call_args.args[0])
        self.assertNotIn("Darwin apagado", app.write.call_args.args[0])
        self.assertFalse(app.stopping)

    def test_successful_stop_announces_after_process_has_stopped(self):
        app = self.make_app(True)
        app._stop_worker()
        app._announce_off.assert_called_once()
        self.assertIn("Darwin apagado", app.write.call_args.args[0])
        self.assertFalse(app.stopping)

    def test_close_does_not_hide_window_if_child_cannot_stop(self):
        app = self.make_app(False)
        app.runner.running = True
        app.badge = Mock()
        with patch("darwin_panel.messagebox.askyesno", return_value=True), \
                patch("darwin_panel.messagebox.showerror") as warning:
            app.on_close()
        app._announce_off.assert_not_called()
        app.root.destroy.assert_not_called()
        warning.assert_called_once()

    def test_closing_window_stops_bot_without_a_confirmation_prompt(self):
        app = self.make_app(True)
        app.runner.running = True
        app.badge = Mock()
        with patch('darwin_panel.messagebox.askyesno') as confirmation:
            app.on_close()
        app.runner.stop.assert_called_once()
        app._announce_off.assert_called_once()
        app.root.destroy.assert_called_once()
        confirmation.assert_not_called()

    def test_mainloop_exception_still_stops_owned_bot_before_returning(self):
        app = self.make_app(True)
        app.runner.running = True
        app.root.mainloop.side_effect = RuntimeError('offline GUI failure')
        with self.assertRaisesRegex(RuntimeError, 'offline GUI failure'):
            app.run()
        app.runner.stop.assert_called_once()
        app._announce_off.assert_called_once()

    def test_destroying_window_outside_close_handler_still_stops_bot(self):
        app = self.make_app(True)
        app.runner.running = True
        app.run()
        app.runner.stop.assert_called_once()
        app._announce_off.assert_called_once()


if __name__ == "__main__":
    unittest.main()

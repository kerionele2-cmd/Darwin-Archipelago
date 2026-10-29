"""Desktop session controls with synthetic snapshots and no live bot or Tk root."""
from __future__ import annotations

from pathlib import Path
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from session_overview import SessionFile, SessionOverview
from tests.test_session_overview import FakeTree


class PanelActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from darwin_panel import App
        except (ImportError, SystemExit):
            raise unittest.SkipTest("panel requires tkinter")
        cls.App = App

    def setUp(self):
        self.app = app = self.App.__new__(self.App)
        app.runner = SimpleNamespace(data_dir=Path("/synthetic-data"), running=True, state="on")
        app.stopping = False
        app._configuring = False
        app._pending_action = None
        app._action_updates = queue.Queue()
        app._action_worker_running = False
        app._next_action_poll = 0.0
        app._next_session_refresh = 0.0
        app.sessions_tree, app.files_tree = FakeTree(), FakeTree()
        app.btn_remove_file, app.btn_remove_session = Mock(), Mock()
        app.btn_reset_session = Mock()
        app.action_status, app.write = Mock(), Mock()
        app._request_sessions_refresh = Mock()
        self.file = SessionFile("YAML", "Original name.yaml", True, stored_filename="player-2.yaml", sha256="a" * 64)
        self.session = SessionOverview("123-456", "Partida de prueba", "Preparando", (self.file,))
        app._sessions_by_key = {self.session.key: self.session}
        app.sessions_tree.selection_set(self.session.key)
        app.files_tree.selection_set("0")

    def test_removing_file_uses_stored_name_and_fingerprint_after_confirmation(self):
        with patch("darwin_panel.messagebox.askyesno", return_value=True), patch.object(self.app, "_submit_session_action") as submit:
            self.app.remove_selected_file()
        submit.assert_called_once_with(
            "remove_input", self.session.key, kind="yaml", filename="player-2.yaml", expected_sha256="a" * 64,
        )

    def test_canceling_session_confirmation_sends_nothing(self):
        with patch("darwin_panel.messagebox.askyesno", return_value=False), patch.object(self.app, "_submit_session_action") as submit:
            self.app.remove_selected_session()
        submit.assert_not_called()

    def test_reset_confirmation_preserves_inputs_and_explains_remote_room_limit(self):
        self.app._sessions_by_key[self.session.key] = SessionOverview(self.session.key, self.session.name, 'Sala creada', self.session.files)
        with patch('darwin_panel.messagebox.askyesno', return_value=True) as confirm, patch.object(self.app, '_submit_session_action') as submit:
            self.app.reset_selected_session()
        submit.assert_called_once_with('reset_session', self.session.key)
        prompt = confirm.call_args.args[1]
        self.assertIn('Se conservan los YAML, APWorld, jugadores y ajustes', prompt)
        self.assertIn('La sala anterior seguirá existiendo', prompt)

    def test_preparing_session_has_no_reset_action_and_canceling_keeps_room(self):
        self.app._update_action_controls()
        self.assertEqual(self.app.btn_reset_session.configure.call_args.kwargs['state'], 'disabled')
        with patch.object(self.app, '_submit_session_action') as submit:
            self.app.reset_selected_session()
        submit.assert_not_called()
        self.app._sessions_by_key[self.session.key] = SessionOverview(self.session.key, self.session.name, 'Generada', self.session.files)
        self.app._update_action_controls()
        self.assertEqual(self.app.btn_reset_session.configure.call_args.kwargs['state'], 'normal')
        with patch('darwin_panel.messagebox.askyesno', return_value=False), patch.object(self.app, '_submit_session_action') as submit:
            self.app.reset_selected_session()
        submit.assert_not_called()

    def test_offline_bot_does_not_queue_destructive_work_for_later(self):
        self.app.runner.running = False
        self.app.runner.state = "off"
        with patch("darwin_panel.messagebox.showinfo") as info, patch.object(self.app, "_submit_session_action") as submit:
            self.app.remove_selected_file()
        info.assert_called_once()
        submit.assert_not_called()

    def test_session_confirmation_explains_remote_room_and_thread_are_kept(self):
        with patch("darwin_panel.messagebox.askyesno", return_value=True) as confirm, patch.object(self.app, "_submit_session_action") as submit:
            self.app.remove_selected_session()
        submit.assert_called_once_with("delete_session", self.session.key)
        prompt = confirm.call_args.args[1]
        self.assertIn("El hilo de Discord y la sala de Archipelago se conservarán", prompt)
        self.assertIn(self.session.name, prompt)

    def test_sending_request_is_not_reported_as_success_before_bot_result(self):
        app = self.app
        with patch("darwin_panel.submit_action", return_value="a" * 32) as submit:
            app._submit_session_action("delete_session", self.session.key)
            update = app._action_updates.get(timeout=2)
            app._action_updates.put(update)
            app._apply_action_updates()
        self.assertEqual(app._pending_action["request_id"], "a" * 32)
        self.assertFalse(app._action_worker_running)
        submit.assert_called_once_with(app.runner.data_dir, "delete_session", self.session.key)
        app.write.assert_not_called()
        app._request_sessions_refresh.assert_not_called()
        self.assertIn("Esperando confirmación", app.action_status.configure.call_args.kwargs["text"])

    def test_bot_result_is_required_before_success_and_refresh(self):
        app = self.app
        app._pending_action = {"request_id": "a" * 32, "data_dir": app.runner.data_dir, "started": 0}
        app._action_updates.put({"result": None})
        app._apply_action_updates()
        self.assertIsNotNone(app._pending_action)
        app.write.assert_not_called()
        app._action_updates.put({"result": {"ok": True, "message": "Sesión eliminada."}})
        app._apply_action_updates()
        self.assertIsNone(app._pending_action)
        self.assertIn("✓ Sesión eliminada.", app.action_status.configure.call_args.kwargs["text"])
        app._request_sessions_refresh.assert_called_once_with(force=True)

    def test_read_error_does_not_claim_request_failed_or_completed(self):
        app = self.app
        app._pending_action = {"request_id": "a" * 32, "data_dir": app.runner.data_dir, "started": 0}
        app._action_updates.put({"read_error": "file temporarily locked"})
        app._apply_action_updates()
        self.assertIsNotNone(app._pending_action)
        app.write.assert_not_called()
        self.assertIn("no repitas", app.action_status.configure.call_args.kwargs["text"])

    def test_failed_result_keeps_failure_visible_without_reporting_deleted(self):
        app = self.app
        app._pending_action = {"request_id": "a" * 32, "data_dir": app.runner.data_dir, "started": 0}
        app._action_updates.put({"result": {"ok": False, "message": "La sesión está generando; detén la generación antes."}})
        app._apply_action_updates()
        self.assertIsNone(app._pending_action)
        self.assertTrue(app.action_status.configure.call_args.kwargs["text"].startswith("⚠ "))
        self.assertIn("No se completó", app.write.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

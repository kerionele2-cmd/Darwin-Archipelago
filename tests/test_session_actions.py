from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from session_actions import (
    REQUEST_TTL_SECONDS, claim_actions, finish_action, read_result, submit_action,
)


class SessionActionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"

    def mailbox(self):
        return self.data / ".panel-actions"

    def test_input_request_claims_once_and_result_is_explicit(self):
        request_id = submit_action(
            self.data, "remove_input", "123-456", kind="yaml", filename="Ana.yaml",
            expected_sha256="a" * 64,
        )
        self.assertIsNone(read_result(self.data, request_id))
        actions = claim_actions(self.data)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["filename"], "Ana.yaml")
        self.assertEqual(actions[0]["expected_sha256"], "a" * 64)
        self.assertEqual(claim_actions(self.data), [])
        finish_action(self.data, request_id, ok=True, message="YAML eliminado.")
        self.assertEqual(read_result(self.data, request_id), {"ok": True, "message": "YAML eliminado."})
        self.assertEqual(claim_actions(self.data), [])
        self.assertFalse((self.mailbox() / f"{request_id}.working.json").exists())

    def test_delete_session_request_never_opens_session_files(self):
        sessions = self.data / "sessions" / "123-456"
        sessions.mkdir(parents=True)
        state = sessions / "state.json"
        state.write_text("not parsed by the queue")
        request_id = submit_action(self.data, "delete_session", "123-456")
        request = claim_actions(self.data)[0]
        self.assertEqual(request["action"], "delete_session")
        self.assertEqual(request["key"], "123-456")
        finish_action(self.data, request_id, ok=False, message="El bot no pudo detener la generación.")
        self.assertFalse(read_result(self.data, request_id)["ok"])
        self.assertEqual(state.read_text(), "not parsed by the queue")

    def test_reset_request_has_no_file_options_and_is_claimed_once(self):
        request_id = submit_action(self.data, 'reset_session', '123-456')
        request = claim_actions(self.data)[0]
        self.assertEqual(request['action'], 'reset_session')
        self.assertEqual(request['key'], '123-456')
        self.assertEqual(claim_actions(self.data), [])
        finish_action(self.data, request_id, ok=True, message='Sesión en preparación.')
        self.assertTrue(read_result(self.data, request_id)['ok'])
        with self.assertRaises(ValueError):
            submit_action(self.data, 'reset_session', '123-456', filename='keep.yaml')

    def test_invalid_requests_cannot_escape_data_directory(self):
        for action, key, kwargs in (
            ("unknown", "123-456", {}),
            ("delete_session", "../private", {}),
            ("delete_session", "C:\\private", {}),
            ("delete_session", "123-456", {"filename": "Ana.yaml"}),
            ("remove_input", "123-456", {"kind": "rom", "filename": "Ana.yaml"}),
            ("remove_input", "123-456", {"kind": "yaml", "filename": "../Ana.yaml"}),
            ("remove_input", "123-456", {"kind": "yaml", "filename": "C:\\Ana.yaml"}),
            ("remove_input", "123-456", {"kind": "yaml", "filename": "Ana.yaml", "expected_sha256": "wrong"}),
        ):
            with self.subTest(action=action, key=key, kwargs=kwargs):
                with self.assertRaises(ValueError):
                    submit_action(self.data, action, key, **kwargs)
        self.assertFalse(self.data.exists())
        with self.assertRaises(ValueError):
            read_result(self.data, "../../private")

    def test_stale_destructive_request_fails_without_being_returned(self):
        created_at = time.time() - REQUEST_TTL_SECONDS - 1
        with patch("session_actions.time.time", return_value=created_at):
            request_id = submit_action(self.data, "delete_session", "123-456")
        self.assertEqual(claim_actions(self.data), [])
        result = read_result(self.data, request_id)
        self.assertFalse(result["ok"])
        self.assertIn("caducó", result["message"])

    def test_crashed_claim_is_failed_after_expiry_and_never_replayed(self):
        now = time.time()
        with patch("session_actions.time.time", return_value=now):
            request_id = submit_action(self.data, "delete_session", "123-456")
            self.assertEqual(len(claim_actions(self.data)), 1)
        with patch("session_actions.time.time", return_value=now + REQUEST_TTL_SECONDS + 1):
            self.assertEqual(claim_actions(self.data), [])
        result = read_result(self.data, request_id)
        self.assertFalse(result["ok"])
        self.assertIn("interrumpida", result["message"])

    def test_corrupt_request_publishes_failure_instead_of_stopping_other_work(self):
        first = submit_action(self.data, "delete_session", "123-456")
        second = submit_action(self.data, "delete_session", "123-457")
        (self.mailbox() / f"{first}.request.json").write_text("{truncated")
        self.assertEqual([action["id"] for action in claim_actions(self.data)], [second])
        self.assertFalse(read_result(self.data, first)["ok"])

    def test_oversized_request_is_rejected_without_allocating_whole_file(self):
        request_id = submit_action(self.data, "delete_session", "123-456")
        (self.mailbox() / f"{request_id}.request.json").write_bytes(b" " * 10000)
        self.assertEqual(claim_actions(self.data), [])
        self.assertFalse(read_result(self.data, request_id)["ok"])

    def test_pending_copy_of_completed_request_cannot_execute_again(self):
        request_id = submit_action(self.data, "delete_session", "123-456")
        pending = self.mailbox() / f"{request_id}.request.json"
        original = pending.read_bytes()
        self.assertEqual(len(claim_actions(self.data)), 1)
        finish_action(self.data, request_id, ok=True, message="Sesión eliminada.")
        pending.write_bytes(original)
        self.assertEqual(claim_actions(self.data), [])
        self.assertTrue(read_result(self.data, request_id)["ok"])

    def test_future_request_does_not_queue_deletion_until_the_clock_catches_up(self):
        with patch("session_actions.time.time", return_value=time.time() + 60):
            request_id = submit_action(self.data, "delete_session", "123-456")
        self.assertEqual(claim_actions(self.data), [])
        self.assertFalse(read_result(self.data, request_id)["ok"])

    def test_results_and_mailbox_reject_symbolic_links(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        self.data.mkdir()
        try:
            self.mailbox().symlink_to(outside, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("symbolic links unavailable")
        with self.assertRaises(ValueError):
            submit_action(self.data, "delete_session", "123-456")
        self.assertEqual(list(outside.iterdir()), [])
        self.mailbox().unlink()
        request_id = submit_action(self.data, "delete_session", "123-456")
        secret = outside / "private.json"
        secret.write_text(json.dumps({"id": request_id, "ok": True, "message": "private"}))
        (self.mailbox() / f"{request_id}.result.json").symlink_to(secret)
        with self.assertRaises(ValueError):
            read_result(self.data, request_id)
        self.assertIn("private", secret.read_text())

    def test_reading_missing_result_does_not_create_data(self):
        self.assertIsNone(read_result(self.data, "a" * 32))
        self.assertEqual(claim_actions(self.data), [])
        self.assertFalse(self.data.exists())


if __name__ == "__main__":
    unittest.main()

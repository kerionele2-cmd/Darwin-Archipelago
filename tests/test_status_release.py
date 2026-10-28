import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from status_panel import offline_embed, online_embed, release_panel


class StatusReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "status_panel.json"
        self.path.write_text(json.dumps({"message_id": 123, "instance_id": "own"}))

    def release(self):
        return release_panel(
            token="offline-test-token", channel_id=456,
            state_path=self.path, operator="offline test",
        )

    def test_normal_exit_already_marked_offline_is_not_reported_as_foreign(self):
        with patch("status_panel._http_json", return_value={"embeds": [offline_embed("test", 0)]}) as request:
            self.assertEqual(self.release(), "el panel ya estaba marcado como apagado")
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET"])

    def test_other_instances_live_panel_is_not_overwritten(self):
        with patch("status_panel._http_json", return_value={"embeds": [online_embed("test", "other", 0)]}) as request:
            self.assertEqual(self.release(), "el panel ya no era de esta copia")
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET"])

    def test_own_live_panel_is_marked_offline(self):
        with patch("status_panel._http_json", return_value={"embeds": [online_embed("test", "own", 0)]}) as request:
            self.assertEqual(self.release(), "panel marcado como apagado")
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET", "PATCH"])
        self.assertIn("APAGADO", request.call_args_list[-1].args[3]["embeds"][0]["title"])

    def test_previous_supervisor_cannot_mark_a_new_local_instance_offline(self):
        with patch('status_panel._http_json') as request:
            result = release_panel(token='offline-test', channel_id=456, state_path=self.path,
                                   operator='offline test', expected_instance='older-instance')
        self.assertEqual(result, 'el panel ya no era de esta copia')
        request.assert_not_called()

    def test_claim_changed_during_get_does_not_patch_a_new_launch(self):
        def replaced(*args, **kwargs):
            self.path.write_text(json.dumps({'message_id': 123, 'instance_id': 'new'}))
            return {'embeds': [online_embed('test', 'own', 0)]}
        with patch('status_panel._http_json', side_effect=replaced) as request:
            self.assertEqual(self.release(), 'el panel ya no era de esta copia')
        self.assertEqual(request.call_count, 1)

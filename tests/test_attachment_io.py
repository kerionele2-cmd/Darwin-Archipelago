"""Reproduce a three-file forward whose final state write is denied."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from storage import StateError
from tests import test_attachment_checks as attachments


app = attachments.app


class AttachmentIOTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = attachments.AttachmentChecksTests(methodName='test_yaml_saved_and_marked_even_if_panel_refresh_fails')
        self.fixture.addCleanup = self.addCleanup
        self.fixture.setUp()

    async def test_partial_forward_can_finish_on_review_without_duplicates_or_premature_check(self):
        fixture = self.fixture
        state = fixture.store.state_path(fixture.key)
        names = ['Cubitos_Keiron.yaml', 'AllgTooie.yaml', 'ZeroairRide_3.yaml']
        files = [fixture.attachment(index + 11, name, f'name: Player{index}\ngame: APQuest\n'.encode())
                 for index, name in enumerate(names)]
        message = fixture.message(snapshots=[SimpleNamespace(attachments=files)])
        replace = Path.replace
        def deny_third_file(source, destination):
            if destination == state and names[2] in json.loads(source.read_bytes()).get('yamls', {}):
                raise PermissionError(13, r'C:\Users\private-user\secret-folder\state.json')
            return replace(source, destination)
        with patch.object(Path, 'replace', deny_third_file), patch('durable_json.time.sleep'):
            self.assertEqual(await app.process_message_attachments(message, refresh=False), 2)
        self.assertEqual(len(fixture.store.yaml_records(fixture.key)), 2)
        message.add_reaction.assert_not_awaited()
        text = '\n'.join(str(call.args[0]) for call in fixture.thread.send.await_args_list)
        self.assertNotIn('private-user', text)
        self.assertNotIn('secret-folder', text)
        self.assertIn('Revisar archivos', text)
        self.assertEqual(await app.process_message_attachments(message, silent=True, refresh=False), 1)
        records = fixture.store.yaml_records(fixture.key)
        self.assertEqual(len(records), 3)
        self.assertTrue(all(record.owner_id is None for record in records))
        self.assertEqual(sorted(path.name for path in fixture.store.players_dir(fixture.key).iterdir()), sorted(names))
        message.add_reaction.assert_awaited_once_with('✅')

    async def test_a_feedback_cursor_failure_does_not_discard_a_successfully_saved_file(self):
        fixture = self.fixture
        message = fixture.message(fixture.attachment())
        with patch.object(fixture.store, 'set_ui', side_effect=StateError('offline cursor save denied')), self.assertLogs(app.log, level='WARNING'):
            self.assertEqual(await app.process_message_attachments(message, refresh=False), 1)
        self.assertEqual(len(fixture.store.yaml_records(fixture.key)), 1)
        message.add_reaction.assert_awaited_once_with('✅')
        fixture.thread.send.assert_not_awaited()

    async def test_duplicate_with_a_disambiguated_filename_keeps_the_correct_record(self):
        fixture = self.fixture
        first = fixture.message(fixture.attachment(11, 'player.yaml', b'name: First\ngame: APQuest\n'), message_id=100)
        second_body = b'name: Second\ngame: APQuest\n'
        second = fixture.message(fixture.attachment(12, 'player.yaml', second_body), message_id=101)
        await app.process_message_attachments(first, refresh=False)
        await app.process_message_attachments(second, refresh=False)
        second_record = next(record for record in fixture.store.yaml_records(fixture.key) if record.source_attachment_id == 12)
        self.assertNotEqual(second_record.filename, 'player.yaml')
        duplicate = fixture.message(fixture.attachment(13, 'player.yaml', second_body), message_id=102)
        self.assertEqual(await app.process_message_attachments(duplicate, refresh=False), 0)
        alias = fixture.store.ui(fixture.key)['attachment_check_aliases']['13']
        self.assertEqual(alias['filename'], second_record.filename)
        self.assertEqual(len(fixture.store.yaml_records(fixture.key)), 2)
        duplicate.add_reaction.assert_awaited_once_with('✅')

    async def test_a_large_failed_batch_still_produces_one_valid_discord_notice(self):
        fixture = self.fixture
        files = [fixture.attachment(index + 11, f'player_{index}_' + 'long-name-' * 12 + '.yaml') for index in range(8)]
        message = fixture.message(*files)
        with patch.object(fixture.store, 'save', side_effect=StateError('El archivo sigue bloqueado. Los datos anteriores se conservan. Usa Revisar archivos para volver a intentarlo.')):
            with self.assertLogs(app.log, level='WARNING'):
                self.assertEqual(await app.process_message_attachments(message, refresh=False), 0)
        notice, = fixture.thread.send.await_args.args
        self.assertLessEqual(app._text_units(notice), 2000)
        self.assertIn('Revisar archivos', notice)
        message.add_reaction.assert_not_awaited()

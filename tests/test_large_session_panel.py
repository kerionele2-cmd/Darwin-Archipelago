"""Regression for the supplied Discord 50035 / field exceeds 1024 log."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ingest import inspect_apworld
from tests import test_attachment_checks as attachments
from tests.test_apworld_metadata import world_bytes

app = attachments.app


class LargeSessionPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = attachments.AttachmentChecksTests(methodName='test_yaml_saved_and_marked_even_if_panel_refresh_fails')
        self.fixture.addCleanup = self.addCleanup
        self.fixture.setUp()
        self.store, self.key = self.fixture.store, self.fixture.key
        self.store.create_event(self.key, creator_user_id=7, name='Many games in one player', start_unix=1700000000,
            timezone='UTC', duration_minutes=120, capacity=200, parent_channel_id=123, event_message_id=44)
        self.webhost = SimpleNamespace(load_room=lambda key: None)
        changes = patch.multiple(app, webhost=self.webhost,
            engine=SimpleNamespace(is_generating=lambda key: False), _generation_starting=set())
        changes.start()
        self.addCleanup(changes.stop)

    def check_limits(self, embed):
        self.assertLessEqual(app._text_units(embed.title or ''), 256)
        self.assertLessEqual(len(embed.fields), 25)
        self.assertTrue(embed.fields)
        for field in embed.fields:
            self.assertTrue(field.value.strip())
            self.assertLessEqual(app._text_units(field.value), 1024)
        payload = embed.to_dict()
        units = app._text_units(payload.get('title', '') + payload.get('description', '') + payload.get('footer', {}).get('text', ''))
        units += sum(app._text_units(field.name + field.value) for field in embed.fields)
        self.assertLessEqual(units, 6000)

    async def test_one_player_with_many_files_and_games_has_valid_discord_fields(self):
        owner = self.store.ensure_discord_player(self.key, 7)
        data = self.store.load(self.key)
        for index in range(150):
            game = f'Long community game {index} ' + '🎲' * 12
            data['yamls'][f'Zero_kart_{index}.yaml'] = {'owner_id': owner, 'slots': [str(index)], 'games': [game]}
        self.store.save(self.key, data)
        before = self.store.state_path(self.key).read_bytes()
        embed = app.session_embed(self.key)
        self.check_limits(embed)
        self.assertIn('Zero_kart_0.yaml', json.dumps(embed.to_dict(), ensure_ascii=False))
        self.assertIn('Más archivos', json.dumps(embed.to_dict(), ensure_ascii=False))
        self.assertEqual(len(self.store.yaml_records(self.key)), 150)
        self.assertEqual(self.store.state_path(self.key).read_bytes(), before)

    async def test_many_players_and_a_local_seed_stay_below_total_embed_limit(self):
        data = self.store.load(self.key)
        for index in range(180):
            owner = self.store._ensure_discord_player_data(data, index + 1000, required_yaml=True)
            data['yamls'][f'player_{index}.yaml'] = {'owner_id': owner, 'games': ['A community game with a long title']}
        self.store.save(self.key, data)
        archive = self.store.output_dir(self.key) / ('AP_' + 'x' * 150 + '.zip')
        archive.write_bytes(b'offline fixture')
        self.store.set_generation(self.key, archive=archive)
        self.check_limits(app.session_embed(self.key))

    async def test_forwarded_legacy_world_satisfies_a_differently_named_yaml_game(self):
        yaml_file = self.fixture.attachment(11, 'player.yaml', b'name: Tester\ngame: Streets of Rogue\n')
        world_file = self.fixture.attachment(12, 'SoRWorld.apworld', world_bytes('raise RuntimeError("never execute")\nclass SoR(World):\n    game = "Streets of Rogue"\n'))
        yaml_message = self.fixture.message(yaml_file, message_id=100)
        forwarded = self.fixture.message(snapshots=[SimpleNamespace(attachments=[world_file])], message_id=101)
        await app.process_message_attachments(yaml_message, refresh=False)
        await app.process_message_attachments(forwarded, refresh=False)
        record, = self.store.apworld_records(self.key)
        self.assertEqual(record.game, 'Streets of Rogue')
        self.assertIsNone(record.owner_id)
        self.assertTrue(app.session_input_status(self.key).ready)
        forwarded.add_reaction.assert_awaited_once_with('✅')

    async def test_review_repairs_previously_saved_unknown_game_without_redownload(self):
        filename = 'SoRWorld.apworld'
        content = world_bytes('class SoR(World):\n    game = "Streets of Rogue"\n')
        import hashlib
        await self.store.add_apworld(self.key, filename=filename, original_name=filename, content=content, uploader_id=None,
            source_message_id=None, source_attachment_id=None, game=None, world_version=None, package_root='SoRWorld', sha256=hashlib.sha256(content).hexdigest())
        self.fixture.history([])
        self.assertEqual(await app.recover_session_history(self.fixture.thread, self.key, full_scan=True), 0)
        record, = self.store.apworld_records(self.key)
        self.assertEqual(record.game, 'Streets of Rogue')

    async def test_manifest_game_stays_authoritative_for_new_uploads(self):
        content = world_bytes('class Custom(World):\n    game = "Other label"\n', manifest={'game': 'Official label'})
        info = inspect_apworld('SoRWorld.apworld', content, max_uncompressed=1024 * 1024, max_files=100)
        self.assertEqual(info.game, 'Official label')

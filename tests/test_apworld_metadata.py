"""Identify legacy games without importing their Python or changing their bytes."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from apworld_metadata import legacy_game, saved_game
from storage import SessionStore


def world_bytes(source, *, root='SoRWorld', manifest=None, extra=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(root + '/__init__.py', source)
        if manifest is not None:
            archive.writestr(root + '/archipelago.json', json.dumps(manifest))
        for path, body in (extra or {}).items():
            archive.writestr(path, body)
    return stream.getvalue()


def legacy_label(body, root='SoRWorld'):
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        return legacy_game(archive, root)


class LegacyGameTests(unittest.TestCase):
    def test_literal_world_name_is_read_without_running_the_module(self):
        body = world_bytes('raise RuntimeError("Must not execute")\nclass SoRWorld(World):\n    game = "Streets of Rogue"\n')
        self.assertEqual(legacy_label(body), 'Streets of Rogue')

    def test_world_alias_annotations_and_module_constants_are_supported(self):
        body = world_bytes('from worlds.AutoWorld import World as APWorld\nGAME = "Easy Delivery" + " Co."\nclass Custom(APWorld):\n    game: str = GAME\n')
        self.assertEqual(legacy_label(body), 'Easy Delivery Co.')

    def test_world_declared_in_a_sibling_module_is_identified(self):
        body = world_bytes('from .world import Custom\n', extra={
            'SoRWorld/world.py': 'class Custom(World):\n    game = "Streets of Rogue"\n',
            'unrelated/__init__.py': 'class Other(World):\n    game = "Wrong game"\n',
        })
        self.assertEqual(legacy_label(body), 'Streets of Rogue')

    def test_item_and_web_classes_do_not_create_game_matches(self):
        body = world_bytes('class ItemClass(Item):\n    game = "Unrelated item"\nclass Web(WebWorld):\n    game = "Web label"\nclass Custom(World):\n    game = "Streets of Rogue"\n')
        self.assertEqual(legacy_label(body), 'Streets of Rogue')

    def test_ambiguous_or_dynamic_names_are_not_guessed(self):
        for source in (
            'class One(World):\n    game = "First"\nclass Two(World):\n    game = "Second"\n',
            'class One(World):\n    game = get_game_name()\n',
            'class One(World):\n    game = "Old name"\n    game = get_game_name()\n',
        ):
            with self.subTest(source=source):
                self.assertIsNone(legacy_label(world_bytes(source)))

    def test_oversized_source_is_not_parsed(self):
        body = world_bytes('#' * (600 * 1024) + '\nclass Custom(World):\n    game = "Streets of Rogue"\n')
        with patch('apworld_metadata.ast.parse', side_effect=AssertionError('Oversized source must not be parsed')):
            self.assertIsNone(legacy_label(body))

    def test_saved_manifest_takes_precedence_over_source_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'SoRWorld.apworld'
            path.write_bytes(world_bytes('class Custom(World):\n    game = "Fallback label"\n', manifest={'game': 'Official label'}))
            result = saved_game(path, package_root='SoRWorld', expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), max_bytes=1024 * 1024)
            self.assertEqual(result.game, 'Official label')


class ExistingMetadataTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='farol-existing-worlds-')
        self.addCleanup(temporary.cleanup)
        self.store = SessionStore(SimpleNamespace(data_dir=Path(temporary.name), max_apworlds=99))
        self.key = '123-456'
        self.store.save(self.key, self.store._default())

    async def add_legacy(self, source='class Custom(World):\n    game = "Streets of Rogue"\n'):
        self.content = world_bytes(source)
        return await self.store.add_apworld(self.key, filename='SoRWorld.apworld', original_name='SoRWorld.apworld', content=self.content,
            uploader_id=None, source_message_id=100, source_attachment_id=200, game=None,
            world_version=None, package_root='SoRWorld', sha256=hashlib.sha256(self.content).hexdigest())

    async def test_preserved_forward_is_identified_without_changing_assignment_or_seed(self):
        filename = await self.add_legacy()
        data = self.store.load(self.key)
        data['generation'] = {'archive': 'AP_existing.zip'}
        data['ui'] = {'panel_message_id': 1234, 'attachment_check_aliases': {}}
        self.store.save(self.key, data)
        self.assertEqual(await self.store.refresh_apworld_metadata(self.key), 1)
        record, = self.store.apworld_records(self.key)
        self.assertEqual(record.game, 'Streets of Rogue')
        self.assertIsNone(record.owner_id)
        self.assertIsNone(record.uploader_id)
        self.assertEqual(record.source_message_id, 100)
        self.assertEqual(record.source_attachment_id, 200)
        self.assertEqual(self.store.apworld_path(self.key, filename).read_bytes(), self.content)
        current = self.store.load(self.key)
        self.assertEqual(current['generation'], data['generation'])
        self.assertEqual(current['ui'], data['ui'])

    async def test_unknown_game_is_cached_instead_of_rescanning_on_every_review(self):
        await self.add_legacy('# No game declaration\n')
        from apworld_metadata import saved_game as original
        with patch('apworld_metadata.saved_game', wraps=original) as reader:
            self.assertEqual(await self.store.refresh_apworld_metadata(self.key), 0)
            self.assertEqual(await self.store.refresh_apworld_metadata(self.key), 0)
        reader.assert_called_once()

    async def test_changed_local_file_is_not_relabelled_as_if_it_were_the_original(self):
        filename = await self.add_legacy()
        self.store.apworld_path(self.key, filename).write_bytes(world_bytes('class Custom(World):\n    game = "Other"\n'))
        self.assertEqual(await self.store.refresh_apworld_metadata(self.key), 0)
        record, = self.store.apworld_records(self.key)
        self.assertIsNone(record.game)

    async def test_hosted_and_generating_sessions_are_not_changed(self):
        await self.add_legacy()
        before = self.store.state_path(self.key).read_bytes()
        self.store.freeze_inputs(self.key)
        self.assertEqual(await self.store.refresh_apworld_metadata(self.key), 0)
        self.store.unfreeze_inputs(self.key)
        (self.store.session_dir(self.key) / 'hosted-room.json').write_text('{}')
        self.assertEqual(await self.store.refresh_apworld_metadata(self.key), 0)
        self.assertEqual(self.store.state_path(self.key).read_bytes(), before)

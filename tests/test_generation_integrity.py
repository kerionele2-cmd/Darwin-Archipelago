import asyncio
import hashlib
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generation import GenerationEngine, GenerationError
from storage import SessionStore, StateError


class GenerationIntegrityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='farol-verified-inputs-')
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.config = SimpleNamespace(data_dir=self.data, max_players=999)
        self.store = SessionStore(self.config)
        self.key = '123-456'
        self.store.save(self.key, self.store._default())
        self.engine = GenerationEngine(self.config, self.store)
        self.source = self.store.players_dir(self.key) / 'player.yaml'
        self.source.write_bytes(b'original input')
        state = self.store.load(self.key)
        state['yamls']['player.yaml'] = {'sha256': hashlib.sha256(b'original input').hexdigest(), 'slots': ['Player']}
        self.store.save(self.key, state)

    async def test_changed_input_preserves_the_previous_generated_archive(self):
        previous = self.store.output_dir(self.key) / 'AP_previous.zip'
        previous.write_bytes(b'previous generated seed')
        self.source.write_bytes(b'modified input')
        with self.assertRaisesRegex(GenerationError, 'dos veces'):
            self.engine._prepare_workspace(self.key)
        self.assertEqual(previous.read_bytes(), b'previous generated seed')
        self.assertEqual(self.source.read_bytes(), b'modified input')

    async def test_valid_input_is_copied_unchanged_and_stale_outputs_retired(self):
        previous = self.store.output_dir(self.key) / 'AP_previous.zip'
        previous.write_bytes(b'previous generated seed')
        players, _, _, _, count = self.engine._prepare_workspace(self.key)
        self.assertEqual((players / self.source.name).read_bytes(), self.source.read_bytes())
        self.assertEqual(count, 1)
        self.assertFalse(previous.exists())

    async def test_storage_cannot_add_remove_or_reassign_a_frozen_input(self):
        self.store.freeze_inputs(self.key)
        before = self.store.state_path(self.key).read_bytes()
        with self.assertRaises(StateError):
            await self.store.add_yaml(self.key, filename='second.yaml', original_name='second.yaml', content=b'new', uploader_id=None,
                source_message_id=None, source_attachment_id=None, slots=['Second'], games=['APQuest'], document_count=1)
        with self.assertRaises(StateError):
            await self.store.remove_input(self.key, 'yaml', self.source.name, organizer=True)
        with self.assertRaises(StateError):
            self.store.assign_input_owner(self.key, 'yaml', self.source.name, None)
        self.assertEqual(self.store.state_path(self.key).read_bytes(), before)
        self.assertTrue(self.source.exists())
        self.assertFalse((self.source.parent / 'second.yaml').exists())

    async def test_saving_a_download_does_not_erase_ui_changes_made_during_disk_copy(self):
        started, release = threading.Event(), threading.Event()
        writer = self.store._write_atomic
        def write(path, content):
            writer(path, content)
            started.set()
            release.wait(5)
        task = None
        try:
            with patch.object(self.store, '_write_atomic', side_effect=write):
                task = asyncio.create_task(self.store.add_yaml(self.key, filename='second.yaml', original_name='second.yaml', content=b'new', uploader_id=None,
                    source_message_id=None, source_attachment_id=None, slots=['Second'], games=['APQuest'], document_count=1))
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.store.set_ui(self.key, panel_message_id=9876)
                release.set()
                self.assertEqual(await asyncio.wait_for(task, 2), 'second.yaml')
            self.assertEqual(self.store.ui(self.key)['panel_message_id'], 9876)
            self.assertEqual(len(self.store.yaml_records(self.key)), 2)
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_repeated_cancellation_keeps_the_copy_frozen_until_its_thread_stops(self):
        started, release = threading.Event(), threading.Event()
        def prepare(key):
            started.set()
            release.wait(5)
            return self.source.parent, self.data, self.data, [], 1
        task = None
        try:
            with patch('generation.missing_archipelago_runtime_files', return_value=[]), patch.object(self.engine, '_prepare_workspace', side_effect=prepare):
                self.config.archipelago_dir = self.data
                task = asyncio.create_task(self.engine.generate(self.key))
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                task.cancel()
                await asyncio.sleep(.02)
                task.cancel()
                await asyncio.sleep(.02)
                self.assertFalse(task.done())
                self.assertIn(self.key, self.store._frozen_inputs)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                self.assertNotIn(self.key, self.store._frozen_inputs)
                self.assertFalse(self.engine.is_generating(self.key))
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

"""Returning to preparation removes outputs without losing player uploads."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from session_overview import read_session_snapshot
from storage import SessionStore, StateError


class SessionResetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = SessionStore(SimpleNamespace(data_dir=self.root/'data', max_players=99, max_apworlds=99))
        self.key = '123-456'

    async def make_session(self):
        self.store.create_event(self.key, creator_user_id=7, name='Misma partida',
                                start_unix=1700000000, timezone='UTC', duration_minutes=120,
                                capacity=8, parent_channel_id=123, event_message_id=44)
        await self.store.add_yaml(self.key, filename='V2.yaml', original_name='V2.yaml', content=b'name: V2\ngame: ULTRAKILL\n',
                                  uploader_id=7, source_message_id=100, source_attachment_id=101,
                                  slots=['V2'], games=['ULTRAKILL'], document_count=1)
        await self.store.add_apworld(self.key, filename='ultrakill.apworld', original_name='ultrakill.apworld',
                                     content=b'exact original apworld bytes', uploader_id=7,
                                     source_message_id=102, source_attachment_id=103, game='ULTRAKILL',
                                     world_version='1.0', package_root='ultrakill', sha256='a'*64)
        self.session = self.store.session_dir(self.key)
        for name in ('output/old-seed.zip', 'runtime/user/worlds/ultrakill.apworld',
                     'hint_catalog.json', 'generation_error.log', 'hosted-room.json',
                     'room-log-offset.json', '.hint-catalog-interrupted.tmp'):
            path = self.session/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'old generation')
        self.store.set_generation(self.key, archive=self.session/'output/old-seed.zip', seed_name='old')
        data = self.store.load(self.key)
        data.update(completion={'sent_count': 99}, joke_event={'awarded': True}, closed=True)
        data['room_settings']['hint_cost'] = 42
        data['ui'] = {'panel_message_id': 88, 'tracker_url': 'https://example.invalid/tracker/old',
                      'ready_message_id': 89, 'ready_room_url': 'old', 'final_message_id': 90,
                      'starting_message_id': 91, 'starting_room_url': 'old', 'pending_room_settings_url': 'old',
                      'pending_ready_room_url': 'old', 'room_controls_version': 2,
                      'removed_message_ids': [999], 'removed_attachment_ids': [998],
                      'history_scan_message_id': 500, 'attachment_check_aliases': {'9': {'message_id': 200}}}
        self.store.save(self.key, data)
        return self.store.load(self.key)

    async def test_removes_generation_and_keeps_exact_files_assignments_settings_and_checks(self):
        before = await self.make_session()
        inputs = {path: path.read_bytes() for folder in ('Players', 'APWorlds') for path in (self.session/folder).iterdir()}
        shared = self.root/'data/.archipelago-webhost-session.json'
        shared.write_bytes(b'private shared ownership')
        self.store.save('123-789', self.store._default())
        await self.store.reset_to_preparation(self.key)
        after = self.store.load(self.key)
        for field in ('event', 'yamls', 'apworlds', 'players', 'slot_owners', 'room_settings'):
            self.assertEqual(after[field], before[field], field)
        self.assertEqual(inputs, {path: path.read_bytes() for path in inputs})
        self.assertEqual({path.name for path in self.session.iterdir()}, {'Players', 'APWorlds', 'state.json', 'state.json.backup'})
        self.assertEqual((self.session / 'state.json.backup').read_bytes(), (self.session / 'state.json').read_bytes())
        self.assertEqual(after['ui'], {name: before['ui'][name] for name in (
            'panel_message_id', 'removed_message_ids', 'removed_attachment_ids',
            'history_scan_message_id', 'attachment_check_aliases')})
        self.assertEqual(after['generation'], {})
        self.assertEqual(after['completion'], {})
        self.assertEqual(after['joke_event'], {})
        self.assertFalse(after['closed'])
        self.assertFalse(self.store.is_deleted(self.key))
        self.assertTrue(self.store.exists('123-789'))
        self.assertEqual(shared.read_bytes(), b'private shared ownership')
        self.assertEqual(read_session_snapshot(self.root/'data').sessions[0].status, 'Preparando')
        fresh = SessionStore(self.store.config)
        self.assertEqual(fresh.load(self.key)['yamls'], before['yamls'])
        self.assertIsNone(fresh.generated_archive(self.key))
        # Repeating a claimed reset cannot delete the retained files.
        await self.store.reset_to_preparation(self.key)
        self.assertEqual(inputs, {path: path.read_bytes() for path in inputs})

    async def test_saved_absolute_archive_outside_session_is_never_deleted(self):
        await self.make_session()
        external = self.root/'shared-seed.zip'
        external.write_bytes(b'external user file')
        self.store.set_generation(self.key, archive=external)
        await self.store.reset_to_preparation(self.key)
        self.assertEqual(external.read_bytes(), b'external user file')
        self.assertIsNone(self.store.generated_archive(self.key))

    async def test_locked_output_reports_failure_and_preserves_inputs_and_room_record(self):
        before = await self.make_session()
        with patch('storage.shutil.rmtree', side_effect=PermissionError('locked fixture')):
            with self.assertRaises(PermissionError):
                await self.store.reset_to_preparation(self.key)
        self.assertEqual(self.store.load(self.key), before)
        self.assertTrue((self.session/'hosted-room.json').exists())
        self.assertTrue((self.session/'Players/V2.yaml').exists())
        self.assertFalse(self.store.lock(self.key).locked())

    async def test_missing_or_unsafe_session_cannot_create_or_remove_files(self):
        for key in ('999-999', '../imports', '', None):
            with self.subTest(key=key), self.assertRaises(StateError):
                await self.store.reset_to_preparation(key)
        self.assertFalse(self.store.session_dir('999-999').exists())

    async def test_linked_result_is_rejected_before_removing_any_artifacts(self):
        await self.make_session()
        external = self.root/'outside.json'
        external.write_bytes(b'preserved outside')
        target = self.session/'hint_catalog.json'
        target.unlink()
        try:
            target.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        with self.assertRaises(StateError):
            await self.store.reset_to_preparation(self.key)
        self.assertEqual(external.read_bytes(), b'preserved outside')
        self.assertTrue((self.session/'output/old-seed.zip').exists())

    async def test_shutdown_cancellation_waits_for_cleanup_and_saves_coherent_preparation(self):
        await self.make_session()
        started, release = threading.Event(), threading.Event()
        remove = self.store._remove_generation_files
        def paused(key):
            started.set()
            if not release.wait(timeout=5):
                raise TimeoutError('fixture did not release cleanup')
            remove(key)
        with patch.object(self.store, '_remove_generation_files', side_effect=paused):
            task = asyncio.create_task(self.store.reset_to_preparation(self.key))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertTrue(self.store.lock(self.key).locked())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.store.lock(self.key).locked())
        self.assertEqual(self.store.load(self.key)['generation'], {})
        self.assertTrue((self.session/'Players/V2.yaml').exists())
        self.assertFalse((self.session/'hosted-room.json').exists())


if __name__ == '__main__':
    unittest.main()

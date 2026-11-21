"""Actual Windows sharing locks, plus portable interrupted-input recovery."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import durable_json
from storage import DuplicateInput, SessionStore, StateError


def sharing_error():
    error = PermissionError(13, 'offline sharing lock')
    error.winerror = 32
    return error


class RetryAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='farol-io-')
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name).resolve()
        self.store = SessionStore(SimpleNamespace(data_dir=self.data, max_players=99, max_apworlds=99))
        self.key = '123-456'
        self.store.save(self.key, self.store._default())
        self.state = self.store.state_path(self.key)

    async def test_short_windows_lock_is_retried_without_reporting_a_failed_save(self):
        replace = Path.replace
        remaining = 2
        def briefly_locked(source, destination):
            nonlocal remaining
            if destination == self.state and remaining:
                remaining -= 1
                raise sharing_error()
            return replace(source, destination)
        with patch.object(Path, 'replace', briefly_locked), patch('durable_json.time.sleep') as wait:
            self.store.save(self.key, dict(self.store.load(self.key), closed=True))
        self.assertEqual(wait.call_count, 2)
        self.assertTrue(self.store.load(self.key)['closed'])
        self.assertEqual(durable_json.backup_path(self.state).read_bytes(), self.state.read_bytes())

    async def test_persistent_windows_lock_has_bounded_retries_and_keeps_previous_data(self):
        before = self.state.read_bytes()
        replace = Path.replace
        attempts = 0
        def locked(source, destination):
            nonlocal attempts
            if destination == self.state:
                attempts += 1
                raise sharing_error()
            return replace(source, destination)
        with patch.object(Path, 'replace', locked), patch('durable_json.time.sleep') as wait:
            with self.assertRaises(StateError):
                self.store.save(self.key, dict(self.store.load(self.key), closed=True))
        self.assertEqual(attempts, len(durable_json.WINDOWS_RETRY_DELAYS) + 1)
        self.assertEqual(wait.call_count, len(durable_json.WINDOWS_RETRY_DELAYS))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(durable_json.backup_path(self.state).read_bytes(), before)

    async def test_disk_full_is_not_retried_as_a_windows_sharing_problem(self):
        operation = unittest.mock.Mock(side_effect=OSError(28, 'offline disk full'))
        with patch('durable_json.time.sleep') as wait:
            with self.assertRaises(OSError):
                durable_json._retry_windows_io(operation)
        operation.assert_called_once()
        wait.assert_not_called()

    async def add_yaml(self):
        return await self.store.add_yaml(self.key, filename='ZeroairRide_3.yaml', original_name='ZeroairRide_3.yaml',
            content=b'name: Tester\ngame: APQuest\n', uploader_id=7, source_message_id=100, source_attachment_id=200,
            slots=['Tester'], games=['APQuest'], document_count=1, assign_to_uploader=False)

    async def test_yaml_copied_before_a_save_failure_can_be_registered_on_retry(self):
        with patch.object(self.store, 'save', side_effect=StateError('offline state save denied')):
            with self.assertRaises(StateError):
                await self.add_yaml()
        self.assertFalse(self.store.yaml_records(self.key))
        path = self.store.players_dir(self.key) / 'ZeroairRide_3.yaml'
        self.assertTrue(path.exists())
        self.assertEqual(await self.add_yaml(), path.name)
        record, = self.store.yaml_records(self.key)
        self.assertIsNone(record.owner_id)
        self.assertEqual(record.source_attachment_id, 200)
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])
        with self.assertRaises(DuplicateInput):
            await self.add_yaml()

    async def test_apworld_copied_before_a_save_failure_is_reused_without_a_second_file(self):
        content = b'offline APWorld bytes; no module is loaded'
        options = dict(filename='world.apworld', original_name='world.apworld', content=content, uploader_id=7,
            source_message_id=100, source_attachment_id=201, game='Game', world_version=None, package_root='world',
            sha256=hashlib.sha256(content).hexdigest(), assign_to_uploader=False)
        with patch.object(self.store, 'save', side_effect=StateError('offline state save denied')):
            with self.assertRaises(StateError):
                await self.store.add_apworld(self.key, **options)
        self.assertEqual(await self.store.add_apworld(self.key, **options), 'world.apworld')
        record, = self.store.apworld_records(self.key)
        self.assertIsNone(record.owner_id)
        self.assertEqual(record.uploader_id, 7)
        self.assertEqual([p.name for p in self.store.apworlds_dir(self.key).iterdir()], ['world.apworld'])


@unittest.skipUnless(os.name == 'nt', 'Native Windows file sharing checks')
class NativeWindowsFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='Farol state ñ ')
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name).resolve() / 'state.json'
        durable_json.write_object(self.path, {'value': 'previous'})
        from ctypes import wintypes
        self.api = ctypes.WinDLL('kernel32', use_last_error=True)
        self.api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.api.CreateFileW.restype = wintypes.HANDLE
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.CloseHandle.restype = wintypes.BOOL

    def lock_without_delete_sharing(self):
        handle = self.api.CreateFileW(str(self.path), 0x80000000, 0x1 | 0x2, None, 3, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def test_farol_reader_releases_its_handle_before_processing_the_snapshot(self):
        before = self.path.read_bytes()
        with durable_json.open_snapshot_binary(self.path) as source:
            self.assertFalse(os.get_inheritable(source.fileno()))
            snapshot = source.read()
        self.assertTrue(source.closed)
        durable_json.write_object(self.path, {'value': 'new'})
        self.assertEqual(snapshot, before)
        self.assertEqual(durable_json.read_object(self.path), {'value': 'new'})

    def test_a_real_temporary_windows_lock_is_recovered(self):
        handle = self.lock_without_delete_sharing()
        release = threading.Timer(.1, lambda: self.api.CloseHandle(handle))
        release.start()
        try:
            durable_json.write_object(self.path, {'value': 'recovered'})
        finally:
            release.join()
        self.assertEqual(durable_json.read_object(self.path), {'value': 'recovered'})

    def test_a_real_persistent_windows_lock_preserves_the_previous_state(self):
        before = self.path.read_bytes()
        handle = self.lock_without_delete_sharing()
        try:
            with self.assertRaises(PermissionError):
                durable_json.write_object(self.path, {'value': 'not committed'})
        finally:
            self.api.CloseHandle(handle)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(durable_json.backup_path(self.path).read_bytes(), before)

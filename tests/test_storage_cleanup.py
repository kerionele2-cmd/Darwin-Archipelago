from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from storage import SessionStore, StateError


class SessionDeletionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.store = SessionStore(SimpleNamespace(data_dir=self.data))
        self.key = "123-456"

    def make_session(self, key=None):
        key = self.key if key is None else key
        self.store.save(key, self.store._default())
        self.store.load(key)
        return self.store.session_dir(key)

    async def test_removes_only_requested_session_and_its_cached_state(self):
        session = self.make_session()
        output = session / "runtime" / "output"
        output.mkdir(parents=True)
        (output / "large-seed.zip").write_bytes(b"x" * (2 * 1024 * 1024))
        other = self.make_session("123-789")
        imported = self.data / "imports" / "shared.apworld"
        imported.write_bytes(b"shared-input")
        cookie = self.data / ".archipelago-webhost-session.json"
        cookie.write_text('{"cookies": {}}')
        self.assertIn(self.key, self.store._cache)

        self.assertTrue(await self.store.delete_session(self.key))

        self.assertFalse(session.exists())
        self.assertNotIn(self.key, self.store._cache)
        self.assertTrue(self.store.is_deleted(self.key))
        self.assertTrue((other / "state.json").is_file())
        self.assertEqual(imported.read_bytes(), b"shared-input")
        self.assertEqual(cookie.read_text(), '{"cookies": {}}')

    async def test_missing_session_is_idempotent_and_does_not_create_paths(self):
        session = self.make_session()
        self.assertTrue(await self.store.delete_session(self.key))
        self.assertFalse(await self.store.delete_session(self.key))
        self.assertFalse(await self.store.delete_session("999-999"))
        self.assertFalse(session.exists())
        self.assertFalse(self.store.session_dir("999-999").exists())

    async def test_invalid_keys_cannot_delete_shared_or_external_paths(self):
        session = self.make_session()
        invalid = ("", ".", "..", "../imports", "/", str(self.root),
                   "123/456", "123\\456", "C:", " key", "a\n", None)
        for key in invalid:
            with self.subTest(key=key):
                with self.assertRaises(StateError):
                    await self.store.delete_session(key)
        self.assertTrue((session / "state.json").is_file())
        self.assertTrue((self.data / "imports").is_dir())

    async def test_session_symlink_cannot_redirect_deletion(self):
        outside = self.root / "outside"
        outside.mkdir()
        important = outside / "keep.txt"
        important.write_text("keep")
        linked_session = self.store.session_dir(self.key)
        try:
            linked_session.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable on this platform")

        with self.assertRaises(StateError):
            await self.store.delete_session(self.key)

        self.assertTrue(linked_session.is_symlink())
        self.assertEqual(important.read_text(), "keep")

    async def test_sessions_root_symlink_cannot_redirect_deletion(self):
        outside = self.root / "outside"
        external_session = outside / self.key
        external_session.mkdir(parents=True)
        important = external_session / "keep.txt"
        important.write_text("keep")
        self.store.sessions_dir.rmdir()
        try:
            self.store.sessions_dir.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable on this platform")

        with self.assertRaises(StateError):
            await self.store.delete_session(self.key)

        self.assertEqual(important.read_text(), "keep")

    async def test_nested_symlink_is_removed_without_following_it(self):
        session = self.make_session()
        outside = self.root / "outside"
        outside.mkdir()
        important = outside / "keep.txt"
        important.write_text("keep")
        try:
            (session / "linked-runtime").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable on this platform")

        self.assertTrue(await self.store.delete_session(self.key))

        self.assertFalse(session.exists())
        self.assertEqual(important.read_text(), "keep")

    async def test_regular_file_instead_of_session_directory_is_rejected(self):
        target = self.store.session_dir(self.key)
        target.write_text("keep")
        with self.assertRaises(StateError):
            await self.store.delete_session(self.key)
        self.assertEqual(target.read_text(), "keep")

    async def test_deletion_waits_for_session_lock_and_keeps_same_lock(self):
        session = self.make_session()
        lock = self.store.lock(self.key)
        await lock.acquire()
        deletion = asyncio.create_task(self.store.delete_session(self.key))
        try:
            await asyncio.sleep(0)
            self.assertFalse(deletion.done())
            self.assertTrue(session.exists())
        finally:
            lock.release()
        self.assertTrue(await deletion)
        self.assertIs(self.store.lock(self.key), lock)

    async def test_late_writes_cannot_resurrect_deleted_session(self):
        session = self.make_session()
        late_state = self.store.load(self.key)
        await self.store.delete_session(self.key)

        for write in (
            lambda: self.store.save(self.key, late_state),
            lambda: self.store.set_completion_state(self.key, announced=True),
            lambda: self.store.players_dir(self.key),
            lambda: self.store.apworlds_dir(self.key),
            lambda: self.store.output_dir(self.key),
            lambda: self.store.runtime_dir(self.key),
        ):
            with self.subTest(write=write):
                with self.assertRaises(StateError):
                    write()

        self.assertFalse(self.store.exists(self.key))
        self.assertEqual(self.store.load(self.key)["yamls"], {})
        self.assertFalse(session.exists())

    async def test_failed_deletion_does_not_tombstone_an_existing_session(self):
        session = self.make_session()
        with patch("storage.shutil.rmtree", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                await self.store.delete_session(self.key)

        self.assertFalse(self.store.is_deleted(self.key))
        self.store.save(self.key, self.store.load(self.key))
        self.assertTrue((session / "state.json").is_file())

    async def test_cancellation_waits_for_file_removal_before_releasing_lock(self):
        session = self.make_session()
        started = threading.Event()
        proceed = threading.Event()
        remove = self.store._delete_session_directory

        def paused_remove(key):
            started.set()
            if not proceed.wait(timeout=5):
                raise TimeoutError("test did not release the worker")
            return remove(key)

        with patch.object(self.store, "_delete_session_directory", side_effect=paused_remove):
            deletion = asyncio.create_task(self.store.delete_session(self.key))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                deletion.cancel()
                await asyncio.sleep(0)
                self.assertFalse(deletion.done())
                self.assertTrue(self.store.lock(self.key).locked())
                with self.assertRaises(StateError):
                    self.store.save(self.key, self.store.load(self.key))
            finally:
                proceed.set()
            with self.assertRaises(asyncio.CancelledError):
                await deletion

        self.assertFalse(session.exists())
        self.assertTrue(self.store.is_deleted(self.key))
        self.assertFalse(self.store.lock(self.key).locked())


if __name__ == "__main__":
    unittest.main()

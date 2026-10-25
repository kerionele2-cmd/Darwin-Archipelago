"""Offline integration coverage for session cleanup; no Discord login or HTTP."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import importlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from archipelago_webhost import ArchipelagoWebHost, HostedRoom, WebHostError
from storage import SessionStore, StateError


# bot.py constructs its clients at import time. Give it an isolated data directory
# and an unusable token, and explicitly disable loading anyone's local .env.
with tempfile.TemporaryDirectory(prefix="darwin-bot-import-") as _import_dir:
    with patch.dict(os.environ, {
        "DISCORD_TOKEN": "offline-tests-not-a-real-token",
        "DATA_DIR": _import_dir,
        "PYTHON_DOTENV_DISABLED": "1",
        "DISCORD_GUILD_ID": "",
        "ARCHIPELAGO_LOBBY_CHANNEL_ID": "",
    }):
        app = importlib.import_module("bot")


def discord_error(exception_type, status, code):
    return exception_type(
        SimpleNamespace(status=status, reason="offline test"),
        {"code": code, "message": "offline test"},
    )


class BotSessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-bot-cleanup-")
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.config = replace(app.config, data_dir=self.data)
        self.store = SessionStore(self.config)
        self.webhost = ArchipelagoWebHost(self.config)
        self.webhost.is_room_complete = AsyncMock(return_value=False)
        self.engine = SimpleNamespace(
            cancel=AsyncMock(return_value=False),
            is_generating=Mock(return_value=False),
        )
        self.thread = Mock(spec=discord.Thread)
        self.thread.id = 456
        self.thread.archived = False
        self.thread.send = AsyncMock()
        self.guild = Mock()
        self.guild.get_thread.return_value = None
        self.guild.fetch_channel = AsyncMock(return_value=self.thread)
        self.discord_bot = Mock()
        self.discord_bot.get_guild.return_value = self.guild
        self.discord_bot.get_channel.return_value = None
        self.key = "123-456"
        self.room = HostedRoom(
            seed_url="https://archipelago.gg/seed/offline-seed",
            room_url="https://archipelago.gg/room/offline-room",
            address="offline.invalid:1234", created_at=1.0,
        )
        self.globals_patch = patch.multiple(
            app, config=self.config, store=self.store, webhost=self.webhost,
            engine=self.engine, bot=self.discord_bot,
            room_monitor_tasks={}, hint_catalog_tasks={},
            pending_release_actors={}, recent_goals={}, _recent_hints={},
            _cleaning_sessions=set(), _pending_session_cleanup={},
        )
        self.globals_patch.start()
        self.addCleanup(self.globals_patch.stop)
        # Any accidental live WebHost request is a test failure.
        self.http_patch = patch(
            "aiohttp.ClientSession", side_effect=AssertionError("live HTTP forbidden in offline tests"),
        )
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)

    def make_session(self, key=None, *, with_room=False):
        key = self.key if key is None else key
        self.store.save(key, self.store._default())
        if with_room:
            self.webhost.save_room(key, self.room)
        return self.store.session_dir(key)

    async def test_authoritative_unknown_channel_deletes_session_even_if_cached(self):
        session = self.make_session()
        self.guild.get_thread.return_value = self.thread
        self.discord_bot.get_channel.return_value = self.thread
        self.guild.fetch_channel.side_effect = discord_error(discord.NotFound, 404, 10003)

        result = await app.fetch_thread_for_key(self.key, confirm_exists=True)

        self.assertIsNone(result)
        self.assertFalse(session.exists())
        self.assertTrue(self.store.is_deleted(self.key))
        self.engine.cancel.assert_awaited_once_with(self.key)

    async def test_forbidden_or_unrelated_not_found_does_not_delete_session(self):
        session = self.make_session()
        errors = (
            discord_error(discord.Forbidden, 403, 50013),
            discord_error(discord.NotFound, 404, 10004),
            discord_error(discord.HTTPException, 503, 0),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__, code=error.code):
                self.guild.fetch_channel.side_effect = error
                self.assertIsNone(await app.fetch_thread_for_key(self.key, confirm_exists=True))
                self.assertTrue((session / "state.json").is_file())
                self.assertFalse(self.store.is_deleted(self.key))
        self.engine.cancel.assert_not_awaited()

    async def test_timeout_during_sweep_preserves_session(self):
        session = self.make_session(with_room=True)
        self.guild.fetch_channel.side_effect = asyncio.TimeoutError("offline timeout")

        with self.assertLogs(app.log, level="ERROR"):
            await app.cleanup_sessions_once()

        self.assertTrue(session.exists())
        self.engine.cancel.assert_not_awaited()
        self.webhost.is_room_complete.assert_not_awaited()

    async def test_absent_guild_or_empty_cache_is_not_proof_of_deletion(self):
        session = self.make_session()
        self.discord_bot.get_guild.return_value = None
        self.assertIsNone(await app.fetch_thread_for_key(self.key, confirm_exists=True))
        self.guild.fetch_channel.assert_not_awaited()
        self.discord_bot.get_guild.return_value = self.guild
        self.guild.fetch_channel.return_value = None
        self.assertIsNone(await app.fetch_thread_for_key(self.key, confirm_exists=True))
        self.assertTrue((session / "state.json").is_file())
        self.engine.cancel.assert_not_awaited()

    async def test_archived_thread_with_partial_room_is_preserved(self):
        session = self.make_session(with_room=True)
        self.thread.archived = True

        await app.cleanup_sessions_once()

        self.guild.fetch_channel.assert_awaited_once_with(456)
        self.webhost.is_room_complete.assert_awaited_once_with(self.key)
        self.assertTrue(session.exists())
        self.thread.send.assert_not_awaited()

    async def test_complete_room_announces_and_removes_local_files_only(self):
        session = self.make_session(with_room=True)
        (session / "runtime").mkdir()
        (session / "runtime" / "generated.zip").write_bytes(b"generated output")
        other = self.make_session("123-789", with_room=True)
        self.webhost.is_room_complete.return_value = True
        # Only the selected session exists in the Discord guild used in this test.
        self.guild.fetch_channel.side_effect = lambda channel_id: self.thread if channel_id == 456 else None

        await app.cleanup_sessions_once()

        self.assertFalse(session.exists())
        self.assertTrue((other / "state.json").is_file())
        self.thread.send.assert_awaited_once()
        self.assertIn("100%", self.thread.send.await_args.args[0])
        self.assertNotIn(self.key, app._pending_session_cleanup)
        self.assertIsNone(self.webhost.load_room(self.key))

    async def test_partial_or_unknown_progress_preserves_session(self):
        session = self.make_session(with_room=True)
        for result in (False, None):
            with self.subTest(result=result):
                self.webhost.is_room_complete.return_value = result
                await app.cleanup_sessions_once()
                self.assertTrue(session.exists())
        self.thread.send.assert_not_awaited()
        self.engine.cancel.assert_not_awaited()

    async def test_legacy_completion_flags_do_not_replace_tracker_confirmation(self):
        session = self.make_session(with_room=True)
        self.store.set_completion_state(
            self.key, announced=True, total_locations=10, sent_count=99999,
        )

        await app.cleanup_sessions_once()

        self.assertTrue(session.exists())
        self.webhost.is_room_complete.assert_awaited_once_with(self.key)
        self.engine.cancel.assert_not_awaited()

    async def test_completion_notice_cannot_resurrect_retired_session(self):
        session = self.make_session(with_room=True)
        self.webhost.is_room_complete.return_value = True

        async def late_notice(*args, **kwargs):
            self.assertTrue(self.store.is_deleted(self.key))
            with self.assertRaises(StateError):
                self.store.save(self.key, self.store.load(self.key))
            with self.assertRaises(WebHostError):
                self.webhost.save_room(self.key, self.room)

        self.thread.send.side_effect = late_notice
        await app.cleanup_sessions_once()

        self.assertFalse(session.exists())
        self.thread.send.assert_awaited_once()

    async def test_completion_notice_forbidden_does_not_prevent_cleanup(self):
        session = self.make_session(with_room=True)
        self.webhost.is_room_complete.return_value = True
        self.thread.send.side_effect = discord_error(discord.Forbidden, 403, 50013)

        with self.assertLogs(app.log, level="WARNING"):
            await app.cleanup_sessions_once()

        self.assertFalse(session.exists())
        self.assertNotIn(self.key, app._pending_session_cleanup)

    async def test_tracker_failure_preserves_session(self):
        session = self.make_session(with_room=True)
        self.webhost.is_room_complete.side_effect = asyncio.TimeoutError("tracker unavailable")

        with self.assertLogs(app.log, level="ERROR"):
            await app.cleanup_sessions_once()

        self.assertTrue(session.exists())
        self.thread.send.assert_not_awaited()
        self.engine.cancel.assert_not_awaited()

    async def test_room_changed_during_progress_request_is_preserved(self):
        session = self.make_session(with_room=True)
        replacement = replace(self.room, room_url="https://archipelago.gg/room/replacement")

        async def changed_room(_key):
            self.webhost.save_room(self.key, replacement)
            return True

        self.webhost.is_room_complete.side_effect = changed_room
        await app.cleanup_sessions_once()

        self.assertTrue(session.exists())
        self.assertEqual(self.webhost.load_room(self.key), replacement)
        self.thread.send.assert_not_awaited()
        self.engine.cancel.assert_not_awaited()

    async def test_room_changed_during_generation_cancellation_is_preserved(self):
        session = self.make_session(with_room=True)
        replacement = replace(self.room, room_url="https://archipelago.gg/room/replacement")

        async def changed_room(_key):
            self.webhost.save_room(self.key, replacement)
            return False

        self.engine.cancel.side_effect = changed_room
        removed = await app.delete_local_session(
            self.key, reason="partida al 100%", expected_room_url=self.room.room_url,
        )

        self.assertFalse(removed)
        self.assertTrue(session.exists())
        self.assertFalse(self.store.is_deleted(self.key))
        self.assertEqual(self.webhost.load_room(self.key), replacement)

    async def test_active_generation_is_not_deleted_for_completion(self):
        session = self.make_session(with_room=True)
        self.engine.is_generating.return_value = True
        self.webhost.is_room_complete.return_value = True

        await app.cleanup_sessions_once()

        self.assertTrue(session.exists())
        self.webhost.is_room_complete.assert_not_awaited()
        self.thread.send.assert_not_awaited()
        self.engine.cancel.assert_not_awaited()

    async def test_raw_thread_delete_cancels_tasks_and_preserves_other_session(self):
        session = self.make_session(with_room=True)
        other = self.make_session("123-789")
        waiting = asyncio.Event()
        monitor = asyncio.create_task(waiting.wait())
        hints = asyncio.create_task(waiting.wait())
        other_monitor = asyncio.create_task(waiting.wait())
        app.room_monitor_tasks.update({self.key: monitor, "123-789": other_monitor})
        app.hint_catalog_tasks[self.key] = hints
        app._recent_hints[self.key] = {("hint",): 1.0}
        app.pending_release_actors[(self.key, "Player")] = (1, 1.0)
        app.recent_goals[(self.key, "Player")] = 1.0
        try:
            await app.on_raw_thread_delete(SimpleNamespace(guild_id=123, thread_id=456))

            self.assertFalse(session.exists())
            self.assertTrue(monitor.cancelled())
            self.assertTrue(hints.cancelled())
            self.assertFalse(other_monitor.done())
            self.assertTrue((other / "state.json").is_file())
            self.assertNotIn(self.key, app.room_monitor_tasks)
            self.assertNotIn(self.key, app.hint_catalog_tasks)
            self.assertNotIn(self.key, app._recent_hints)
            self.assertFalse(app.pending_release_actors)
            self.assertFalse(app.recent_goals)
        finally:
            other_monitor.cancel()
            await asyncio.gather(other_monitor, monitor, hints, return_exceptions=True)

    async def test_deleted_thread_cancels_active_generation_before_removing_files(self):
        session = self.make_session()
        generating = True
        self.engine.is_generating.side_effect = lambda _key: generating

        async def stop_generation(_key):
            nonlocal generating
            self.assertTrue(session.exists())
            generating = False
            return True

        self.engine.cancel.side_effect = stop_generation
        await app.on_raw_thread_delete(SimpleNamespace(guild_id=123, thread_id=456))

        self.assertFalse(session.exists())
        self.assertFalse(generating)
        self.engine.cancel.assert_awaited_once_with(self.key)

    async def test_failed_disk_cleanup_is_pending_and_retried_without_remote_checks(self):
        session = self.make_session(with_room=True)
        real_remove = shutil.rmtree
        attempts = 0

        def fail_once(path, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise PermissionError("offline simulated locked file")
            return real_remove(path, *args, **kwargs)

        with patch("storage.shutil.rmtree", side_effect=fail_once):
            with self.assertLogs(app.log, level="ERROR"):
                await app.on_raw_thread_delete(SimpleNamespace(guild_id=123, thread_id=456))
            self.assertTrue(session.exists())
            self.assertIn(self.key, app._pending_session_cleanup)
            # The coordinator retires the session before awaiting its cleanup,
            # so even a locked file cannot let callbacks resurrect its state.
            self.assertTrue(self.store.is_deleted(self.key))
            self.discord_bot.get_guild.return_value = None

            await app.cleanup_sessions_once()

        self.assertFalse(session.exists())
        self.assertNotIn(self.key, app._pending_session_cleanup)
        self.assertEqual(attempts, 2)
        self.webhost.is_room_complete.assert_not_awaited()

    async def test_duplicate_thread_deletion_events_are_idempotent(self):
        session = self.make_session()
        payload = SimpleNamespace(guild_id=123, thread_id=456)

        await asyncio.gather(app.on_raw_thread_delete(payload), app.on_raw_thread_delete(payload))
        await app.on_raw_thread_delete(payload)

        self.assertFalse(session.exists())
        self.engine.cancel.assert_awaited_once_with(self.key)
        self.assertNotIn(self.key, app._pending_session_cleanup)
        self.assertNotIn(self.key, app._cleaning_sessions)

    async def test_partial_deletion_is_retried_from_marker_after_restart(self):
        session = self.make_session(with_room=True)
        locked = session / "runtime" / "locked.bin"
        locked.parent.mkdir()
        locked.write_bytes(b"locked output")
        marker = self.data / ".session-cleanup" / f"{self.key}.json"
        real_remove = shutil.rmtree
        attempts = 0

        def remove_state_then_fail(path, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                (session / "state.json").unlink()
                (session / "hosted-room.json").unlink()
                raise PermissionError("offline simulated partial deletion")
            return real_remove(path, *args, **kwargs)

        with patch("storage.shutil.rmtree", side_effect=remove_state_then_fail):
            with self.assertLogs(app.log, level="ERROR"):
                await app.on_raw_thread_delete(SimpleNamespace(guild_id=123, thread_id=456))
            self.assertFalse(self.store.exists(self.key))
            self.assertTrue(locked.is_file())
            self.assertTrue(marker.is_file())

            # Recreate the clients as startup would. No state.json remains to
            # discover this session; the persisted marker is the only job record.
            app._pending_session_cleanup.clear()
            app._cleaning_sessions.clear()
            self.store = SessionStore(self.config)
            self.webhost = ArchipelagoWebHost(self.config)
            self.webhost.is_room_complete = AsyncMock(return_value=False)
            app.store = self.store
            app.webhost = self.webhost
            self.assertNotIn(self.key, self.store.list_keys())
            self.discord_bot.get_guild.return_value = None

            await app.cleanup_sessions_once()

        self.assertFalse(session.exists())
        self.assertFalse(marker.exists())
        self.assertNotIn(self.key, app._pending_session_cleanup)
        self.assertTrue(self.store.is_deleted(self.key))
        self.assertEqual(attempts, 2)
        self.guild.fetch_channel.assert_not_awaited()
        self.webhost.is_room_complete.assert_not_awaited()

    async def test_malformed_cleanup_markers_do_not_delete_sessions_or_escape(self):
        session = self.make_session(with_room=True)
        outside = self.data.parent / "outside"
        outside.mkdir()
        important = outside / "keep.txt"
        important.write_text("keep")
        directory = self.data / ".session-cleanup"
        directory.mkdir()
        bad_markers = {
            "invalid-json.json": "{not json",
            "list.json": "[]",
            "traversal.json": json.dumps({"key": "../../outside", "reason": "test"}),
            "wrong-name.json": json.dumps({"key": self.key, "reason": "test"}),
            f"{self.key}.json": json.dumps({"key": self.key, "reason": 123}),
            "missing-key.json": json.dumps({"reason": "test"}),
        }
        for filename, content in bad_markers.items():
            (directory / filename).write_text(content)
        self.discord_bot.get_guild.return_value = None

        with self.assertLogs(app.log, level="WARNING"):
            await app.cleanup_sessions_once()

        self.assertTrue((session / "state.json").is_file())
        self.assertFalse(self.store.is_deleted(self.key))
        self.assertEqual(important.read_text(), "keep")
        self.assertFalse(app._pending_session_cleanup)
        self.engine.cancel.assert_not_awaited()
        self.webhost.is_room_complete.assert_not_awaited()

    async def test_marker_write_failure_prevents_any_session_deletion(self):
        session = self.make_session(with_room=True)
        original_write_text = Path.write_text

        def fail_marker_write(path, *args, **kwargs):
            if path.parent == self.data / ".session-cleanup" and path.suffix == ".tmp":
                raise PermissionError("offline simulated marker write failure")
            return original_write_text(path, *args, **kwargs)

        with patch.object(Path, "write_text", new=fail_marker_write):
            with patch.object(self.store, "delete_session", wraps=self.store.delete_session) as deletion:
                with self.assertLogs(app.log, level="ERROR"):
                    await app.on_raw_thread_delete(SimpleNamespace(guild_id=123, thread_id=456))
                deletion.assert_not_awaited()

        self.assertTrue((session / "state.json").is_file())
        self.assertFalse(self.store.is_deleted(self.key))
        self.assertEqual(self.webhost.load_room(self.key), self.room)
        self.assertNotIn(self.key, app._pending_session_cleanup)
        self.assertNotIn(self.key, app._cleaning_sessions)
        self.assertFalse((self.data / ".session-cleanup" / f"{self.key}.json").exists())


if __name__ == "__main__":
    unittest.main()

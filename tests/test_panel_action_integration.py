"""Exercise the desktop mailbox through bot-owned mutations, without Discord."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import importlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from archipelago_webhost import ArchipelagoWebHost, HostedRoom
from session_actions import read_result, submit_action
from storage import SessionStore, StateError


with tempfile.TemporaryDirectory() as _import_dir:
    with patch.dict(os.environ, {"DISCORD_TOKEN": "offline-actions-only", "DATA_DIR": _import_dir,
                              "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
                              "ARCHIPELAGO_LOBBY_CHANNEL_ID": ""}):
        app = importlib.import_module("bot")


YAML = b"name: Offline\ngame: APQuest\nAPQuest: {}\n"


class PanelActionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = replace(app.config, data_dir=Path(temporary.name) / "data")
        self.store = SessionStore(self.config)
        self.webhost = ArchipelagoWebHost(self.config)
        self.key = "123-456"
        self.store.save(self.key, self.store._default())
        self.thread = Mock(spec=discord.Thread)
        self.thread.id = 456
        self.thread.guild = SimpleNamespace(id=123)
        self.thread.send = AsyncMock()
        self.thread.fetch_message = AsyncMock()
        self.thread.get_partial_message.return_value.edit = AsyncMock()
        self.engine = SimpleNamespace(cancel=AsyncMock(return_value=False), is_generating=Mock(return_value=False))
        self.refresh = AsyncMock()
        replacements = patch.multiple(
            app, config=self.config, store=self.store, webhost=self.webhost, engine=self.engine,
            bot=SimpleNamespace(user=SimpleNamespace(id=999)),
            _panel_action_thread=AsyncMock(return_value=self.thread),
            refresh_panel=self.refresh, refresh_event_card=AsyncMock(),
            _cleaning_sessions=set(), _pending_session_cleanup={}, _generation_starting=set(),
            _generation_tasks={}, _ingesting_messages={}, _message_removal_locks={},
            room_monitor_tasks={}, hint_catalog_tasks={}, _recent_hints={},
            _hint_catalog_failures={}, _event_generation_progress={},
            pending_release_actors={}, recent_goals={}, _attachment_feedback_warnings=set(),
        )
        replacements.start()
        self.addCleanup(replacements.stop)
        block = patch("aiohttp.ClientSession", side_effect=AssertionError("Live HTTP forbidden"))
        block.start()
        self.addCleanup(block.stop)

    async def add_yaml(self, filename="player.yaml", message_id=100, attachment_id=11):
        return await self.store.add_yaml(
            self.key, filename=filename, original_name=filename, content=YAML, uploader_id=7,
            source_message_id=message_id, source_attachment_id=attachment_id,
            slots=["Offline"], games=["APQuest"], document_count=1,
        )

    def message(self):
        message = Mock(spec=discord.Message)
        message.id = 100
        message.guild = self.thread.guild
        message.channel = self.thread
        message.author = SimpleNamespace(id=7, bot=False, mention="<@7>")
        message.attachments = [SimpleNamespace(id=11, filename="player.yaml", read=AsyncMock(return_value=YAML))]
        message.message_snapshots = []
        message.reactions = [SimpleNamespace(emoji="✅", me=True)]
        message.add_reaction = AsyncMock()
        message.remove_reaction = AsyncMock()
        return message

    async def test_mailbox_removal_clears_check_and_cannot_return_from_history(self):
        await self.add_yaml()
        message = self.message()
        self.thread.fetch_message.return_value = message
        record = self.store.yaml_records(self.key)[0]
        request_id = submit_action(self.config.data_dir, "remove_input", self.key,
                                   kind="yaml", filename=record.filename, expected_sha256=record.sha256)
        self.assertIsNone(read_result(self.config.data_dir, request_id))
        await app.process_panel_actions_once()
        self.assertTrue(read_result(self.config.data_dir, request_id)["ok"])
        self.assertFalse(self.store.yaml_records(self.key))
        message.remove_reaction.assert_awaited_once()
        self.assertEqual(await app.process_message_attachments(message), 0)
        message.attachments[0].read.assert_not_awaited()
        self.assertFalse(self.store.yaml_records(self.key))
        # A second poll cannot repeat the operation.
        self.refresh.reset_mock()
        await app.process_panel_actions_once()
        self.refresh.assert_not_awaited()

    async def test_changed_selection_fails_without_removing_file(self):
        await self.add_yaml()
        request_id = submit_action(self.config.data_dir, "remove_input", self.key,
                                   kind="yaml", filename="player.yaml", expected_sha256="a" * 64)
        with self.assertLogs(app.log, level="WARNING"):
            await app.process_panel_actions_once()
        self.assertFalse(read_result(self.config.data_dir, request_id)["ok"])
        self.assertTrue(self.store.yaml_path(self.key, "player.yaml").exists())

    async def test_active_generation_rejects_file_removal(self):
        await self.add_yaml()
        self.engine.is_generating.return_value = True
        request_id = submit_action(self.config.data_dir, "remove_input", self.key,
                                   kind="yaml", filename="player.yaml")
        with self.assertLogs(app.log, level="WARNING"):
            await app.process_panel_actions_once()
        self.assertFalse(read_result(self.config.data_dir, request_id)["ok"])
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)

    async def test_missing_discord_thread_does_not_block_local_mutation(self):
        await self.add_yaml()
        app._panel_action_thread.return_value = None
        result = await app.apply_panel_action({"action": "remove_input", "key": self.key,
                                               "kind": "yaml", "filename": "player.yaml"})
        self.assertIn("eliminado", result)
        self.assertFalse(self.store.yaml_records(self.key))

    async def test_bulk_deletion_is_scoped_and_single_event_idempotent(self):
        await self.add_yaml()
        await self.add_yaml("second.yaml", 200, 22)
        await app.on_raw_message_delete(SimpleNamespace(guild_id=999, channel_id=456, message_id=100))
        self.assertEqual(len(self.store.yaml_records(self.key)), 2)
        await app.on_raw_bulk_message_delete(SimpleNamespace(guild_id=123, channel_id=456, message_ids={100, 200}))
        self.assertFalse(self.store.yaml_records(self.key))
        self.thread.send.assert_awaited_once()
        await app.on_raw_message_delete(SimpleNamespace(guild_id=123, channel_id=456, message_id=100))
        self.thread.send.assert_awaited_once()

    async def test_offline_reconciliation_preserves_files_on_forbidden(self):
        await self.add_yaml()
        self.thread.fetch_message.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="offline"), {"code": 50013, "message": "offline"})
        self.assertEqual(await app.reconcile_linked_uploads(self.thread, self.key), (0, 0))
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)

    async def test_session_deletion_cancels_upload_and_preserves_shared_files(self):
        await self.add_yaml()
        room = HostedRoom("https://example.invalid/seed/a", "https://example.invalid/room/a", "example.invalid:1234", 1)
        self.webhost.save_room(self.key, room)
        credential = self.config.data_dir / ".archipelago-webhost-session.json"
        credential.write_text("offline shared credential fixture")
        started = asyncio.Event()
        stopped = asyncio.Event()
        async def uploading():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()
        task = asyncio.create_task(uploading())
        await started.wait()
        app._generation_tasks[self.key] = task
        request_id = submit_action(self.config.data_dir, "delete_session", self.key)
        await app.process_panel_actions_once()
        self.assertTrue(read_result(self.config.data_dir, request_id)["ok"])
        self.assertTrue(stopped.is_set())
        self.assertTrue(task.cancelled())
        self.assertFalse(self.store.session_dir(self.key).exists())
        self.assertTrue(credential.exists())
        with self.assertRaises(StateError):
            self.store.save(self.key, self.store._default())

    async def ready_session(self):
        await self.add_yaml()
        archive = self.store.output_dir(self.key)/'old-seed.zip'
        archive.write_bytes(b'old generated seed')
        self.store.set_generation(self.key, archive=archive, seed_name='old')
        room = HostedRoom('https://example.invalid/seed/old', 'https://example.invalid/room/old',
                          'example.invalid:1234', 1)
        self.webhost.save_room(self.key, room)
        self.webhost.save_room_log_offset(self.key, 42)
        self.store.hint_catalog_path(self.key).write_text('{"old":"hints"}')
        self.store.set_ui(self.key, panel_message_id='88', ready_message_id=200, ready_room_url=room.room_url,
                          starting_message_id=201, starting_room_url=room.room_url,
                          tracker_url='https://example.invalid/tracker/old')
        async def history():
            for message in self.notices:
                yield message
        self.notices = []
        self.thread.history.side_effect = lambda **kwargs: history()
        return room

    @staticmethod
    def notice(message_id, content, author_id=999):
        message = Mock(spec=discord.Message)
        message.id, message.content = message_id, content
        message.author = SimpleNamespace(id=author_id)
        message.attachments, message.embeds = [], []
        message.delete = AsyncMock()
        return message

    async def test_reset_through_mailbox_cleans_room_notices_but_keeps_uploads_and_panel(self):
        room = await self.ready_session()
        records = self.store.yaml_records(self.key)
        self.notices = [self.notice(200, 'Listo '+room.room_url), self.notice(201, 'Iniciando '+room.room_url),
                        self.notice(202, 'Aviso antiguo sin ID '+room.seed_url),
                        self.notice(203, 'https://example.invalid/tracker/old'),
                        self.notice(88, room.room_url),  # reusable pinned panel
                        self.notice(100, room.room_url),  # original upload, even if posted by a bot
                        self.notice(204, room.room_url, author_id=7),
                        self.notice(205, room.room_url, author_id=998),
                        self.notice(206, 'Texto de preparación sin conexión')]
        stopping = [asyncio.Event(), asyncio.Event()]
        async def monitor(stopped):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        app.room_monitor_tasks[self.key] = asyncio.create_task(monitor(stopping[0]))
        app.hint_catalog_tasks[self.key] = asyncio.create_task(monitor(stopping[1]))
        await asyncio.sleep(0)
        app._recent_hints[self.key] = {('old',): 1}
        app._hint_catalog_failures[self.key] = (99, 'old failure')
        app._event_generation_progress[self.key] = (100, 'old')
        app.pending_release_actors[(self.key, 'Offline')] = (7, 1)
        app.recent_goals[(self.key, 'Offline')] = 1
        request_id = submit_action(self.config.data_dir, 'reset_session', self.key)
        await app.process_panel_actions_once()
        result = read_result(self.config.data_dir, request_id)
        self.assertTrue(result['ok'], result)
        self.assertIn('en preparación', result['message'])
        self.assertNotIn('No pude', result['message'])
        self.assertTrue(all(event.is_set() for event in stopping))
        self.assertEqual(self.store.yaml_records(self.key), records)
        self.assertEqual(self.store.yaml_path(self.key, 'player.yaml').read_bytes(), YAML)
        self.assertIsNone(self.webhost.load_room(self.key))
        self.assertIsNone(self.webhost.load_room_log_offset(self.key))
        self.assertIsNone(self.store.generated_archive(self.key))
        self.assertFalse(self.store.hint_catalog_path(self.key).exists())
        self.assertFalse(self.store.is_deleted(self.key))
        self.assertNotIn(self.key, app._cleaning_sessions)
        for message in self.notices[:4]:
            message.delete.assert_awaited_once()
        for message in self.notices[4:]:
            message.delete.assert_not_awaited()
        self.thread.get_partial_message.assert_called_with(88)
        self.thread.get_partial_message.return_value.edit.assert_awaited_once_with(content=None, attachments=[])
        self.refresh.assert_awaited_once_with(self.thread, self.key)
        embed, view = app.session_panel_payload(self.key)
        self.assertIn('preparación', embed.title)
        self.assertIsNotNone(view)
        self.assertNotIn(room.room_url, str(embed.to_dict()))
        self.assertNotIn('tracker_url', self.store.ui(self.key))
        for mapping in (app._recent_hints, app._hint_catalog_failures, app._event_generation_progress):
            self.assertNotIn(self.key, mapping)
        self.assertFalse(app.pending_release_actors)
        self.assertFalse(app.recent_goals)
        # An old delayed 100% check cannot remove the newly prepared inputs.
        self.assertFalse(await app.delete_local_session(self.key, reason='old tracker', expected_room_url=room.room_url))
        self.assertTrue(self.store.exists(self.key))
        # This key remains usable for hosting the next generation.
        self.webhost.save_room(self.key, HostedRoom(room.seed_url, 'https://example.invalid/room/new', room.address, 2))
        self.assertTrue(self.webhost.load_room(self.key).room_url.endswith('/new'))

    async def test_reset_rejects_running_generator_and_pending_upload_without_changing_files(self):
        room = await self.ready_session()
        self.engine.is_generating.return_value = True
        with self.assertRaisesRegex(StateError, 'Detén la generación'):
            await app.apply_panel_action({'action': 'reset_session', 'key': self.key})
        self.engine.is_generating.return_value = False
        task = asyncio.create_task(asyncio.Event().wait())
        app._generation_tasks[self.key] = task
        try:
            with self.assertRaisesRegex(StateError, 'termine la subida'):
                await app.apply_panel_action({'action': 'reset_session', 'key': self.key})
            self.assertFalse(task.done())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.webhost.load_room(self.key), room)
        self.assertTrue(self.store.generated_archive(self.key).exists())
        self.engine.cancel.assert_not_awaited()

    async def test_discord_permission_failure_reports_partial_cleanup_without_losing_inputs(self):
        await self.ready_session()
        denied = discord.Forbidden(SimpleNamespace(status=403, reason='offline'), {'code': 50013, 'message': 'offline'})
        self.thread.history.side_effect = denied
        self.thread.fetch_message.side_effect = denied
        self.thread.get_partial_message.return_value.edit.side_effect = denied
        request_id = submit_action(self.config.data_dir, 'reset_session', self.key)
        with self.assertLogs(app.log, level='WARNING'):
            await app.process_panel_actions_once()
        result = read_result(self.config.data_dir, request_id)
        self.assertTrue(result['ok'], result)
        self.assertIn('No pude limpiar o actualizar', result['message'])
        self.assertIsNone(self.webhost.load_room(self.key))
        self.assertEqual(self.store.yaml_path(self.key, 'player.yaml').read_bytes(), YAML)

    async def test_reset_file_failure_reports_failure_and_restores_room_monitor(self):
        room = await self.ready_session()
        request_id = submit_action(self.config.data_dir, 'reset_session', self.key)
        with patch.object(self.store, '_remove_generation_files', side_effect=PermissionError('locked output')), \
                patch.object(app, 'ensure_room_monitor') as restart, self.assertLogs(app.log, level='WARNING'):
            await app.process_panel_actions_once()
        self.assertFalse(read_result(self.config.data_dir, request_id)['ok'])
        self.assertEqual(self.webhost.load_room(self.key), room)
        self.assertEqual(self.store.yaml_path(self.key, 'player.yaml').read_bytes(), YAML)
        restart.assert_called_once_with(self.thread, self.key)
        self.assertNotIn(self.key, app._cleaning_sessions)

    async def test_reset_removes_current_gameplay_notices_but_keeps_other_conversation(self):
        await self.ready_session()
        self.store.set_ui(self.key, ready_message_id=None, starting_message_id=None)
        self.notices = [self.notice(300, '🎯 Offline ha realizado goal.'),
                        self.notice(301, '💡 **Hint** del slot Offline'),
                        self.notice(302, '🏖️ Offline ha hecho un Sandy'),
                        self.notice(303, '✅ YAML aceptado'),
                        self.notice(304, '💡 un comentario de otra persona', author_id=7)]
        await app.reset_session_to_preparation(self.key)
        for message in self.notices[:3]:
            message.delete.assert_awaited_once()
        for message in self.notices[3:]:
            message.delete.assert_not_awaited()

    async def test_old_room_command_cannot_restore_tracker_after_reset_during_http(self):
        room = await self.ready_session()
        self.store.set_ui(self.key, tracker_url=None)
        async def delayed_tracker(key):
            await app.reset_session_to_preparation(key)
            return 'https://example.invalid/tracker/old'
        interaction = SimpleNamespace(channel=self.thread, guild_id=123,
                                      response=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(self.webhost, 'get_tracker_url', side_effect=delayed_tracker):
            await app.seed_room.callback(interaction)
        self.assertIsNone(self.webhost.load_room(self.key))
        self.assertNotIn('tracker_url', self.store.ui(self.key))
        text = interaction.response.send_message.await_args.args[0]
        self.assertIn('volvió a preparación', text)
        self.assertNotIn(room.room_url, text)

    async def test_old_participation_button_cannot_recreate_session_after_restart(self):
        await app.delete_local_session(self.key, reason="offline test")
        # A fresh process has no in-memory tombstones. The missing session must
        # still prevent the old Discord button from creating an empty state.
        fresh_store = SessionStore(self.config)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=7), response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(app, "store", fresh_store), patch.object(app.EventParticipationView, "_thread", AsyncMock(return_value=self.thread)):
            view = app.EventParticipationView()
            await view.join.callback(interaction)
        self.assertFalse(fresh_store.exists(self.key))
        self.assertFalse(fresh_store.session_dir(self.key).exists())
        self.assertIn("ya no se gestiona", interaction.followup.send.await_args.args[0])


if __name__ == "__main__":
    unittest.main()

"""Attachment acknowledgements using local files and mocked Discord only."""
from __future__ import annotations

from dataclasses import replace
import importlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile

import discord

from storage import SessionStore


with tempfile.TemporaryDirectory(prefix="darwin-attachments-import-") as _root:
    with patch.dict(os.environ, {
        "DISCORD_TOKEN": "offline-attachment-test-token", "DATA_DIR": _root,
        "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
        "ARCHIPELAGO_LOBBY_CHANNEL_ID": "",
    }):
        app = importlib.import_module("bot")


YAML = b"name: OfflinePlayer\ngame: APQuest\nAPQuest: {}\n"


def apworld():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("fake_world/__init__.py", "# No code is imported during ingestion.\n")
        archive.writestr("fake_world/archipelago.json", json.dumps({
            "game": "Offline Test Game", "world_version": "1.0.0", "minimum_ap_version": "0.6.8",
        }))
    return out.getvalue()


def error(kind, status, code):
    return kind(SimpleNamespace(status=status, reason="offline test"), {"code": code, "message": "offline"})


class AttachmentChecksTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-attachment-checks-")
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.config = replace(app.config, data_dir=self.data)
        self.store = SessionStore(self.config)
        self.key = "123-456"
        self.store.save(self.key, self.store._default())
        self.thread = Mock(spec=discord.Thread)
        self.thread.id = 456
        self.thread.guild = SimpleNamespace(id=123)
        self.thread.send = AsyncMock()
        self.thread.fetch_message = AsyncMock()
        self.refresh = AsyncMock()
        self.invalidate = AsyncMock()
        self.patch = patch.multiple(
            app, config=self.config, store=self.store,
            bot=SimpleNamespace(user=SimpleNamespace(id=999)),
            refresh_panel=self.refresh, invalidate_remote_room=self.invalidate,
            _cleaning_sessions=set(), _attachment_feedback_warnings=set(),
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.block_http = patch("aiohttp.ClientSession", side_effect=AssertionError("No live HTTP in attachment tests"))
        self.block_http.start()
        self.addCleanup(self.block_http.stop)

    def attachment(self, attachment_id=11, filename="player.yaml", content=YAML):
        return SimpleNamespace(id=attachment_id, filename=filename, read=AsyncMock(return_value=content))

    def message(self, *attachments, message_id=100, snapshots=(), own_check=False):
        message = Mock(spec=discord.Message)
        message.id = message_id
        message.channel = self.thread
        message.guild = self.thread.guild
        message.author = SimpleNamespace(bot=False, id=7, mention="<@7>")
        message.attachments = list(attachments)
        message.message_snapshots = list(snapshots)
        message.reactions = [SimpleNamespace(emoji="✅", me=True)] if own_check else []
        message.add_reaction = AsyncMock()
        message.remove_reaction = AsyncMock()
        message.add_reaction.side_effect = lambda emoji: None
        return message

    def history(self, messages):
        async def generate(**kwargs):
            for message in messages:
                after = kwargs.get("after")
                if after is None or message.id > after.id:
                    yield message
        self.thread.history = Mock(side_effect=generate)

    async def test_yaml_saved_and_marked_even_if_panel_refresh_fails(self):
        attachment = self.attachment()
        message = self.message(attachment)
        self.refresh.side_effect = RuntimeError("offline panel failure")

        with self.assertLogs(app.log, level="WARNING"):
            self.assertEqual(await app.process_message_attachments(message), 1)

        self.assertEqual(self.store.yaml_path(self.key, "player.yaml").read_bytes(), YAML)
        message.add_reaction.assert_awaited_once_with("✅")
        self.invalidate.assert_awaited_once_with(self.key)

    async def test_forwarded_apworld_is_marked_and_saved_once_without_changing_bytes(self):
        content = apworld()
        attachment = self.attachment(12, "release-v1.apworld", content)
        message = self.message(attachment, snapshots=(SimpleNamespace(attachments=[attachment]),))
        # First occurrence is forwarded, exercising unassigned ownership.
        message.attachments = []
        message.message_snapshots = [SimpleNamespace(attachments=[attachment, attachment])]

        self.assertEqual(await app.process_message_attachments(message), 1)

        records = self.store.apworld_records(self.key)
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0].owner_id)
        self.assertEqual(self.store.apworld_path(self.key, records[0].filename).read_bytes(), content)
        attachment.read.assert_awaited_once()
        message.add_reaction.assert_awaited_once_with("✅")

    async def test_silent_history_import_still_adds_check_without_text_notices(self):
        message = self.message(self.attachment())

        self.assertEqual(await app.process_message_attachments(message, silent=True, refresh=False), 1)

        message.add_reaction.assert_awaited_once_with("✅")
        self.thread.send.assert_not_awaited()
        self.refresh.assert_not_awaited()

    async def test_registered_attachment_is_marked_without_downloading_again(self):
        attachment = self.attachment()
        message = self.message(attachment)
        await app.process_message_attachments(message, refresh=False)
        attachment.read.reset_mock()
        message.add_reaction.reset_mock()
        self.invalidate.reset_mock()

        self.assertEqual(await app.process_message_attachments(message, silent=True), 0)

        attachment.read.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with("✅")
        self.invalidate.assert_not_awaited()

    async def test_existing_own_check_does_not_make_an_extra_request(self):
        attachment = self.attachment()
        message = self.message(attachment)
        await app.process_message_attachments(message, refresh=False)
        message.add_reaction.reset_mock()
        message.reactions = [SimpleNamespace(emoji="✅", me=True)]

        await app.process_message_attachments(message, silent=True)

        message.add_reaction.assert_not_awaited()

    async def test_partial_message_keeps_valid_file_but_not_a_success_check(self):
        good = self.attachment()
        invalid = self.attachment(12, "broken.yml", b"[invalid: yaml")
        message = self.message(good, invalid, own_check=True)

        self.assertEqual(await app.process_message_attachments(message), 1)

        self.assertEqual(len(self.store.yaml_records(self.key)), 1)
        message.add_reaction.assert_not_awaited()
        message.remove_reaction.assert_awaited_once_with("✅", app.bot.user)
        self.thread.send.assert_awaited_once()
        self.assertIn("broken.yml", self.thread.send.call_args.args[0])

    async def test_missing_local_copy_is_not_marked_or_silently_reimported(self):
        attachment = self.attachment()
        message = self.message(attachment)
        await app.process_message_attachments(message, refresh=False)
        self.store.yaml_path(self.key, "player.yaml").unlink()
        attachment.read.reset_mock()
        message.add_reaction.reset_mock()

        self.assertEqual(await app.process_message_attachments(message), 0)

        message.add_reaction.assert_not_awaited()
        attachment.read.assert_not_awaited()
        self.thread.send.assert_awaited_once()

    async def test_duplicate_from_another_message_is_checked_and_repaired_by_alias_without_bytes(self):
        original = self.message(self.attachment())
        await app.process_message_attachments(original, refresh=False)
        duplicate_attachment = self.attachment(20)
        duplicate = self.message(duplicate_attachment, message_id=200)

        self.assertEqual(await app.process_message_attachments(duplicate, refresh=False), 0)

        duplicate.add_reaction.assert_awaited_once_with("✅")
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)
        self.thread.send.assert_not_awaited()
        duplicate_attachment.read.reset_mock()
        duplicate.add_reaction.reset_mock()
        self.thread.fetch_message.side_effect = {100: original, 200: duplicate}.__getitem__

        await app.repair_saved_attachment_checks(self.thread, self.key)

        duplicate_attachment.read.assert_not_awaited()
        duplicate.add_reaction.assert_awaited_once_with("✅")

    async def test_two_identical_attachments_in_one_message_keep_their_check_on_repair(self):
        first, duplicate = self.attachment(), self.attachment(12)
        message = self.message(first, duplicate)
        self.assertEqual(await app.process_message_attachments(message, refresh=False), 1)
        message.add_reaction.reset_mock()
        first.read.reset_mock()
        duplicate.read.reset_mock()
        self.thread.fetch_message.return_value = message

        await app.repair_saved_attachment_checks(self.thread, self.key)

        message.add_reaction.assert_awaited_once_with("✅")
        message.remove_reaction.assert_not_awaited()
        first.read.assert_not_awaited()
        duplicate.read.assert_not_awaited()

    async def test_legacy_apworld_without_source_ids_is_checked_then_repair_uses_metadata_only(self):
        content = apworld()
        await app.add_apworld_bytes(self.thread, self.key, filename="old.apworld", content=content, uploader_id=7)
        attachment = self.attachment(12, "renamed.apworld", content)
        message = self.message(attachment)
        self.assertEqual(await app.process_message_attachments(message, silent=True, refresh=False), 0)
        self.assertEqual(len(self.store.apworld_records(self.key)), 1)
        message.add_reaction.assert_awaited_once_with("✅")
        attachment.read.reset_mock()
        message.add_reaction.reset_mock()
        self.thread.fetch_message.return_value = message

        await app.repair_saved_attachment_checks(self.thread, self.key)

        attachment.read.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with("✅")

    async def test_recovery_repairs_older_checks_even_when_history_cursor_has_passed_them(self):
        attachment = self.attachment()
        message = self.message(attachment)
        await app.process_message_attachments(message, refresh=False)
        self.store.set_ui(self.key, history_scan_message_id=999)
        self.history([])
        self.thread.fetch_message.return_value = message
        attachment.read.reset_mock()
        message.add_reaction.reset_mock()

        self.assertEqual(await app.recover_session_history(self.thread, self.key), 0)

        self.assertEqual(self.thread.history.call_args.kwargs["after"].id, 999)
        self.thread.fetch_message.assert_awaited_once_with(100)
        attachment.read.assert_not_awaited()
        message.add_reaction.assert_awaited_once_with("✅")
        self.thread.send.assert_not_awaited()

    async def test_recovery_does_not_repeat_a_download_or_fetch_for_new_history_message(self):
        attachment = self.attachment()
        message = self.message(attachment)
        self.history([message])

        self.assertEqual(await app.recover_session_history(self.thread, self.key), 1)

        attachment.read.assert_awaited_once()
        message.add_reaction.assert_awaited_once_with("✅")
        self.thread.fetch_message.assert_not_awaited()

    async def test_permission_failure_is_visible_once_and_retained_for_retry(self):
        message = self.message(self.attachment())
        message.add_reaction.side_effect = error(discord.Forbidden, 403, 50013)

        with self.assertLogs(app.log, level="WARNING") as logs:
            await app.process_message_attachments(message, refresh=False)
            await app.process_message_attachments(message, refresh=False)

        self.assertEqual(len(logs.records), 1)
        self.assertIn("Añadir reacciones", logs.output[0])
        self.assertEqual(self.store.ui(self.key)["attachment_check_retry_message_ids"], [100])
        self.assertTrue(self.store.yaml_path(self.key, "player.yaml").is_file())
        message.add_reaction.side_effect = None
        self.thread.fetch_message.return_value = message

        await app.repair_saved_attachment_checks(self.thread, self.key)

        self.assertEqual(self.store.ui(self.key)["attachment_check_retry_message_ids"], [])

    async def test_history_permission_failure_is_not_silently_swallowed_or_spammed(self):
        async def denied(**kwargs):
            raise error(discord.Forbidden, 403, 50013)
            yield  # async generator, matching Thread.history
        self.thread.history = denied

        with self.assertLogs(app.log, level="WARNING") as logs:
            await app.recover_session_history(self.thread, self.key)
            await app.recover_session_history(self.thread, self.key)

        self.assertEqual(len(logs.records), 1)
        self.assertIn("historial", logs.output[0])

    async def test_confirmed_deleted_message_removes_its_saved_input(self):
        message = self.message(self.attachment())
        await app.process_message_attachments(message, refresh=False)
        self.thread.fetch_message.side_effect = error(discord.NotFound, 404, 10008)

        await app.repair_saved_attachment_checks(self.thread, self.key)

        self.assertFalse(self.store.yaml_path(self.key, "player.yaml").is_file())
        self.assertFalse(self.store.yaml_records(self.key))

    async def test_lost_forward_snapshot_can_still_acknowledge_its_preserved_file(self):
        message = self.message(snapshots=[SimpleNamespace(attachments=[self.attachment()])])
        await app.process_message_attachments(message, refresh=False)
        message.message_snapshots = []
        message.add_reaction.reset_mock()
        self.thread.fetch_message.return_value = message

        await app.repair_saved_attachment_checks(self.thread, self.key)

        message.add_reaction.assert_awaited_once_with("✅")
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)

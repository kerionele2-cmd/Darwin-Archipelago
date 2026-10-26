"""Discord deletions racing real saved inputs and paused attachment downloads."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord

from tests import test_attachment_checks as attachments


app = attachments.app


class DeletedMessageRacesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = attachments.AttachmentChecksTests(
            methodName="test_yaml_saved_and_marked_even_if_panel_refresh_fails",
        )
        # Reuse the attachment builders, but register their cleanups on this
        # running IsolatedAsyncioTestCase rather than an unstarted test runner.
        self.fixture.addCleanup = self.addCleanup
        self.fixture.setUp()

    async def _delete_during_download(self, *, first_saved: bool):
        fixture = self.fixture
        started, resume = asyncio.Event(), asyncio.Event()
        content = attachments.apworld() if first_saved else attachments.YAML

        async def downloading():
            started.set()
            await resume.wait()
            return content

        pending = fixture.attachment(
            12 if first_saved else 11,
            "second.apworld" if first_saved else "player.yaml",
            content,
        )
        pending.read = AsyncMock(side_effect=downloading)
        files = ([fixture.attachment(11, "first.yaml")] if first_saved else []) + [pending]
        message = fixture.message(*files, message_id=100)
        ingesting = asyncio.create_task(app.process_message_attachments(message, refresh=False))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            if first_saved:
                self.assertEqual([record.filename for record in fixture.store.yaml_records(fixture.key)], ["first.yaml"])
            await app.remove_linked_message_inputs(fixture.thread, fixture.key, {100}, notify=False)
        finally:
            resume.set()
            await asyncio.wait_for(ingesting, timeout=3)
        self.assertEqual(fixture.store.yaml_records(fixture.key), [])
        self.assertEqual(fixture.store.apworld_records(fixture.key), [])
        self.assertEqual(list((fixture.store.session_dir(fixture.key) / "Players").glob("*.yaml")), [])
        self.assertEqual(list((fixture.store.session_dir(fixture.key) / "APWorlds").glob("*.apworld")), [])
        message.add_reaction.assert_not_awaited()

    async def test_deleted_message_cannot_finish_importing_its_second_attachment(self):
        await self._delete_during_download(first_saved=True)

    async def test_delete_during_first_download_is_remembered_before_any_record_exists(self):
        await self._delete_during_download(first_saved=False)

    async def test_overlapping_deletions_do_not_drop_the_second_messages_files(self):
        fixture = self.fixture
        first = fixture.message(fixture.attachment(11, "first.yaml"), message_id=100)
        second = fixture.message(
            fixture.attachment(12, "second.yaml", attachments.YAML.replace(b"OfflinePlayer", b"SecondPlayer")),
            message_id=200,
        )
        await app.process_message_attachments(first, refresh=False)
        await app.process_message_attachments(second, refresh=False)
        self.assertEqual(len(fixture.store.yaml_records(fixture.key)), 2)
        stopping, resume = asyncio.Event(), asyncio.Event()
        calls = 0

        async def stop_pipeline(_key):
            nonlocal calls
            calls += 1
            if calls == 1:
                stopping.set()
                await resume.wait()
            return True

        with patch.object(app, "_stop_generation_pipeline", new=AsyncMock(side_effect=stop_pipeline)):
            deleting_first = asyncio.create_task(app.remove_linked_message_inputs(
                fixture.thread, fixture.key, {100}, notify=False,
            ))
            await asyncio.wait_for(stopping.wait(), timeout=3)
            deleting_second = asyncio.create_task(app.remove_linked_message_inputs(
                fixture.thread, fixture.key, {200}, notify=False,
            ))
            try:
                await asyncio.sleep(0)
            finally:
                resume.set()
                await asyncio.wait_for(asyncio.gather(deleting_first, deleting_second), timeout=3)
        self.assertEqual(fixture.store.yaml_records(fixture.key), [])
        self.assertEqual(list((fixture.store.session_dir(fixture.key) / "Players").glob("*.yaml")), [])

    async def test_history_repair_clears_duplicate_check_after_removing_its_missing_original(self):
        fixture = self.fixture
        original = fixture.message(fixture.attachment(11), message_id=100)
        duplicate_attachment = fixture.attachment(21)
        duplicate = fixture.message(duplicate_attachment, message_id=200)
        await app.process_message_attachments(original, refresh=False)
        await app.process_message_attachments(duplicate, refresh=False)
        duplicate.reactions = [SimpleNamespace(emoji="✅", me=True)]
        duplicate.add_reaction.reset_mock()
        duplicate.remove_reaction.reset_mock()
        duplicate_attachment.read.reset_mock()

        def fetch(message_id):
            if message_id == 100:
                raise attachments.error(discord.NotFound, 404, 10008)
            self.assertEqual(message_id, 200)
            return duplicate

        fixture.thread.fetch_message.side_effect = fetch
        await app.repair_saved_attachment_checks(fixture.thread, fixture.key)

        self.assertEqual(fixture.store.yaml_records(fixture.key), [])
        duplicate.add_reaction.assert_not_awaited()
        duplicate.remove_reaction.assert_awaited_with("✅", app.bot.user)
        duplicate_attachment.read.assert_not_awaited()
        self.assertEqual(fixture.store.suppressed_attachment_ids(fixture.key), {11, 21})


if __name__ == "__main__":
    unittest.main()

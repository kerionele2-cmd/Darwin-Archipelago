"""Recover participant uploads missed before a later message advanced history."""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile

import discord

from archipelago_webhost import ArchipelagoWebHost, HostedRoom
from storage import StateError
from tests import test_attachment_checks as attachments


app = attachments.app
DRAGU_ID = 8
ULTRAKILL_YAML = b"name: V2\ngame: ULTRAKILL\nULTRAKILL: {}\n"


def ultrakill_apworld() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("ultrakill/__init__.py", "# Offline fixture, never imported.\n")
        archive.writestr("ultrakill/archipelago.json", json.dumps({
            "game": "ULTRAKILL", "world_version": "1.0.0", "minimum_ap_version": "0.6.8",
        }))
    return buffer.getvalue()


class ParticipantHistoryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = attachments.AttachmentChecksTests(
            methodName="test_yaml_saved_and_marked_even_if_panel_refresh_fails",
        )
        self.fixture.addCleanup = self.addCleanup
        self.fixture.setUp()
        fixture = self.fixture
        fixture.store.create_event(
            fixture.key, creator_user_id=7, name="Offline participant recovery",
            start_unix=1700000000, timezone="UTC", duration_minutes=120,
            capacity=10, parent_channel_id=123, event_message_id=44,
        )
        self.webhost = ArchipelagoWebHost(fixture.config)
        self.engine = SimpleNamespace(is_generating=Mock(return_value=False))
        replacements = patch.multiple(
            app, webhost=self.webhost, engine=self.engine, _history_scan_locks={},
            _generation_starting=set(), _generation_tasks={},
        )
        replacements.start()
        self.addCleanup(replacements.stop)

    def participant_message(self, *files, message_id: int):
        message = self.fixture.message(*files, message_id=message_id)
        message.author = SimpleNamespace(bot=False, id=DRAGU_ID, mention=f"<@{DRAGU_ID}>")
        return message

    def interaction(self, user_id: int = 7):
        response = SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), is_done=Mock(return_value=False),
        )
        async def defer(**_options):
            response.is_done.return_value = True
        response.defer.side_effect = defer
        return SimpleNamespace(
            channel=self.fixture.thread, guild_id=123, user=SimpleNamespace(id=user_id),
            response=response, followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_unknown_old_uploads_are_recovered_without_redownloading_known_inputs(self):
        fixture = self.fixture
        await fixture.store.add_participant(fixture.key, DRAGU_ID)
        known_attachment = fixture.attachment(50, "other.yaml")
        known_message = fixture.message(known_attachment, message_id=5000)
        await app.process_message_attachments(known_message, refresh=False)
        self.assertEqual(fixture.store.ui(fixture.key)["history_scan_message_id"], 5000)
        known_attachment.read.reset_mock()

        yaml_attachment = fixture.attachment(11, "V2.yaml", ULTRAKILL_YAML)
        apworld_attachment = fixture.attachment(12, "ultrakill.apworld", ultrakill_apworld())
        old_yaml = self.participant_message(yaml_attachment, message_id=1000)
        old_world = self.participant_message(apworld_attachment, message_id=1001)
        messages = [old_yaml, old_world, known_message]
        fixture.history(messages)
        fixture.thread.fetch_message.side_effect = {message.id: message for message in messages}.__getitem__

        added = await app.recover_session_history(fixture.thread, fixture.key, full_scan=True)

        self.assertEqual(added, 2)
        player = next(person for person in app.session_input_status(fixture.key).people
                      if person.user_id == DRAGU_ID)
        self.assertFalse(player.missing_yaml)
        self.assertFalse(player.missing_apworlds)
        self.assertEqual([record.filename for record in player.yamls], ["V2.yaml"])
        self.assertEqual([record.game for record in player.owned_apworlds], ["ULTRAKILL"])
        yaml_attachment.read.assert_awaited_once()
        apworld_attachment.read.assert_awaited_once()
        known_attachment.read.assert_not_awaited()
        old_yaml.add_reaction.assert_awaited_once_with("✅")
        old_world.add_reaction.assert_awaited_once_with("✅")

        # Further recovery validates metadata and leaves the large APWorld alone.
        yaml_attachment.read.reset_mock()
        apworld_attachment.read.reset_mock()
        self.assertEqual(await app.recover_session_history(fixture.thread, fixture.key, full_scan=True), 0)
        yaml_attachment.read.assert_not_awaited()
        apworld_attachment.read.assert_not_awaited()
        known_attachment.read.assert_not_awaited()

    async def test_hosted_full_scan_preserves_saved_room_and_does_not_read_history(self):
        fixture = self.fixture
        room = HostedRoom(
            "https://example.invalid/seed/existing", "https://example.invalid/room/existing",
            "example.invalid:1234", 1.0,
        )
        self.webhost.save_room(fixture.key, room)
        fixture.history([self.participant_message(
            fixture.attachment(11, "V2.yaml", ULTRAKILL_YAML), message_id=1000,
        )])
        state_before = fixture.store.state_path(fixture.key).read_bytes()
        room_path = fixture.store.session_dir(fixture.key) / "hosted-room.json"
        room_before = room_path.read_bytes()

        self.assertEqual(await app.recover_session_history(
            fixture.thread, fixture.key, full_scan=True, strict=True,
        ), 0)

        fixture.thread.history.assert_not_called()
        self.assertEqual(fixture.store.state_path(fixture.key).read_bytes(), state_before)
        self.assertEqual(room_path.read_bytes(), room_before)
        self.assertEqual(self.webhost.load_room(fixture.key), room)
        self.assertFalse(fixture.store.yaml_records(fixture.key))

    async def test_strict_forbidden_is_reported_without_claiming_review_completed(self):
        fixture = self.fixture
        async def denied(**_options):
            raise attachments.error(discord.Forbidden, 403, 50013)
            yield  # Thread.history returns an asynchronous iterator.
        fixture.thread.history = Mock(side_effect=denied)
        with self.assertLogs(app.log, level="WARNING"):
            with self.assertRaisesRegex(StateError, "historial"):
                await app.recover_session_history(fixture.thread, fixture.key, full_scan=True, strict=True)

        interaction = self.interaction()
        await app.review_session_uploads(interaction)

        fixture.refresh.assert_not_awaited()
        self.assertFalse(fixture.store.yaml_records(fixture.key))
        self.assertNotIn("history_scan_message_id", fixture.store.ui(fixture.key))
        interaction.followup.send.assert_awaited_once()
        message = interaction.followup.send.await_args.args[0]
        self.assertIn("❌", message)
        self.assertIn("historial", message)
        self.assertNotIn("Revisión terminada", message)

    async def test_manual_review_recovers_uploads_marks_them_and_refreshes_panel(self):
        fixture = self.fixture
        await fixture.store.add_participant(fixture.key, DRAGU_ID)
        yaml_attachment = fixture.attachment(11, "V2.yaml", ULTRAKILL_YAML)
        world_attachment = fixture.attachment(12, "ultrakill.apworld", ultrakill_apworld())
        messages = [
            self.participant_message(yaml_attachment, message_id=1000),
            self.participant_message(world_attachment, message_id=1001),
        ]
        fixture.store.set_ui(fixture.key, history_scan_message_id=5000)
        fixture.history(messages)
        interaction = self.interaction()

        await app.review_session_uploads(interaction)

        fixture.refresh.assert_awaited_once_with(fixture.thread, fixture.key)
        for message in messages:
            message.add_reaction.assert_awaited_once_with("✅")
        owner = next(person for person in app.session_input_status(fixture.key).people
                     if person.user_id == DRAGU_ID)
        self.assertTrue(owner.ready)
        self.assertEqual([record.filename for record in owner.yamls], ["V2.yaml"])
        interaction.followup.send.assert_awaited_once()
        response = interaction.followup.send.await_args
        self.assertIn("2 archivo(s)", response.args[0])
        self.assertTrue(response.kwargs["ephemeral"])
        self.assertFalse(response.kwargs["allowed_mentions"].everyone)

    async def test_generate_recovers_missing_uploads_before_checking_participants(self):
        fixture = self.fixture
        await fixture.store.add_participant(fixture.key, DRAGU_ID)
        known = fixture.message(fixture.attachment(50, "other.yaml"), message_id=5000)
        await app.process_message_attachments(known, refresh=False)
        messages = [
            self.participant_message(fixture.attachment(11, "V2.yaml", ULTRAKILL_YAML), message_id=1000),
            self.participant_message(fixture.attachment(12, "ultrakill.apworld", ultrakill_apworld()), message_id=1001),
            known,
        ]
        fixture.store.set_ui(fixture.key, history_scan_message_id=5000)
        fixture.history(messages)
        fixture.thread.fetch_message.side_effect = {message.id: message for message in messages}.__getitem__
        panel = fixture.message(message_id=88)
        panel.edit = AsyncMock()
        entered = asyncio.Event()

        async def generate(*_args, **_options):
            participant = next(person for person in app.session_input_status(fixture.key).people
                               if person.user_id == DRAGU_ID)
            self.assertTrue(participant.ready)
            entered.set()
            await asyncio.Event().wait()

        self.engine.generate = AsyncMock(side_effect=generate)
        with patch.object(app, "generation_panel", AsyncMock(return_value=panel)), patch.object(app, "refresh_event_card", AsyncMock()):
            task = asyncio.create_task(app.run_generation(
                fixture.thread, fixture.key, panel=panel, interaction=None,
            ))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                self.engine.generate.assert_awaited_once()
                self.assertEqual(len(fixture.store.yaml_records(fixture.key)), 2)
                self.assertEqual(len(fixture.store.apworld_records(fixture.key)), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_review_rejects_non_organizer_and_busy_generation_before_scanning(self):
        fixture = self.fixture
        fixture.history([])
        for scenario in ("unauthorized", "running", "starting"):
            with self.subTest(scenario=scenario):
                self.engine.is_generating.return_value = scenario == "running"
                app._generation_starting.clear()
                if scenario == "starting":
                    app._generation_starting.add(fixture.key)
                interaction = self.interaction(DRAGU_ID if scenario == "unauthorized" else 7)
                await app.review_session_uploads(interaction)
                interaction.response.defer.assert_not_awaited()
                interaction.response.send_message.assert_awaited_once()
                self.assertIn("❌", interaction.response.send_message.await_args.args[0])
                interaction.followup.send.assert_not_awaited()
        fixture.thread.history.assert_not_called()
        fixture.refresh.assert_not_awaited()

    async def test_review_does_not_start_scanning_if_generation_starts_during_defer(self):
        fixture = self.fixture
        fixture.history([])
        started, resume = asyncio.Event(), asyncio.Event()
        interaction = self.interaction()
        async def deferred(**_options):
            started.set()
            await resume.wait()
            interaction.response.is_done.return_value = True
        interaction.response.defer.side_effect = deferred
        reviewing = asyncio.create_task(app.review_session_uploads(interaction))
        await asyncio.wait_for(started.wait(), timeout=3)
        self.engine.is_generating.return_value = True
        resume.set()
        await asyncio.wait_for(reviewing, timeout=3)

        fixture.thread.history.assert_not_called()
        fixture.refresh.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        self.assertIn("❌", interaction.followup.send.await_args.args[0])
        self.assertIn("generación", interaction.followup.send.await_args.args[0])


if __name__ == "__main__":
    unittest.main()

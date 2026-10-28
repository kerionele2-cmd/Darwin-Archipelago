"""A configured account manages every session without becoming its creator."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import importlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

import config as configuration
from storage import SessionStore, StateError


with tempfile.TemporaryDirectory(prefix="darwin-organizer-import-") as _directory:
    with patch.dict(os.environ, {
        "DISCORD_TOKEN": "offline-organizer-only", "DATA_DIR": _directory,
        "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
        "ARCHIPELAGO_LOBBY_CHANNEL_ID": "", "DISCORD_ADMIN_USER_ID": "",
    }):
        app = importlib.import_module("bot")


ADMIN_ID = 123456789012345678


class AdministratorConfigTests(unittest.TestCase):
    def test_blank_admin_does_not_grant_an_account_by_default(self):
        for raw in ("", " ", "\t\n"):
            with self.subTest(raw=raw):
                self.assertIsNone(configuration.parse_admin_user_id(raw))
        with patch.dict(os.environ, {"DISCORD_TOKEN": "offline-token"}, clear=True):
            self.assertIsNone(configuration.Config.from_env().discord_admin_user_id)

    def test_numeric_account_is_loaded_from_local_configuration(self):
        self.assertEqual(configuration.parse_admin_user_id(f" {ADMIN_ID} "), ADMIN_ID)
        self.assertEqual(configuration.parse_admin_user_id(str(2**64 - 1)), 2**64 - 1)
        with patch.dict(os.environ, {
            "DISCORD_TOKEN": "offline-token", "DISCORD_ADMIN_USER_ID": str(ADMIN_ID),
        }, clear=True):
            self.assertEqual(configuration.Config.from_env().discord_admin_user_id, ADMIN_ID)

    def test_names_mentions_non_ascii_and_out_of_range_ids_are_rejected(self):
        for raw in ("keiron", f"<@{ADMIN_ID}>", "-1", "0", "+7", "1.5", "１２３", "١٢٣", str(2**64)):
            with self.subTest(raw=raw):
                with self.assertRaises((ValueError, RuntimeError)):
                    configuration.parse_admin_user_id(raw)
        with patch.dict(os.environ, {
            "DISCORD_TOKEN": "offline-token", "DISCORD_ADMIN_USER_ID": "keiron",
        }, clear=True):
            with self.assertRaises((ValueError, RuntimeError)):
                configuration.Config.from_env()


class OrganizerPermissionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="darwin-organizer-")
        self.addCleanup(temporary.cleanup)
        self.config = replace(
            app.config, data_dir=Path(temporary.name) / "data", discord_admin_user_id=ADMIN_ID,
        )
        self.store = SessionStore(self.config)
        self.key = "123-456"
        self.other_key = "123-789"
        for key, creator in ((self.key, 7), (self.other_key, 17)):
            self.store.create_event(
                key, creator_user_id=creator, name="Offline permissions",
                start_unix=1700000000, timezone="UTC", duration_minutes=120,
                capacity=8, parent_channel_id=123, event_message_id=44,
            )
        self.thread = Mock(spec=discord.Thread)
        self.thread.id = 456
        self.thread.guild = SimpleNamespace(id=123)
        self.thread.remove_user = AsyncMock()
        self.thread.send = AsyncMock()
        self.engine = SimpleNamespace(
            cancel=AsyncMock(return_value=True), is_generating=Mock(return_value=True),
            hint_catalog=Mock(return_value=None),
        )
        self.client = SimpleNamespace(run=AsyncMock())
        replacements = patch.multiple(
            app, config=self.config, store=self.store, engine=self.engine,
            ap_client=self.client, webhost=SimpleNamespace(load_room=Mock(return_value=None)),
            refresh_panel=AsyncMock(), invalidate_remote_room=AsyncMock(),
            _cleaning_sessions=set(),
        )
        replacements.start()
        self.addCleanup(replacements.stop)
        block = patch("aiohttp.ClientSession", side_effect=AssertionError("No live HTTP in permission tests"))
        block.start()
        self.addCleanup(block.stop)

    def interaction(self, user_id=ADMIN_ID, *, slot="OrganizerSlot"):
        response = SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock(),
            is_done=Mock(return_value=False),
        )
        async def defer(**_options):
            response.is_done.return_value = True
        response.defer.side_effect = defer
        return SimpleNamespace(
            channel=self.thread, guild_id=123, user=SimpleNamespace(id=user_id),
            response=response, followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(), namespace=SimpleNamespace(slot=slot),
        )

    async def add_yaml(self, *, user_id=7, slot="OrganizerSlot"):
        filename = f"player-{user_id}.yaml"
        return await self.store.add_yaml(
            self.key, filename=filename, original_name=filename,
            content=f"name: {slot}\ngame: Offline Game\nOffline Game: {{}}\n".encode(),
            uploader_id=user_id, source_message_id=100 + user_id,
            source_attachment_id=200 + user_id, slots=[slot],
            games=["Offline Game"], document_count=1,
        )

    async def add_apworld(self, *, user_id=7):
        content = f"offline world fixture {user_id}".encode()
        filename = f"world-{user_id}.apworld"
        return await self.store.add_apworld(
            self.key, filename=filename, original_name=filename,
            content=content, uploader_id=user_id, source_message_id=300 + user_id,
            source_attachment_id=400 + user_id, game="Offline Game",
            world_version="1.0", package_root="offline",
            sha256=hashlib.sha256(content).hexdigest(),
        )

    def test_admin_manages_other_creators_without_rewriting_their_sessions(self):
        snapshots = {key: self.store.state_path(key).read_bytes() for key in (self.key, self.other_key)}
        for key, creator in ((self.key, 7), (self.other_key, 17)):
            self.assertTrue(app.is_organizer(key, ADMIN_ID))
            app.require_organizer(key, ADMIN_ID)
            self.assertTrue(app.is_organizer(key, creator))
            self.assertFalse(app.is_organizer(key, 8))
            with self.assertRaises(StateError):
                app.require_organizer(key, 8)
            self.assertEqual(self.store.event(key)["creator_user_id"], creator)
            self.assertNotIn(ADMIN_ID, self.store.event(key)["participants"])
            self.assertEqual(self.store.state_path(key).read_bytes(), snapshots[key])

    def test_without_configured_admin_only_original_creator_has_organizer_rights(self):
        with patch.object(app, "config", replace(self.config, discord_admin_user_id=None)):
            self.assertFalse(app.is_organizer(self.key, ADMIN_ID))
            self.assertTrue(app.is_organizer(self.key, 7))

    def test_invalid_identity_cannot_match_a_configured_account_or_creator(self):
        for user_id in (None, "keiron", "", 0, -1, f"<@{ADMIN_ID}>"):
            with self.subTest(user_id=user_id):
                self.assertFalse(app.is_organizer(self.key, user_id))

    def test_admin_cannot_authorize_unknown_eventless_or_cleaning_sessions(self):
        missing_key = "123-999"
        eventless_key = "123-888"
        self.store.save(eventless_key, self.store._default())
        for key in (missing_key, eventless_key):
            self.assertFalse(app.is_organizer(key, ADMIN_ID))
            with self.assertRaises(StateError):
                app.require_organizer(key, ADMIN_ID)
        self.assertFalse(self.store.session_dir(missing_key).exists())
        app._cleaning_sessions.add(self.key)
        self.assertFalse(app.is_organizer(self.key, ADMIN_ID))
        self.assertFalse(app.is_organizer(self.key, 7))

    async def test_old_generation_button_cannot_authorize_a_deleted_session(self):
        view = app.GenerationProgressView(self.key)
        await self.store.delete_session(self.key)
        interaction = self.interaction()

        await view.stop_generation.callback(interaction)

        self.assertFalse(app.is_organizer(self.key, ADMIN_ID))
        self.engine.is_generating.assert_not_called()
        self.engine.cancel.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        self.assertIn("❌", interaction.response.send_message.await_args.args[0])
        self.assertFalse(self.store.session_dir(self.key).exists())

    def test_retired_session_rejects_admin_even_while_state_file_remains(self):
        self.store.retire_session(self.key)
        self.assertTrue(self.store.exists(self.key))
        self.assertFalse(app.is_organizer(self.key, ADMIN_ID))
        self.assertFalse(app.is_organizer(self.key, 7))

    async def test_admin_can_remove_another_players_yaml_and_apworld(self):
        yaml_name = await self.add_yaml()
        apworld_name = await self.add_apworld()

        await app.seed_remove.callback(self.interaction(), yaml_name)
        await app.apworld_remove.callback(self.interaction(), apworld_name)

        self.assertFalse(self.store.yaml_records(self.key))
        self.assertFalse(self.store.apworld_records(self.key))
        self.assertEqual(app.invalidate_remote_room.await_count, 2)
        self.assertEqual(app.refresh_panel.await_count, 2)

    async def test_unconfigured_participant_cannot_remove_someone_elses_files(self):
        yaml_name = await self.add_yaml()
        apworld_name = await self.add_apworld()
        for command, filename in ((app.seed_remove, yaml_name), (app.apworld_remove, apworld_name)):
            interaction = self.interaction(8)
            await command.callback(interaction, filename)
            self.assertIn("❌", interaction.response.send_message.await_args.args[0])
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)
        self.assertEqual(len(self.store.apworld_records(self.key)), 1)
        app.invalidate_remote_room.assert_not_awaited()

    async def test_admin_clear_removes_all_players_inputs(self):
        await self.add_yaml()
        await self.add_yaml(user_id=8, slot="OtherSlot")
        await self.add_apworld(user_id=8)
        interaction = self.interaction()

        await app.seed_clear.callback(interaction)

        self.assertFalse(self.store.yaml_records(self.key))
        self.assertFalse(self.store.apworld_records(self.key))
        self.assertIn("2 YAML / 1 APWorld", interaction.response.send_message.await_args.args[0])
        self.assertEqual(self.store.event(self.key)["creator_user_id"], 7)

    async def test_release_lists_all_slots_for_admin_and_only_owned_slots_for_participant(self):
        await self.add_yaml()
        await self.add_yaml(user_id=8, slot="OtherSlot")
        admin_choices = await app.release_slot_ac(self.interaction(), "")
        participant_choices = await app.release_slot_ac(self.interaction(8), "")
        self.assertEqual({choice.value for choice in admin_choices}, {"OrganizerSlot", "OtherSlot"})
        self.assertEqual([choice.value for choice in participant_choices], ["OtherSlot"])
        interaction = self.interaction()

        await app.release_command.callback(interaction, "OtherSlot")

        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        self.assertIsInstance(confirmation, app.ReleaseConfirmView)
        self.assertEqual(confirmation.requester_id, ADMIN_ID)
        self.assertEqual(confirmation.slot, "OtherSlot")

    async def test_admin_does_not_gain_hints_from_other_players_slots(self):
        await self.add_yaml()
        interaction = self.interaction()

        self.assertEqual(await app.hint_slot_ac(interaction, ""), [])
        self.assertEqual(await app.hint_item_ac(interaction, ""), [])
        await app.hint_command.callback(interaction, "OrganizerSlot", "Other Ability")

        self.client.run.assert_not_awaited()
        self.engine.hint_catalog.assert_not_called()
        self.assertIn("❌", interaction.response.send_message.await_args.args[0])

    async def test_admin_leaving_keeps_every_other_players_inputs(self):
        await self.store.add_participant(self.key, ADMIN_ID)
        await self.add_yaml()
        await self.add_yaml(user_id=ADMIN_ID, slot="AdminSlot")
        await self.add_apworld()
        await self.add_apworld(user_id=ADMIN_ID)
        view = app.EventParticipationView()
        interaction = self.interaction()
        with patch.object(view, "_thread", AsyncMock(return_value=self.thread)):
            await view.leave.callback(interaction)

        self.assertEqual([record.uploader_id for record in self.store.yaml_records(self.key)], [7])
        self.assertEqual([record.uploader_id for record in self.store.apworld_records(self.key)], [7])
        self.assertNotIn(ADMIN_ID, self.store.event(self.key)["participants"])
        self.assertEqual(self.store.event(self.key)["creator_user_id"], 7)
        self.thread.remove_user.assert_awaited_once_with(interaction.user)


if __name__ == "__main__":
    unittest.main()

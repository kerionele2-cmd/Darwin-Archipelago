"""Hint suggestions build once, meet Discord's deadline, and retain slot ownership."""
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

from generation import GenerationError
from storage import SessionStore


with tempfile.TemporaryDirectory(prefix="darwin-hint-ac-import-") as _directory:
    with patch.dict(os.environ, {
        "DISCORD_TOKEN": "offline-hint-autocomplete-only", "DATA_DIR": _directory,
        "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
        "ARCHIPELAGO_LOBBY_CHANNEL_ID": "",
    }):
        app = importlib.import_module("bot")


CATALOG = {
    "catalog_version": 4,
    "slots": {
        "keironkun": {
            "game": "Offline Game", "items": [
                {"name": "Jump Ability", "category": "progression", "count": 1},
                {"name": "Coin", "category": "filler", "count": 3},
            ],
        },
        "OtherPlayer": {
            "game": "Offline Game", "items": [{"name": "Other Ability", "category": "useful"}],
        },
    },
}


class HintAutocompleteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="darwin-hint-ac-")
        self.addCleanup(temporary.cleanup)
        self.config = replace(app.config, data_dir=Path(temporary.name) / "data")
        self.store = SessionStore(self.config)
        self.key = "123-456"
        self.store.create_event(
            self.key, creator_user_id=7, name="Offline hints", start_unix=1700000000,
            timezone="UTC", duration_minutes=120, capacity=8, parent_channel_id=123,
            event_message_id=44,
        )
        await self.store.add_yaml(
            self.key, filename="player.yaml", original_name="player.yaml",
            content=b"name: keironkun\ngame: Offline Game\nOffline Game: {}\n",
            uploader_id=7, source_message_id=100, source_attachment_id=11,
            slots=["keironkun"], games=["Offline Game"], document_count=1,
        )
        self.archive = self.store.output_dir(self.key) / "seed.zip"
        self.archive.write_bytes(b"offline archive fixture; mocked reader never opens it")
        self.store.set_generation(self.key, archive=self.archive)
        self.catalog = None
        self.thread = SimpleNamespace(id=456)
        self.interaction = SimpleNamespace(
            user=SimpleNamespace(id=7), namespace=SimpleNamespace(slot="keironkun"),
        )
        self.engine = SimpleNamespace(
            hint_catalog=Mock(side_effect=lambda _key: self.catalog),
            build_hint_catalog=AsyncMock(side_effect=self.finish_catalog),
            is_generating=Mock(return_value=False),
        )
        replacements = patch.multiple(
            app, config=self.config, store=self.store, engine=self.engine,
            require_thread=Mock(return_value=(self.thread, self.key)), hint_catalog_tasks={},
            _hint_catalog_failures={}, _generation_starting=set(), _generation_tasks={},
        )
        replacements.start()
        self.addCleanup(replacements.stop)
        block = patch("aiohttp.ClientSession", side_effect=AssertionError("No live HTTP in hint tests"))
        block.start()
        self.addCleanup(block.stop)

    async def asyncTearDown(self):
        pending = list(app.hint_catalog_tasks.values())
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def finish_catalog(self, key, archive, *, force=False):
        self.assertEqual(key, self.key)
        self.assertEqual(archive, self.archive)
        await asyncio.sleep(0)
        self.catalog = CATALOG
        return CATALOG

    def command_interaction(self):
        response = SimpleNamespace(
            defer=AsyncMock(), send_message=AsyncMock(), is_done=Mock(return_value=False),
        )
        async def defer(**_options):
            response.is_done.return_value = True
        response.defer.side_effect = defer
        return SimpleNamespace(
            user=SimpleNamespace(id=7), response=response,
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_first_request_returns_real_items_when_reader_finishes_quickly(self):
        choices = await app.hint_item_ac(self.interaction, "")

        self.assertEqual([choice.value for choice in choices], ["Jump Ability", "Coin"])
        self.engine.build_hint_catalog.assert_awaited_once_with(self.key, self.archive)

    async def test_command_requires_explicit_slot_before_item(self):
        parameters = app.hint_command.parameters
        self.assertEqual([parameter.name for parameter in parameters], ["slot", "item"])
        self.assertTrue(all(parameter.required for parameter in parameters))

    async def test_missing_slot_has_no_suggestions_or_background_reader(self):
        self.interaction.namespace.slot = None
        self.catalog = CATALOG
        self.assertEqual(await app.hint_item_ac(self.interaction, ""), [])
        self.catalog = None
        self.assertEqual(await app.hint_item_ac(self.interaction, ""), [])
        self.assertFalse(app.hint_catalog_tasks)
        self.engine.build_hint_catalog.assert_not_awaited()

    async def test_concurrent_first_requests_share_the_same_build(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def build(key, archive):
            entered.set()
            await release.wait()
            return await self.finish_catalog(key, archive)

        self.engine.build_hint_catalog.side_effect = build
        first = asyncio.create_task(app.hint_item_ac(self.interaction, "jump"))
        second = asyncio.create_task(app.hint_item_ac(self.interaction, "coin"))
        await asyncio.wait_for(entered.wait(), timeout=3)
        release.set()
        first_choices, second_choices = await asyncio.wait_for(asyncio.gather(first, second), timeout=3)

        self.engine.build_hint_catalog.assert_awaited_once()
        self.assertEqual([choice.value for choice in first_choices], ["Jump Ability"])
        self.assertEqual([choice.value for choice in second_choices], ["Coin"])

    async def test_slow_reader_survives_autocomplete_timeout_and_populates_next_request(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def build(key, archive):
            entered.set()
            await release.wait()
            return await self.finish_catalog(key, archive)

        self.engine.build_hint_catalog.side_effect = build
        with patch.object(app, "HINT_AUTOCOMPLETE_WAIT_SECONDS", 0.01, create=True):
            choices = await app.hint_item_ac(self.interaction, "")
        await asyncio.wait_for(entered.wait(), timeout=3)
        shared = app.hint_catalog_tasks[self.key]
        self.assertEqual(choices, [])
        self.assertFalse(shared.done(), "An autocomplete timeout cancelled the shared reader")
        release.set()
        await asyncio.wait_for(shared, timeout=3)

        choices = await app.hint_item_ac(self.interaction, "jump")
        self.assertEqual([choice.value for choice in choices], ["Jump Ability"])
        self.engine.build_hint_catalog.assert_awaited_once()

    async def test_cached_slot_match_is_case_insensitive_and_filters_item_names(self):
        self.catalog = CATALOG
        self.interaction.namespace.slot = "KEIRONKUN"

        choices = await app.hint_item_ac(self.interaction, "JUmp")

        self.assertEqual([choice.value for choice in choices], ["Jump Ability"])
        self.engine.build_hint_catalog.assert_not_awaited()

    async def test_unowned_selected_slot_exposes_no_items_and_starts_no_reader(self):
        self.interaction.namespace.slot = "OtherPlayer"
        self.assertEqual(await app.hint_item_ac(self.interaction, ""), [])
        self.engine.build_hint_catalog.assert_not_awaited()
        self.catalog = CATALOG
        self.assertEqual(await app.hint_item_ac(self.interaction, ""), [])

    async def test_failed_reader_returns_no_placeholder_items(self):
        self.engine.build_hint_catalog.side_effect = GenerationError("Offline reader failed")
        with self.assertLogs(app.log, level="WARNING"):
            choices = await app.hint_item_ac(self.interaction, "")
            pending = list(app.hint_catalog_tasks.values())
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        self.assertEqual(choices, [])
        self.assertIsNone(self.catalog)
        self.engine.build_hint_catalog.assert_awaited_once()

    async def test_organizer_can_force_rebuild_an_existing_catalog(self):
        self.catalog = CATALOG
        interaction = self.command_interaction()

        await app.seed_hints.callback(interaction)

        self.engine.build_hint_catalog.assert_awaited_once_with(self.key, self.archive, force=True)
        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        reply = interaction.followup.send.await_args
        self.assertIn("Lista de objetos preparada", reply.args[0])
        self.assertTrue(reply.kwargs["ephemeral"])

    async def test_manual_rebuild_explains_missing_seed_archive_without_starting_reader(self):
        self.archive.unlink()
        interaction = self.command_interaction()

        await app.seed_hints.callback(interaction)

        self.engine.build_hint_catalog.assert_not_awaited()
        interaction.response.defer.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        reply = interaction.response.send_message.await_args.args[0]
        self.assertIn("ZIP generado", reply)
        self.assertIn("no crees otra sala", reply)
        self.assertNotIn("Lista de objetos preparada", reply)
        interaction.followup.send.assert_not_awaited()

    async def test_failed_forced_rebuild_does_not_report_old_cache_as_rebuilt(self):
        self.catalog = CATALOG
        self.engine.build_hint_catalog.side_effect = GenerationError("Offline forced rebuild failure")
        interaction = self.command_interaction()

        with self.assertLogs(app.log, level="WARNING"):
            await app.seed_hints.callback(interaction)

        self.assertIs(self.catalog, CATALOG)
        reply = interaction.followup.send.await_args.args[0]
        self.assertIn("❌", reply)
        self.assertIn("CMD / Consola", reply)
        self.assertNotIn("Lista de objetos preparada", reply)

    async def test_failure_backoff_avoids_repeated_builds_and_manual_rebuild_can_recover(self):
        self.engine.build_hint_catalog.side_effect = GenerationError("Offline reader failed")
        with self.assertLogs(app.log, level="WARNING"):
            self.assertEqual(await app.hint_item_ac(self.interaction, ""), [])
        self.assertEqual(await app.hint_item_ac(self.interaction, "jump"), [])
        self.assertEqual(await app.hint_item_ac(self.interaction, "coin"), [])
        self.engine.build_hint_catalog.assert_awaited_once()

        self.engine.build_hint_catalog.side_effect = self.finish_catalog
        interaction = self.command_interaction()
        await app.seed_hints.callback(interaction)

        self.assertEqual(self.engine.build_hint_catalog.await_count, 2)
        self.assertEqual(self.engine.build_hint_catalog.await_args.kwargs, {"force": True})
        self.assertNotIn(self.key, app._hint_catalog_failures)
        self.assertEqual([choice.value for choice in await app.hint_item_ac(self.interaction, "jump")], ["Jump Ability"])


if __name__ == "__main__":
    unittest.main()

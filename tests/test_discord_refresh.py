"""Avoid duplicate Discord edits while preserving visible changes and controls."""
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
from discord.components import _component_factory

from archipelago_webhost import ArchipelagoWebHost
from storage import SessionStore


with tempfile.TemporaryDirectory() as _directory:
    with patch.dict(os.environ, {"DISCORD_TOKEN": "offline-refresh-only", "DATA_DIR": _directory,
                              "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
                              "ARCHIPELAGO_LOBBY_CHANNEL_ID": ""}):
        app = importlib.import_module("bot")


class DiscordRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        config = replace(app.config, data_dir=Path(temporary.name))
        self.store = SessionStore(config)
        self.key = "123-456"
        self.store.create_event(self.key, creator_user_id=7, name="Offline refresh",
                                start_unix=1700000000, timezone="UTC", duration_minutes=120,
                                capacity=8, parent_channel_id=123, event_message_id=44)
        self.thread = Mock(spec=discord.Thread)
        self.parent = Mock(spec=discord.TextChannel)
        self.message = Mock(spec=discord.Message)
        self.message.embeds = []
        self.message.components = []
        self.message.edit = AsyncMock(side_effect=self.apply_edit)
        self.parent.fetch_message = AsyncMock(return_value=self.message)
        self.panel = AsyncMock(return_value=self.message)
        changes = patch.multiple(
            app, store=self.store, webhost=ArchipelagoWebHost(config),
            bot=SimpleNamespace(get_channel=lambda _id: self.parent),
            _message_refresh_locks={}, _event_generation_progress={},
        )
        changes.start()
        self.addCleanup(changes.stop)
        block = patch("aiohttp.ClientSession", side_effect=AssertionError("No live Discord"))
        block.start()
        self.addCleanup(block.stop)

    def apply_edit(self, *, embed, view, **kwargs):
        # Parse the view as an actual API message response, including Discord's
        # auto-assigned component ids, so comparison uses both directions.
        components = view.to_components() if view is not None else []
        for index, row in enumerate(components):
            row["id"] = index + 1
            for child_index, child in enumerate(row.get("components", [])):
                child["id"] = child_index + 10
        self.message.embeds = [discord.Embed.from_dict(embed.to_dict())]
        self.message.components = [_component_factory(row) for row in components]

    async def test_repeated_unchanged_event_card_does_not_patch_again(self):
        await app.refresh_event_card(self.thread, self.key)
        await app.refresh_event_card(self.thread, self.key)
        self.message.edit.assert_awaited_once()
        app._event_generation_progress[self.key] = (30, "Creando mundos")
        await app.refresh_event_card(self.thread, self.key)
        self.assertEqual(self.message.edit.await_count, 2)
        self.assertIn("30%", self.message.embeds[0].fields[0].value)

    async def test_concurrent_card_refreshes_coalesce_visible_state(self):
        await asyncio.gather(*(app.refresh_event_card(self.thread, self.key) for _ in range(12)))
        self.message.edit.assert_awaited_once()

    async def test_repeated_panel_refresh_keeps_controls_and_skips_equal_patch(self):
        with patch.object(app, "get_or_create_panel", self.panel), patch.object(app, "refresh_event_card", AsyncMock()) as card:
            await app.refresh_panel(self.thread, self.key)
            await app.refresh_panel(self.thread, self.key)
        self.message.edit.assert_awaited_once()
        self.assertTrue(self.message.components)
        self.assertEqual(card.await_count, 2)

    async def test_missing_controls_are_repaired_even_when_embed_is_equal(self):
        with patch.object(app, "get_or_create_panel", self.panel), patch.object(app, "refresh_event_card", AsyncMock()):
            await app.refresh_panel(self.thread, self.key)
            self.message.components = []
            await app.refresh_panel(self.thread, self.key)
        self.assertEqual(self.message.edit.await_count, 2)
        self.assertTrue(self.message.components)

    async def test_failed_edit_is_retried_instead_of_cached_as_success(self):
        self.message.edit.side_effect = discord.HTTPException(
            SimpleNamespace(status=503, reason="offline"), {"code": 0, "message": "offline"})
        with self.assertLogs(app.log, level="ERROR"):
            await app.refresh_event_card(self.thread, self.key)
        self.message.edit.side_effect = self.apply_edit
        await app.refresh_event_card(self.thread, self.key)
        self.assertEqual(self.message.edit.await_count, 2)


if __name__ == "__main__":
    unittest.main()

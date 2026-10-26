"""A refreshed or pinned session panel must retain its active generation."""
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

from archipelago_webhost import ArchipelagoWebHost
from storage import SessionStore


with tempfile.TemporaryDirectory() as _directory:
    with patch.dict(os.environ, {"DISCORD_TOKEN": "offline-panel-state-only", "DATA_DIR": _directory,
                              "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
                              "ARCHIPELAGO_LOBBY_CHANNEL_ID": ""}):
        app = importlib.import_module("bot")


class PanelStateRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = replace(app.config, data_dir=Path(temporary.name))
        self.store = SessionStore(self.config)
        self.key = "123-456"
        self.store.create_event(self.key, creator_user_id=7, name="Panel state",
                                start_unix=1700000000, timezone="UTC", duration_minutes=120,
                                capacity=8, parent_channel_id=123, event_message_id=44)
        data = self.store.load(self.key)
        data["yamls"]["player.yaml"] = {"slots": ["Tester"], "games": ["APQuest"]}
        self.store.save(self.key, data)
        self.panel = self.message(88)
        self.thread = Mock(spec=discord.Thread)
        self.thread.id = 456
        self.thread.fetch_message = AsyncMock(return_value=self.panel)
        self.thread.send = AsyncMock(return_value=self.panel)
        self.engine = SimpleNamespace(is_generating=Mock(return_value=True), generate=AsyncMock())
        changes = patch.multiple(
            app, config=self.config, store=self.store, webhost=ArchipelagoWebHost(self.config),
            engine=self.engine, refresh_event_card=AsyncMock(),
            _message_refresh_locks={}, _event_generation_progress={}, _generation_starting=set(),
            _generation_tasks={}, _cleaning_sessions=set(), _pin_retry_after={},
            _pin_warning_channels=set(), _pin_permission_states={}, _pin_locks={},
            session_input_status=Mock(return_value=SimpleNamespace(
                missing_messages=(), people=(), anonymous_yamls=(), anonymous_apworlds=(),
            )), reconcile_linked_uploads=AsyncMock(return_value=(0, 0)),
            recover_session_history=AsyncMock(return_value=0),
        )
        changes.start()
        self.addCleanup(changes.stop)
        block = patch("aiohttp.ClientSession", side_effect=AssertionError("No live HTTP"))
        block.start()
        self.addCleanup(block.stop)

    @staticmethod
    def message(message_id):
        message = Mock(spec=discord.Message)
        message.id = message_id
        message.pinned = False
        message.embeds = []
        message.components = []
        message.pin = AsyncMock()
        message.edit = AsyncMock()
        return message

    async def test_refresh_of_existing_panel_keeps_progress_and_stop_control(self):
        self.store.set_ui(self.key, panel_message_id=self.panel.id)
        app._event_generation_progress[self.key] = (37, "Creando mundos")

        await app.refresh_panel(self.thread, self.key)

        self.thread.send.assert_not_awaited()
        self.panel.pin.assert_awaited_once()
        payload = self.panel.edit.await_args.kwargs
        self.assertIn("Generando", payload["embed"].title)
        self.assertIn("37%", payload["embed"].description)
        self.assertIn("Creando mundos", payload["embed"].description)
        self.assertIsInstance(payload["view"], app.GenerationProgressView)

    async def test_recreated_missing_panel_starts_with_active_progress(self):
        app._event_generation_progress[self.key] = (61, "Distribuyendo objetos")

        await app.get_or_create_panel(self.thread, self.key)

        payload = self.thread.send.await_args.kwargs
        self.assertIn("Generando", payload["embed"].title)
        self.assertIn("61%", payload["embed"].description)
        self.assertIsInstance(payload["view"], app.GenerationProgressView)

    async def test_old_button_message_does_not_divert_progress_from_canonical_panel(self):
        self.engine.is_generating.return_value = False
        self.store.set_ui(self.key, panel_message_id=self.panel.id)
        stale_panel = self.message(99)
        entered = asyncio.Event()

        async def generating(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.engine.generate.side_effect = generating
        task = asyncio.create_task(app.run_generation(
            self.thread, self.key, panel=stale_panel, interaction=None,
        ))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await asyncio.sleep(0)
            self.assertEqual(self.store.ui(self.key)["panel_message_id"], self.panel.id)
            self.assertTrue(self.panel.edit.await_count, "Canonical pinned panel never received progress")
            self.assertIn("Generando", self.panel.edit.await_args.kwargs["embed"].title)
            stale_panel.edit.assert_not_awaited()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_supplied_panel_is_adopted_only_when_no_panel_was_saved(self):
        self.assertNotIn("panel_message_id", self.store.ui(self.key))
        selected = await app.generation_panel(self.thread, self.key, self.panel)
        self.assertIs(selected, self.panel)
        self.assertEqual(self.store.ui(self.key)["panel_message_id"], self.panel.id)
        self.panel.pin.assert_awaited_once()
        self.thread.fetch_message.assert_not_awaited()
        self.thread.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

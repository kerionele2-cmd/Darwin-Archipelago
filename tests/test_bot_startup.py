"""Fast restarts preserve command changes, event creation and instance checks."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import discord
from discord import app_commands

from storage import SessionStore
from tests.test_attachment_checks import app


class CommandRegistrationCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='darwin-command-registration-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = replace(app.config, data_dir=self.root)
        self.client = discord.Client(intents=discord.Intents.none())
        self.addAsyncCleanup(self.client.close)
        self.tree = app_commands.CommandTree(self.client)

        @self.tree.command(name='offline')
        async def offline(interaction: discord.Interaction, slot: str):
            pass

        self.command = offline
        self.sync = AsyncMock(return_value=[offline])
        self.fake_bot = SimpleNamespace(tree=self.tree, application_id=123)
        replacements = patch.multiple(app, bot=self.fake_bot, config=self.config)
        replacements.start()
        self.addCleanup(replacements.stop)
        sync_patch = patch.object(self.tree, 'sync', self.sync)
        sync_patch.start()
        self.addCleanup(sync_patch.stop)
        block = patch('aiohttp.ClientSession', side_effect=AssertionError('No live HTTP in startup tests'))
        block.start()
        self.addCleanup(block.stop)
        self.cache = self.root / 'discord_commands.json'

    async def test_restart_reuses_only_a_successful_registration(self):
        await app.sync_registered_commands(None)
        await app.sync_registered_commands(None)
        self.sync.assert_awaited_once_with(guild=None)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(cached['application_id'], 123)
        self.assertEqual(set(cached), {'schema', 'application_id', 'guild_id', 'fingerprint', 'synced_at'})

    async def test_required_option_and_description_changes_force_a_real_sync(self):
        await app.sync_registered_commands(None)
        self.command._params['slot'].required = False
        await app.sync_registered_commands(None)
        self.command.description = 'Updated offline command'
        await app.sync_registered_commands(None)
        self.assertEqual(self.sync.await_count, 3)

    async def test_application_identity_and_guild_scope_are_not_shared(self):
        await app.sync_registered_commands(None)
        self.fake_bot.application_id = 456
        await app.sync_registered_commands(None)
        guild = discord.Object(id=789)
        self.tree.copy_global_to(guild=guild)
        await app.sync_registered_commands(guild)
        await app.sync_registered_commands(guild)
        self.assertEqual(self.sync.await_count, 3)
        self.sync.assert_awaited_with(guild=guild)

    async def test_registration_is_renewed_after_seven_days_or_clock_reset(self):
        with patch('bot.time.time', return_value=2000000000):
            await app.sync_registered_commands(None)
        for moment in (2000000000 + 8 * 86400, 1900000000):
            with patch('bot.time.time', return_value=moment):
                await app.sync_registered_commands(None)
        self.assertEqual(self.sync.await_count, 3)

    async def test_corrupt_or_oversized_cache_does_not_skip_registration(self):
        for raw in ('not JSON', '[]', 'x' * 20000):
            self.cache.write_text(raw)
            await app.sync_registered_commands(None)
        self.assertEqual(self.sync.await_count, 3)

    async def test_failed_sync_does_not_mark_the_cache_as_current(self):
        await app.sync_registered_commands(None)
        original = self.cache.read_bytes()
        self.command.description = 'Change that must be synced'
        self.sync.side_effect = RuntimeError('Offline API failure')
        with self.assertRaisesRegex(RuntimeError, 'Offline API failure'):
            await app.sync_registered_commands(None)
        self.assertEqual(self.cache.read_bytes(), original)
        self.sync.side_effect = None
        await app.sync_registered_commands(None)
        self.assertEqual(self.sync.await_count, 3)
        self.assertNotEqual(self.cache.read_bytes(), original)

    async def test_cache_write_failure_does_not_abort_a_successful_sync(self):
        with patch('bot.tempfile.NamedTemporaryFile', side_effect=PermissionError('read-only cache')):
            await app.sync_registered_commands(None)
        self.assertFalse(self.cache.exists())
        self.sync.assert_awaited_once()

    async def test_linked_cache_is_ignored_and_its_target_is_untouched(self):
        target = self.root / 'outside.json'
        target.write_text('untouched')
        self.cache.symlink_to(target)
        await app.sync_registered_commands(None)
        self.assertEqual(target.read_text(), 'untouched')
        self.assertTrue(self.cache.is_symlink())
        self.sync.assert_awaited_once()

    async def test_dynamic_translator_retains_full_sync_behavior(self):
        with patch.object(type(self.tree), 'translator', new_callable=PropertyMock, return_value=object()):
            await app.sync_registered_commands(None)
            await app.sync_registered_commands(None)
        self.assertEqual(self.sync.await_count, 2)
        self.assertFalse(self.cache.exists())


class StartupAndEventFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_ownership_check_still_stops_a_conflicting_instance(self):
        fake_bot = SimpleNamespace(user=SimpleNamespace(id=123), close=AsyncMock())
        with patch.multiple(app, bot=fake_bot, _ready_once=False,
                            claim_status_panel=AsyncMock(return_value=False)), \
                patch('bot.asyncio.create_task') as tasks:
            await app.on_ready()
            app.claim_status_panel.assert_awaited_once()
        fake_bot.close.assert_awaited_once()
        tasks.assert_not_called()

    async def test_am_pm_modal_creates_the_expected_event_timestamp(self):
        with tempfile.TemporaryDirectory(prefix='darwin-event-clock-') as directory:
            config = replace(app.config, data_dir=Path(directory))
            store = SessionStore(config)
            channel = Mock(spec=discord.TextChannel)
            channel.id = 500
            thread = SimpleNamespace(id=456, mention='<#456>', add_user=AsyncMock())
            starter = SimpleNamespace(id=900, create_thread=AsyncMock(return_value=thread),
                                      edit=AsyncMock(), delete=AsyncMock())
            channel.send = AsyncMock(return_value=starter)
            interaction = SimpleNamespace(
                user=SimpleNamespace(id=7, name='Offline', display_name='Offline'),
                channel=channel, guild_id=123,
                response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            with patch.multiple(app, config=config, store=store, get_or_create_panel=AsyncMock()):
                modal = app.CreateEventModal(500, 7, 'UTC-05:00', 'custom')
                self.assertGreaterEqual(modal.start_time.max_length, len('12:00 p. m.'))
                self.assertIn('AM/PM', modal.start_time.label)
                modal.event_name._value = 'Offline afternoon'
                modal.start_time._value = '2:00 p. m.'
                modal.custom_date._value = '2030-01-02'
                modal.duration._value = '5h'
                modal.capacity._value = '8'
                await modal.on_submit(interaction)
            interaction.response.send_message.assert_not_awaited()
            interaction.response.defer.assert_awaited_once()
            event = store.event('123-456')
            self.assertEqual(event['start_unix'], int(datetime(2030, 1, 2, 19, tzinfo=timezone.utc).timestamp()))
            self.assertEqual(event['timezone'], 'UTC-05:00')
            starter.edit.assert_awaited_once()

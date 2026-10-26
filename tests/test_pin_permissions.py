"""Pin permissions and bounded retries, without a Discord connection."""
from __future__ import annotations

import asyncio
import importlib
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord


with tempfile.TemporaryDirectory(prefix="darwin-pin-import-") as _directory:
    with patch.dict(os.environ, {
        "DISCORD_TOKEN": "offline-pin-tests-only", "DATA_DIR": _directory,
        "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
        "ARCHIPELAGO_LOBBY_CHANNEL_ID": "",
    }):
        app = importlib.import_module("bot")


def http_error(kind=discord.Forbidden, *, status=403, code=50013):
    return kind(SimpleNamespace(status=status, reason="offline test"), {"code": code, "message": "offline"})


class PinPermissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100.0
        replacements = patch.multiple(
            app, _pin_retry_after={}, _pin_warning_channels=set(),
            _pin_permission_states={}, _pin_locks={},
            time=SimpleNamespace(monotonic=lambda: self.now),
        )
        replacements.start()
        self.addCleanup(replacements.stop)
        block = patch("aiohttp.ClientSession", side_effect=AssertionError("No live HTTP"))
        block.start()
        self.addCleanup(block.stop)
        self.permissions = discord.Permissions.none()
        self.permissions.pin_messages = True
        self.channel = SimpleNamespace(id=456, permissions_for=Mock(side_effect=lambda member: self.permissions))
        self.guild = SimpleNamespace(me=object())
        self.message = self.message_copy()

    def message_copy(self):
        message = Mock(spec=discord.Message)
        message.id = 88
        message.channel = self.channel
        message.guild = self.guild
        message.pinned = False
        message.pin = AsyncMock()
        return message

    async def test_manage_messages_does_not_replace_pin_permission_or_repeat_warning(self):
        self.permissions.manage_messages = True
        self.permissions.pin_messages = False
        with self.assertLogs(app.log, level="WARNING") as logs:
            await app.pin_session_panel(self.message)
            await app.pin_session_panel(self.message_copy())
        self.assertEqual(len(logs.records), 1)
        self.assertIn("Fijar mensajes", logs.output[0])
        self.assertIn("canal padre", logs.output[0])
        self.message.pin.assert_not_awaited()

    async def test_permission_repair_clears_previous_forbidden_cooldown_immediately(self):
        self.message.pin.side_effect = http_error()
        with self.assertLogs(app.log, level="WARNING"):
            await app.pin_session_panel(self.message)
        self.permissions.pin_messages = False
        with self.assertLogs(app.log, level="WARNING"):
            await app.pin_session_panel(self.message)
        self.permissions.pin_messages = True
        self.message.pin.side_effect = None
        await app.pin_session_panel(self.message)
        self.assertEqual(self.message.pin.await_count, 2)
        self.assertTrue(self.message.pinned)

    async def test_unknown_parent_cache_still_attempts_pin(self):
        self.channel.permissions_for.side_effect = discord.ClientException("Parent channel not found")
        await app.pin_session_panel(self.message)
        self.message.pin.assert_awaited_once()
        self.assertTrue(self.message.pinned)

    async def test_unknown_member_still_attempts_pin(self):
        self.guild.me = None
        await app.pin_session_panel(self.message)
        self.message.pin.assert_awaited_once()

    async def test_forbidden_repeated_refresh_is_backed_off_without_log_spam(self):
        self.message.pin.side_effect = http_error()
        with self.assertLogs(app.log, level="WARNING") as logs:
            await app.pin_session_panel(self.message)
            await app.pin_session_panel(self.message)
        self.assertEqual(len(logs.records), 1)
        self.message.pin.assert_awaited_once()
        self.now += app._PIN_RETRY_SECONDS + 1
        self.message.pin.side_effect = None
        await app.pin_session_panel(self.message)
        self.assertEqual(self.message.pin.await_count, 2)

    async def test_deleted_message_diagnostic_does_not_blame_permissions(self):
        self.message.pin.side_effect = http_error(discord.NotFound, status=404, code=10008)
        with self.assertLogs(app.log, level="WARNING") as logs:
            await app.pin_session_panel(self.message)
        self.assertIn("ya no existe", logs.output[0])
        self.assertNotIn("permiso", logs.output[0])
        self.assertNotIn("Fijar mensajes", logs.output[0])

    async def test_transient_http_failure_is_distinct_and_can_retry_later(self):
        self.message.pin.side_effect = http_error(discord.HTTPException, status=503, code=0)
        with self.assertLogs(app.log, level="WARNING") as logs:
            await app.pin_session_panel(self.message)
            await app.pin_session_panel(self.message)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("HTTP 503", logs.output[0])
        self.assertNotIn("permiso", logs.output[0])
        self.now += app._PIN_RETRY_SECONDS + 1
        self.message.pin.side_effect = None
        await app.pin_session_panel(self.message)
        self.assertEqual(self.message.pin.await_count, 2)

    async def test_concurrent_fresh_copies_do_not_pin_twice(self):
        first, second = self.message, self.message_copy()
        await asyncio.gather(app.pin_session_panel(first), app.pin_session_panel(second))
        first.pin.assert_awaited_once()
        second.pin.assert_not_awaited()

    async def test_already_pinned_message_needs_no_permission_or_http_checks(self):
        self.message.pinned = True
        await app.pin_session_panel(self.message)
        self.channel.permissions_for.assert_not_called()
        self.message.pin.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

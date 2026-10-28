"""Public readiness and starter-card progress, using offline Discord doubles."""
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

from archipelago_webhost import ArchipelagoWebHost, HostedRoom, WebHostError
from generation import GenerationError
from storage import SessionStore, StateError


with tempfile.TemporaryDirectory(prefix="darwin-ready-import-") as _directory:
    with patch.dict(os.environ, {
        "DISCORD_TOKEN": "offline-ready-token", "DATA_DIR": _directory,
        "PYTHON_DOTENV_DISABLED": "1", "DISCORD_GUILD_ID": "",
        "ARCHIPELAGO_LOBBY_CHANNEL_ID": "",
    }):
        app = importlib.import_module("bot")


def http_error():
    return discord.Forbidden(
        SimpleNamespace(status=403, reason="offline permission test"),
        {"code": 50013, "message": "offline"},
    )


def unknown_message():
    return discord.NotFound(
        SimpleNamespace(status=404, reason="offline deleted-panel test"),
        {"code": 10008, "message": "offline"},
    )


class ReadyProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="darwin-ready-progress-")
        self.addCleanup(temporary.cleanup)
        self.config = replace(app.config, data_dir=Path(temporary.name) / "data")
        self.store = SessionStore(self.config)
        self.webhost = ArchipelagoWebHost(self.config)
        self.key = "123-456"
        self.event = self.store.create_event(
            self.key, creator_user_id=7, name="Test @everyone <@999>",
            start_unix=1700000000, timezone="UTC", duration_minutes=120,
            capacity=8, parent_channel_id=123, event_message_id=44,
        )
        self.room = HostedRoom(
            seed_url="https://archipelago.gg/seed/offline-seed",
            room_url="https://archipelago.gg/room/offline-room",
            address="offline.invalid:1234", created_at=1.0,
        )
        self.thread = Mock(spec=discord.Thread)
        self.thread.id = 456
        self.thread.send = AsyncMock(return_value=SimpleNamespace(id=77))
        self.panel = Mock(spec=discord.Message)
        self.panel.id = 88
        self.panel.pinned = False
        self.panel.pin = AsyncMock()
        self.panel.edit = AsyncMock()
        self.thread.fetch_message = AsyncMock(return_value=self.panel)
        self.engine = SimpleNamespace(
            is_generating=Mock(return_value=False), generate=AsyncMock(),
        )
        self.card = AsyncMock()
        self.globals = patch.multiple(
            app, config=self.config, store=self.store, webhost=self.webhost,
            engine=self.engine, refresh_event_card=self.card,
            _event_generation_progress={}, _generation_starting=set(),
            _generation_tasks={}, _cleaning_sessions=set(),
            _pin_retry_after={}, _pin_warning_channels=set(),
            _pin_permission_states={}, _pin_locks={},
        )
        self.globals.start()
        self.addCleanup(self.globals.stop)
        block_http = patch("aiohttp.ClientSession", side_effect=AssertionError("No live HTTP in ready tests"))
        block_http.start()
        self.addCleanup(block_http.stop)

    def save_room(self, room=None):
        self.webhost.save_room(self.key, self.room if room is None else room)

    def setup_generation(self, *, auto_host=True):
        data = self.store.load(self.key)
        data["yamls"]["player.yaml"] = {"slots": ["Tester"], "games": ["APQuest"]}
        self.store.save(self.key, data)
        self.archive = self.store.output_dir(self.key) / "seed.zip"
        self.archive.write_bytes(b"offline archive")
        self.result = SimpleNamespace(
            archive=self.archive, hint_catalog_ready=True,
            elapsed_seconds=1.0, attempts=1,
        )
        self.engine.generate.return_value = self.result
        self.config = replace(self.config, archipelago_auto_host=auto_host)
        app.config = self.config
        self.webhost.upload_and_create_room = AsyncMock(side_effect=self._upload)
        self.webhost.get_tracker_url = AsyncMock(return_value="https://archipelago.gg/tracker/offline")
        self.generation_patches = patch.multiple(
            app,
            reconcile_linked_uploads=AsyncMock(return_value=(0, 0)),
            recover_session_history=AsyncMock(return_value=0),
            session_input_status=Mock(return_value=SimpleNamespace(
                missing_messages=(), people=(), anonymous_yamls=(), anonymous_apworlds=(),
            )),
            apply_room_settings=AsyncMock(), ensure_room_monitor=Mock(),
            ensure_hint_catalog=AsyncMock(),
            _seed_total_locations=Mock(return_value=10),
        )
        self.generation_patches.start()
        self.addCleanup(self.generation_patches.stop)

    async def _upload(self, key, archive):
        self.assertEqual(key, self.key)
        self.save_room()
        return self.room

    async def test_progress_is_first_field_on_original_event_card(self):
        app._event_generation_progress[self.key] = (37, "Creando mundos")
        card = app.event_embed(self.event, key=self.key)
        self.assertIn("Generando", card.fields[0].name)
        self.assertIn("37%", card.fields[0].value)
        self.assertIn("Creando mundos", card.fields[0].value)
        self.assertEqual(card.fields[1].name, "🕒 Inicio")

    async def test_final_event_card_keeps_room_and_tracker_at_top(self):
        self.save_room()
        self.store.set_ui(self.key, tracker_url="https://archipelago.gg/tracker/offline")
        card = app.event_embed(self.event, key=self.key)
        self.assertEqual(card.fields[0].name, "✅ Listo para jugar")
        self.assertIn(self.room.address, card.fields[0].value)
        self.assertIn(self.room.room_url, card.fields[0].value)
        self.assertIn("/tracker/offline", card.fields[0].value)

    async def test_created_room_without_port_is_not_advertised_as_playable(self):
        self.save_room(replace(self.room, address=""))
        card = app.event_embed(self.event, key=self.key)
        self.assertIn("iniciando", card.fields[0].name)
        self.assertFalse(await app.announce_room_ready(self.thread, self.key))
        self.thread.send.assert_not_awaited()
        self.assertNotIn("ready_room_url", self.store.ui(self.key))

    async def test_notification_is_public_has_connection_details_and_disables_mentions(self):
        self.save_room()
        self.assertTrue(await app.announce_room_ready(self.thread, self.key))
        args, kwargs = self.thread.send.call_args
        self.assertIn("listo para jugar", args[0])
        self.assertNotIn("ephemeral", kwargs)
        self.assertEqual(kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertIn(self.room.address, kwargs["embed"].fields[0].value)
        self.assertEqual(self.store.ui(self.key)["ready_message_id"], 77)

    async def test_success_is_deduplicated_after_restart_but_new_room_notifies(self):
        self.save_room()
        await app.announce_room_ready(self.thread, self.key)
        app.store = SessionStore(self.config)
        self.assertFalse(await app.announce_room_ready(self.thread, self.key))
        replacement = replace(self.room, room_url="https://archipelago.gg/room/new-room")
        self.save_room(replacement)
        self.assertTrue(await app.announce_room_ready(self.thread, self.key))
        self.assertEqual(self.thread.send.await_count, 2)

    async def test_concurrent_ready_checks_send_one_notification(self):
        self.save_room()
        self.assertEqual(await asyncio.gather(
            app.announce_room_ready(self.thread, self.key),
            app.announce_room_ready(self.thread, self.key),
        ), [True, False])
        self.thread.send.assert_awaited_once()

    async def test_failed_notification_is_retried_without_marking_success(self):
        self.save_room()
        self.thread.send.side_effect = http_error()
        with self.assertLogs(app.log, level="WARNING"):
            self.assertFalse(await app.announce_room_ready(self.thread, self.key))
        self.assertNotIn("ready_room_url", self.store.ui(self.key))
        self.thread.send.side_effect = None
        self.assertTrue(await app.announce_room_ready(self.thread, self.key))

    async def test_failed_notice_is_retried_by_monitor_even_when_address_is_unchanged(self):
        self.save_room()
        self.thread.send.side_effect = http_error()
        with self.assertLogs(app.log, level="WARNING"):
            await app.announce_room_ready(self.thread, self.key)
        self.thread.send.side_effect = None
        self.webhost.refresh_room_address = AsyncMock(return_value=(self.room, False, self.room.address))
        await app._check_room_address(self.thread, self.key)
        self.assertEqual(self.thread.send.await_count, 2)
        self.assertNotIn("pending_ready_room_url", self.store.ui(self.key))

    async def test_restored_old_room_does_not_send_unsolicited_ready_notice(self):
        self.save_room()
        self.webhost.refresh_room_address = AsyncMock(return_value=(self.room, False, self.room.address))
        await app._check_room_address(self.thread, self.key)
        self.thread.send.assert_not_awaited()

    async def test_existing_panel_is_reused_and_pin_is_repaired(self):
        self.store.set_ui(self.key, panel_message_id=self.panel.id)
        self.assertIs(await app.get_or_create_panel(self.thread, self.key), self.panel)
        self.panel.pin.assert_awaited_once()
        self.thread.send.assert_not_awaited()
        self.panel.pinned = True
        await app.get_or_create_panel(self.thread, self.key)
        self.assertEqual(self.panel.pin.await_count, 1)

    async def test_pin_permission_failure_preserves_existing_panel_without_reposting(self):
        self.store.set_ui(self.key, panel_message_id=self.panel.id)
        self.panel.pin.side_effect = http_error()
        with self.assertLogs(app.log, level="WARNING"):
            self.assertIs(await app.get_or_create_panel(self.thread, self.key), self.panel)
        self.thread.send.assert_not_awaited()

    async def test_auto_host_notifies_publicly_after_success(self):
        self.setup_generation()
        await app.run_generation(self.thread, self.key, panel=self.panel, interaction=None)
        self.thread.send.assert_awaited_once()
        self.assertIn("listo para jugar", self.thread.send.call_args.args[0])
        self.assertEqual(self.store.ui(self.key)["ready_room_url"], self.room.room_url)
        self.assertNotIn(self.key, app._generation_tasks)
        self.assertNotIn(self.key, app._event_generation_progress)

    async def test_deleted_final_panel_does_not_hide_successful_room_or_ready_notice(self):
        self.setup_generation()
        self.panel.edit.side_effect = unknown_message()
        with self.assertLogs(app.log, level="WARNING"):
            await app.run_generation(self.thread, self.key, panel=self.panel, interaction=None)
        self.assertEqual(self.webhost.load_room(self.key), self.room)
        app.ensure_room_monitor.assert_called_once_with(self.thread, self.key)
        self.thread.send.assert_awaited_once()
        self.assertIn("listo para jugar", self.thread.send.call_args.args[0])
        self.assertFalse(self.store.generation_log_path(self.key).exists())
        self.webhost.upload_and_create_room.assert_awaited_once()

    async def test_rejected_room_options_warn_but_do_not_turn_generation_into_failure(self):
        self.setup_generation()
        app.apply_room_settings.side_effect = WebHostError("offline owner console rejected")
        with self.assertLogs(app.log, level="WARNING"):
            await app.run_generation(self.thread, self.key, panel=self.panel, interaction=None)
        texts = [call.args[0] for call in self.thread.send.call_args_list]
        self.assertTrue(any("opciones" in text for text in texts))
        self.assertTrue(any("listo para jugar" in text for text in texts))
        self.assertEqual(self.store.ui(self.key)["ready_room_url"], self.room.room_url)
        self.assertFalse(self.store.generation_log_path(self.key).exists())
        self.webhost.upload_and_create_room.assert_awaited_once()

    async def test_expired_success_interaction_does_not_emit_generation_error(self):
        self.setup_generation()
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=7),
            followup=SimpleNamespace(send=AsyncMock(side_effect=http_error())),
        )
        with self.assertLogs(app.log, level="WARNING"):
            await app.run_generation(self.thread, self.key, panel=self.panel, interaction=interaction)
        self.thread.send.assert_awaited_once()
        self.assertIn("listo para jugar", self.thread.send.call_args.args[0])
        self.assertFalse(self.store.generation_log_path(self.key).exists())

    async def test_room_startup_timeout_keeps_monitor_until_late_port_and_announces_once(self):
        self.setup_generation()
        pending = replace(self.room, address="")

        async def startup_timeout(key, archive):
            self.save_room(pending)
            raise WebHostError("offline room created, startup timed out")

        self.webhost.upload_and_create_room.side_effect = startup_timeout
        await app.run_generation(self.thread, self.key, panel=self.panel, interaction=None)
        app.ensure_room_monitor.assert_called_once_with(self.thread, self.key)
        app.apply_room_settings.assert_not_awaited()
        self.assertEqual(self.webhost.load_room(self.key), pending)
        self.thread.send.assert_awaited_once()
        self.assertIn("esperando un puerto", self.thread.send.call_args.args[0])
        self.assertNotIn("ready_room_url", self.store.ui(self.key))
        self.assertFalse(self.store.generation_log_path(self.key).exists())

        self.save_room()
        self.webhost.refresh_room_address = AsyncMock(return_value=(self.room, True, ""))
        with patch.object(app, "refresh_panel", AsyncMock(side_effect=http_error())):
            with self.assertLogs(app.log, level="WARNING"):
                await app._check_room_address(self.thread, self.key)
        app.apply_room_settings.assert_awaited_once_with(self.key)
        self.assertEqual(self.store.ui(self.key)["ready_room_url"], self.room.room_url)
        self.webhost.refresh_room_address.return_value = (self.room, False, self.room.address)
        await app._check_room_address(self.thread, self.key)
        self.assertEqual(self.thread.send.await_count, 2)
        self.assertIn("listo para jugar", self.thread.send.call_args.args[0])
        self.webhost.upload_and_create_room.assert_awaited_once()

    async def test_local_generation_does_not_claim_ready_to_play(self):
        self.setup_generation(auto_host=False)
        await app.run_generation(self.thread, self.key, panel=self.panel, interaction=None)
        self.thread.send.assert_not_awaited()
        self.webhost.upload_and_create_room.assert_not_awaited()
        self.assertNotIn("ready_room_url", self.store.ui(self.key))

    async def test_generation_error_does_not_publish_readiness(self):
        self.setup_generation()
        self.engine.generate.side_effect = GenerationError("offline bad input")
        with self.assertLogs(app.log, level="WARNING"):
            await app.run_generation(self.thread, self.key, panel=self.panel, interaction=None)
        self.thread.send.assert_not_awaited()
        self.webhost.upload_and_create_room.assert_not_awaited()
        self.assertNotIn(self.key, app._event_generation_progress)

    async def test_progress_updates_starter_card_and_stays_pending_during_upload(self):
        controller = app.ProgressController(self.panel, self.key, self.thread)
        await controller.set(100, "Subiendo a archipelago.gg")
        await asyncio.sleep(0)
        self.assertEqual(controller.percent, 99)
        self.assertIn("99%", self.panel.edit.call_args.kwargs["embed"].description)
        self.card.assert_awaited_with(self.thread, self.key)
        await controller.finish()
        self.assertNotIn(self.key, app._event_generation_progress)
        self.assertTrue(controller.task.done())

    async def test_cancel_during_generation_clears_task_and_starter_progress(self):
        self.setup_generation()
        entered = asyncio.Event()

        async def pending(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.engine.generate.side_effect = pending
        task = asyncio.create_task(app.run_generation(
            self.thread, self.key, panel=self.panel, interaction=None,
        ))
        await entered.wait()
        self.assertIs(app._generation_tasks[self.key], task)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertNotIn(self.key, app._generation_tasks)
        self.assertNotIn(self.key, app._generation_starting)
        self.assertNotIn(self.key, app._event_generation_progress)
        self.thread.send.assert_not_awaited()

    async def test_manual_host_registers_task_and_notifies_on_success(self):
        self.setup_generation()
        data = self.store.load(self.key)
        data["generation"]["archive"] = str(self.archive)
        self.store.save(self.key, data)
        with patch.object(app, "refresh_panel", AsyncMock()):
            room, tracker = await app.host_existing(self.thread, self.key)
        self.assertEqual(room, self.room)
        self.assertIn("/tracker/", tracker)
        self.thread.send.assert_awaited_once()
        self.assertNotIn(self.key, app._generation_tasks)
        self.assertNotIn(self.key, app._generation_starting)

    async def test_manual_host_panel_forbidden_still_notifies_and_returns_created_room(self):
        self.setup_generation()
        data = self.store.load(self.key)
        data["generation"]["archive"] = str(self.archive)
        self.store.save(self.key, data)
        with patch.object(app, "refresh_panel", AsyncMock(side_effect=http_error())):
            with self.assertLogs(app.log, level="WARNING"):
                room, tracker = await app.host_existing(self.thread, self.key)
        self.assertEqual(room, self.room)
        self.thread.send.assert_awaited_once()
        self.assertIn("listo para jugar", self.thread.send.call_args.args[0])
        app.ensure_room_monitor.assert_called_once_with(self.thread, self.key)
        self.webhost.upload_and_create_room.assert_awaited_once()

    async def test_manual_host_options_failure_preserves_room_and_public_success(self):
        self.setup_generation()
        data = self.store.load(self.key)
        data["generation"]["archive"] = str(self.archive)
        self.store.save(self.key, data)
        app.apply_room_settings.side_effect = WebHostError("offline option rejected")
        with patch.object(app, "refresh_panel", AsyncMock()):
            with self.assertLogs(app.log, level="WARNING"):
                room, tracker = await app.host_existing(self.thread, self.key)
        self.assertEqual(room, self.room)
        texts = [call.args[0] for call in self.thread.send.call_args_list]
        self.assertTrue(any("opciones" in text for text in texts))
        self.assertTrue(any("listo para jugar" in text for text in texts))
        self.webhost.upload_and_create_room.assert_awaited_once()

    async def test_manual_host_startup_timeout_returns_pending_room_and_continues_monitoring(self):
        self.setup_generation()
        data = self.store.load(self.key)
        data["generation"]["archive"] = str(self.archive)
        self.store.save(self.key, data)
        pending = replace(self.room, address="")

        async def startup_timeout(key, archive):
            self.save_room(pending)
            raise WebHostError("offline startup timeout")

        self.webhost.upload_and_create_room.side_effect = startup_timeout
        with patch.object(app, "refresh_panel", AsyncMock()):
            room, tracker = await app.host_existing(self.thread, self.key)
        self.assertEqual(room, pending)
        app.ensure_room_monitor.assert_called_once_with(self.thread, self.key)
        self.thread.send.assert_awaited_once()
        self.assertIn("esperando un puerto", self.thread.send.call_args.args[0])
        app.apply_room_settings.assert_not_awaited()
        self.assertNotIn("ready_room_url", self.store.ui(self.key))
        self.webhost.upload_and_create_room.assert_awaited_once()

    async def test_upload_failure_does_not_misidentify_preexisting_pending_room_as_new_success(self):
        self.setup_generation()
        self.save_room(replace(self.room, address=""))
        self.webhost.upload_and_create_room.side_effect = WebHostError("offline upload rejected before creating a room")
        with self.assertRaises(WebHostError):
            await app.upload_room_or_wait(self.key, self.archive)
        app.ensure_room_monitor.assert_not_called()
        self.thread.send.assert_not_awaited()

    async def test_manual_host_rejects_overlap_and_cancel_clears_tracking(self):
        self.setup_generation()
        data = self.store.load(self.key)
        data["generation"]["archive"] = str(self.archive)
        self.store.save(self.key, data)
        entered = asyncio.Event()

        async def pending(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.webhost.upload_and_create_room.side_effect = pending
        task = asyncio.create_task(app.host_existing(self.thread, self.key))
        await entered.wait()
        self.assertIs(app._generation_tasks[self.key], task)
        with self.assertRaisesRegex(StateError, "en curso"):
            await app.host_existing(self.thread, self.key)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertNotIn(self.key, app._generation_tasks)
        self.assertNotIn(self.key, app._event_generation_progress)
        self.thread.send.assert_not_awaited()

    async def test_pending_room_announces_when_port_appears(self):
        self.save_room()
        self.webhost.refresh_room_address = AsyncMock(return_value=(self.room, True, ""))
        with patch.object(app, "refresh_panel", AsyncMock()):
            await app._check_room_address(self.thread, self.key)
        self.thread.send.assert_awaited_once()
        self.webhost.refresh_room_address.return_value = (self.room, False, self.room.address)
        await app._check_room_address(self.thread, self.key)
        self.assertEqual(self.thread.send.await_count, 1)


if __name__ == "__main__":
    unittest.main()

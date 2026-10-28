"""Hint indices are tied to one generated seed and published atomically."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import pickle
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile
import zlib

from generation import GenerationEngine, GenerationError
from tests import test_ready_progress as ready


def payload():
    return {
        "catalog_version": 4, "total_locations": 1,
        "slots": {"keironkun": {"game": "Refunct", "slot_id": 1,
                    "items": [{"name": "Offline item", "flags": 1, "category": "progression", "count": 1}],
                    "fallback_items": []}},
        "games": {},
    }


class HintReaderRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = ready.ReadyProgressTests(methodName="test_local_generation_does_not_claim_ready_to_play")
        self.fixture.addCleanup = self.addCleanup
        self.fixture.setUp()
        self.store, self.key = self.fixture.store, self.fixture.key
        self.engine = GenerationEngine(self.fixture.config, self.store)
        self.archive = self.store.output_dir(self.key) / "seed.zip"
        self.archive.write_bytes(b"offline archive fixture")
        self.store.set_generation(self.key, archive=self.archive)

    def write_bound_catalog(self, key=None):
        key = key or self.key
        catalog = payload()
        catalog["_source"] = self.engine._catalog_source(key)
        self.store.hint_catalog_path(key).write_text(json.dumps(catalog))
        return catalog

    @staticmethod
    def reader_result(value=None, communicate=None):
        return SimpleNamespace(
            returncode=0,
            communicate=AsyncMock(side_effect=communicate) if communicate else AsyncMock(
                return_value=(json.dumps(payload() if value is None else value).encode(), b"")),
        )

    async def test_regenerating_does_not_reuse_the_previous_slots_catalog(self):
        self.write_bound_catalog()
        self.assertIsNotNone(self.engine.hint_catalog(self.key))
        out = self.archive.parent
        workspace = (out / "Players", out / "user", out, [], 1)
        with patch("generation.missing_archipelago_runtime_files", return_value=[]), \
             patch.object(self.engine, "_prepare_workspace", Mock(return_value=workspace)), \
             patch.object(self.engine, "_run_attempt", AsyncMock(return_value=(0, "offline successful generation"))):
            result = await self.engine.generate(self.key, seed=123)
        self.assertFalse(result.hint_catalog_ready)
        self.assertIsNone(self.engine.hint_catalog(self.key))

    async def test_legacy_and_empty_indices_are_rebuilt_instead_of_accepted(self):
        for value in ({}, {"catalog_version": 3, "slots": {}, "games": {}}, payload()):
            with self.subTest(value=value.get("catalog_version")):
                self.store.hint_catalog_path(self.key).write_text(json.dumps(value))
                self.assertIsNone(self.engine.hint_catalog(self.key))

    async def test_successful_read_does_not_replace_the_generator_process_handle(self):
        generator = object()
        self.engine._active_processes[self.key] = generator
        child = self.reader_result()
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock(return_value=child)):
            catalog = await self.engine.build_hint_catalog(self.key, self.archive)
        self.assertEqual(catalog, self.engine.hint_catalog(self.key))
        self.assertIs(self.engine._active_processes[self.key], generator)
        self.assertNotIn(self.key, self.engine._hint_processes)
        self.assertFalse(list(self.store.session_dir(self.key).glob(".hint-catalog-*.tmp")))

    async def test_explicit_rebuild_refreshes_a_valid_catalog_while_default_reuses_it(self):
        original = self.write_bound_catalog()
        changed = payload()
        changed["slots"]["keironkun"]["items"][0]["name"] = "Replacement offline item"
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock(return_value=self.reader_result(changed))) as spawn:
            cached = await self.engine.build_hint_catalog(self.key, self.archive)
            self.assertEqual(cached, original)
            spawn.assert_not_awaited()
            rebuilt = await self.engine.build_hint_catalog(self.key, self.archive, force=True)
        spawn.assert_awaited_once()
        self.assertEqual(rebuilt["slots"]["keironkun"]["items"][0]["name"], "Replacement offline item")

    async def test_changed_seed_during_read_cannot_overwrite_the_latest_index(self):
        replacement = self.archive.with_name("replacement.zip")
        replacement.write_bytes(b"new generation fixture")
        latest_bytes = None
        async def changed_seed():
            nonlocal latest_bytes
            self.store.set_generation(self.key, archive=replacement)
            self.write_bound_catalog()
            latest_bytes = self.store.hint_catalog_path(self.key).read_bytes()
            return json.dumps(payload()).encode(), b""
        child = self.reader_result(communicate=changed_seed)
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock(return_value=child)):
            with self.assertRaisesRegex(GenerationError, "cambió"):
                await self.engine.build_hint_catalog(self.key, self.archive)
        self.assertEqual(self.store.hint_catalog_path(self.key).read_bytes(), latest_bytes)

    async def test_retired_session_cannot_publish_a_reader_result(self):
        async def retired():
            self.store.retire_session(self.key)
            return json.dumps(payload()).encode(), b""
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock(return_value=self.reader_result(communicate=retired))):
            with self.assertRaises(GenerationError):
                await self.engine.build_hint_catalog(self.key, self.archive)
        self.assertFalse(self.store.hint_catalog_path(self.key).exists())

    async def test_invalid_reader_schema_does_not_publish_a_partial_index(self):
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock(return_value=self.reader_result({"slots": {}}))):
            with self.assertRaisesRegex(GenerationError, "lista válida"):
                await self.engine.build_hint_catalog(self.key, self.archive)
        self.assertFalse(self.store.hint_catalog_path(self.key).exists())

    async def test_queued_reader_rechecks_generation_before_starting_a_subprocess(self):
        await self.engine._hint_reader_lock.acquire()
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock()) as spawn:
            task = asyncio.create_task(self.engine.build_hint_catalog(self.key, self.archive))
            await asyncio.sleep(0)
            replacement = self.archive.with_name("replacement.zip")
            replacement.write_bytes(b"new generation fixture")
            self.store.set_generation(self.key, archive=replacement)
            self.engine._hint_reader_lock.release()
            with self.assertRaisesRegex(GenerationError, "cambió"):
                await task
            spawn.assert_not_awaited()

    async def test_restoring_several_sessions_runs_only_one_reader_at_a_time(self):
        other = "123-789"
        self.store.save(other, self.store._default())
        archive = self.store.output_dir(other) / "seed.zip"
        archive.write_bytes(b"other generation fixture")
        self.store.set_generation(other, archive=archive)
        entered, resume = asyncio.Event(), asyncio.Event()
        calls = 0
        async def read():
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await resume.wait()
            return json.dumps(payload()).encode(), b""
        with patch("generation.asyncio.create_subprocess_exec", AsyncMock(return_value=self.reader_result(communicate=read))) as spawn:
            first = asyncio.create_task(self.engine.build_hint_catalog(self.key, self.archive))
            await asyncio.wait_for(entered.wait(), timeout=3)
            second = asyncio.create_task(self.engine.build_hint_catalog(other, archive))
            try:
                await asyncio.sleep(0)
                self.assertEqual(spawn.await_count, 1)
            finally:
                resume.set()
                await asyncio.gather(first, second)
        self.assertEqual(spawn.await_count, 2)

    async def test_real_reader_handles_refunct_slot_without_loading_its_apworld(self):
        ap_dir = self.fixture.config.archipelago_dir.resolve()
        sys.path.insert(0, str(ap_dir))
        try:
            from NetUtils import NetworkSlot, SlotType
        finally:
            sys.path.remove(str(ap_dir))
        multidata = {
            "slot_info": {1: NetworkSlot("keironkun", "Refunct", SlotType.player)},
            "locations": {1: {8001: (7001, 1, 1)}},
            "datapackage": {"Refunct": {"item_name_to_id": {"Offline Refunct Item": 7001}}},
        }
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("AP_offline.archipelago", b"\x03" + zlib.compress(pickle.dumps(multidata)))
        self.store.set_generation(self.key, archive=self.archive)
        # The fixture blocks live HTTP globally, but this reader is a real local
        # process parsing the generated file using Archipelago's restricted loader.
        result = await self.engine.build_hint_catalog(self.key, self.archive)
        self.assertEqual(result["slots"]["keironkun"]["game"], "Refunct")
        self.assertEqual(len(result["slots"]["keironkun"]["items"]), 1)
        self.assertEqual(result, self.engine.hint_catalog(self.key))


if __name__ == "__main__":
    unittest.main()

"""A deliberately deferred hint index is not a failed generation stage."""
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, Mock, patch

from generation import GenerationEngine
from tests import test_ready_progress as ready


app = ready.app


class HintCatalogStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = ready.ReadyProgressTests(
            methodName="test_local_generation_does_not_claim_ready_to_play",
        )
        self.fixture.addCleanup = self.addCleanup
        self.fixture.setUp()

    async def test_generation_defers_catalog_without_reporting_an_error(self):
        fixture = self.fixture
        engine = GenerationEngine(fixture.config, fixture.store)
        output = fixture.store.output_dir(fixture.key)
        archive = output / "offline-seed.zip"
        archive.write_bytes(b"offline successful-generator result fixture")
        workspace = (output / "Players", output / "user", output, [], 1)
        with patch("generation.missing_archipelago_runtime_files", return_value=[]), \
             patch.object(engine, "_prepare_workspace", Mock(return_value=workspace)), \
             patch.object(engine, "_run_attempt", AsyncMock(return_value=(0, "offline success"))), \
             patch.object(engine, "build_hint_catalog", AsyncMock()) as build:
            result = await engine.generate(fixture.key, seed=123)
        self.assertFalse(result.hint_catalog_ready)
        self.assertIsNone(result.hint_catalog_error)
        self.assertEqual(fixture.store.generated_archive(fixture.key), archive)
        build.assert_not_awaited()

    async def test_deferred_catalog_does_not_publish_a_false_failure_warning(self):
        fixture = self.fixture
        fixture.setup_generation()
        fixture.result.hint_catalog_ready = False
        fixture.result.hint_catalog_error = None

        await app.run_generation(fixture.thread, fixture.key, panel=fixture.panel, interaction=None)

        messages = [call.args[0] for call in fixture.thread.send.await_args_list if call.args]
        self.assertTrue(any("listo para jugar" in message for message in messages))
        self.assertFalse(any("no pudo preparar el catálogo" in message for message in messages))
        self.assertEqual(fixture.webhost.load_room(fixture.key), fixture.room)

    async def test_actual_catalog_failure_warns_without_discarding_the_room(self):
        fixture = self.fixture
        fixture.setup_generation()
        fixture.result.hint_catalog_ready = False
        fixture.result.hint_catalog_error = "Offline reader failure fixture"

        with self.assertLogs(app.log, level="WARNING"):
            await app.run_generation(fixture.thread, fixture.key, panel=fixture.panel, interaction=None)

        messages = [call.args[0] for call in fixture.thread.send.await_args_list if call.args]
        self.assertTrue(any("catálogo" in message for message in messages))
        self.assertTrue(any("listo para jugar" in message for message in messages))
        self.assertEqual(fixture.webhost.load_room(fixture.key), fixture.room)


if __name__ == "__main__":
    unittest.main()

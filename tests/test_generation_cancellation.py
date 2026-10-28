import asyncio
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from generation import GenerationEngine, GenerationError


class HintCatalogCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_session_cannot_start_generation_or_create_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SimpleNamespace(is_deleted=Mock(return_value=True))
            config = SimpleNamespace(archipelago_dir=root / 'Archipelago', data_dir=root / 'data')
            engine = GenerationEngine(config, store)
            progress = AsyncMock()
            with patch('generation.asyncio.create_subprocess_exec', AsyncMock()) as spawn:
                with self.assertRaisesRegex(GenerationError, 'eliminada'):
                    await engine.generate('123-456', progress=progress)
            store.is_deleted.assert_called_once_with('123-456')
            spawn.assert_not_awaited()
            progress.assert_not_awaited()
            self.assertEqual(list(root.iterdir()), [])
            self.assertEqual(engine._active_keys, set())
            self.assertEqual(engine._cancel_events, {})

    async def test_cancelled_catalog_stops_its_child_before_removing_tracking(self):
        # A real isolated child demonstrates that cancellation reclaims the
        # process, rather than merely forgetting a pending communicate call.
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-c', 'import time; time.sleep(30)',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        archive = Path(temporary.name) / 'seed.zip'
        archive.write_bytes(b'offline archive fixture')
        store = SimpleNamespace(
            hint_catalog_path=Mock(return_value=Path(temporary.name) / 'hint_catalog.json'), is_deleted=Mock(return_value=False),
            generated_archive=Mock(return_value=archive),
            load=Mock(return_value={'generation': {'archive': str(archive), 'created_at': 1.0}}),
        )
        engine = GenerationEngine(SimpleNamespace(archipelago_dir=Path('.')), store)
        task = None
        try:
            with patch('generation.asyncio.create_subprocess_exec', AsyncMock(return_value=child)):
                task = asyncio.create_task(engine.build_hint_catalog('123-456', archive))
                for _ in range(100):
                    if engine._hint_processes.get('123-456') is child:
                        break
                    await asyncio.sleep(0.01)
                self.assertIs(engine._hint_processes.get('123-456'), child)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
            self.assertIsNotNone(child.returncode)
            self.assertNotIn('123-456', engine._hint_processes)
            self.assertFalse((Path(temporary.name) / 'hint_catalog.json').exists())
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if child.returncode is None:
                child.kill()
                await child.wait()

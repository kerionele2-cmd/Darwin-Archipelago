"""Live console output with isolated Python children, never a Discord login."""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from bot_runner import BotRunner, MAX_CONSOLE_LINE_CHARS, MAX_QUEUED_LINES, READY_MARKER
from generation import GenerationEngine, _CONSOLE_CHUNK_BYTES


class GenerationConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdout_and_stderr_reach_console_before_generation_exits(self):
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c",
            "import sys,time; print('DARWIN_STAGE:runtime_ready', flush=True); "
            "time.sleep(1); print('offline generator diagnostic', file=sys.stderr, flush=True)",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        task = None
        try:
            with tempfile.TemporaryDirectory(prefix="darwin-console-") as temporary:
                directory = Path(temporary)
                engine = GenerationEngine(SimpleNamespace(archipelago_dir=directory, generation_timeout_seconds=60), SimpleNamespace())
                progress = AsyncMock()
                with self.assertLogs("darwin.generacion", level="INFO") as logs, patch(
                    "generation.asyncio.create_subprocess_exec", AsyncMock(return_value=child),
                ):
                    task = asyncio.create_task(engine._run_attempt(
                        key="123-456", players=directory, user_dir=directory, out=directory,
                        override_stems=[], player_count=1, race=False, spoiler=True, seed=None, progress=progress,
                    ))
                    for _ in range(100):
                        if logs.records:
                            break
                        await asyncio.sleep(.01)
                    self.assertTrue(logs.records, "The live stage output should be forwarded immediately.")
                    self.assertFalse(task.done(), "The console should update before the generator finishes.")
                    rc, diagnostic = await asyncio.wait_for(task, timeout=5)
                self.assertEqual(rc, 0)
                self.assertIn("DARWIN_STAGE:runtime_ready", diagnostic)
                self.assertIn("offline generator diagnostic", diagnostic)
                text = "\n".join(logs.output)
                self.assertIn("Generación 123-456", text)
                self.assertIn("offline generator diagnostic", text)
                progress.assert_awaited_once_with(24, "Runtime de Archipelago preparado")
                self.assertNotIn("123-456", engine._active_processes)
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if child.returncode is None:
                child.kill()
            await child.wait()

    async def test_console_chunk_is_bounded_and_keeps_end_of_large_diagnostic(self):
        raw = b"start\n" + b"x" * (_CONSOLE_CHUNK_BYTES * 8) + b"\nlast error"
        with self.assertLogs("darwin.generacion", level="INFO") as logs:
            GenerationEngine._log_console_chunk("123-456", raw)
        message = logs.records[0].getMessage()
        self.assertLess(len(message), _CONSOLE_CHUNK_BYTES + 200)
        self.assertIn("se omitieron", message)
        self.assertIn("last error", message)
        self.assertIn("start", message)


class RunnerConsoleTests(unittest.TestCase):
    def test_output_burst_is_bounded_keeps_newest_lines_and_reports_omissions(self):
        with tempfile.TemporaryDirectory(prefix="darwin-console-runner-") as temporary:
            runner = BotRunner(Path(temporary))
            count = MAX_QUEUED_LINES + 100
            child = subprocess.Popen(
                [sys.executable, "-u", "-c", f"print({READY_MARKER!r}); [print('line', i) for i in range({count})]"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            )
            runner.proc, runner.state = child, "starting"
            try:
                runner._pump(child)
                child.wait(timeout=5)
                self.assertEqual(runner._lines.qsize(), MAX_QUEUED_LINES)
                # Even if the readiness log was evicted by the burst, it must
                # still mark a currently running child ready.
                with patch.object(child, "poll", return_value=None):
                    lines = runner.tick()
                self.assertEqual(runner.state, "on")
                self.assertIn("101 líneas antiguas", lines[0])
                self.assertEqual(lines[-1], f"line {count - 1}")
                self.assertEqual(len(lines), MAX_QUEUED_LINES + 1)
                self.assertEqual(runner.tick(), [])
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()
                child.stdout.close()

    def test_very_long_line_is_split_into_bounded_pieces(self):
        with tempfile.TemporaryDirectory(prefix="darwin-console-long-") as temporary:
            runner = BotRunner(Path(temporary))
            raw = "a" * (MAX_CONSOLE_LINE_CHARS * 4 + 1) + "\n"
            runner._pump(SimpleNamespace(stdout=io.StringIO(raw)))
            lines = runner.tick()
            self.assertTrue(all(len(line) <= MAX_CONSOLE_LINE_CHARS for line in lines))
            self.assertEqual("".join(lines), raw.rstrip("\n"))

    def test_closed_output_stream_is_reported_without_crashing_reader(self):
        with tempfile.TemporaryDirectory(prefix="darwin-console-closed-") as temporary:
            runner = BotRunner(Path(temporary))
            output = io.StringIO()
            output.close()
            runner._pump(SimpleNamespace(stdout=output))
            self.assertIn("se interrumpió la lectura", runner.tick()[0])


if __name__ == "__main__":
    unittest.main()

"""The isolated generator uses the optimization level of the official release."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generation import GenerationEngine


ROOT = Path(__file__).resolve().parents[1]
PROBE = '''\
import json
import sys
sys.path.insert(0, sys.argv[1])
from BaseClasses import Location, MultiWorld, Region

def documentation():
    """This documentation must survive release optimization."""

print("CORE_MODE:" + json.dumps({
    "optimize": sys.flags.optimize,
    "debug": __debug__,
    "docstrings": bool(documentation.__doc__),
}), flush=True)
if sys.argv[2] == "explicit_error":
    raise ValueError("Offline explicit validation is still enforced")

manager = MultiWorld.RegionManager(1)
locations = Region.LocationRegister(manager)
locations.append(Location(1, "Offline repeated location", 100))
locations.append(Location(1, "Offline repeated location", 101))
print("DUPLICATE_FIXTURE_ACCEPTED", flush=True)
'''


class NativeGeneratorModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="darwin-native-mode-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.probe = self.root / "probe.py"
        self.probe.write_text(PROBE, encoding="utf-8")
        self.engine = GenerationEngine(SimpleNamespace(
            archipelago_dir=ROOT / "Archipelago", generation_timeout_seconds=30,
        ), SimpleNamespace())
        self.original_spawn = asyncio.create_subprocess_exec
        self.launches = []
        self.children = []

    async def asyncTearDown(self):
        for child in self.children:
            if child.returncode is None:
                child.kill()
                await child.wait()

    async def run_generation_probe(self, mode="duplicates"):
        async def spawn(*command, **options):
            self.launches.append((command, dict(options["env"])))
            target = next(index for index, argument in enumerate(command)
                          if Path(argument).name == "native_generate_runner.py")
            # Preserve the actual engine's interpreter flags and environment;
            # replace only the program with a read-only core diagnostic.
            options["env"]["PYTHONDONTWRITEBYTECODE"] = "1"
            child = await self.original_spawn(
                *command[:target], str(self.probe), str(ROOT / "Archipelago"), mode,
                **options,
            )
            self.children.append(child)
            return child

        with patch("generation.asyncio.create_subprocess_exec", side_effect=spawn):
            return await asyncio.wait_for(self.engine._run_attempt(
                key="123-456", players=self.root / "Players", user_dir=self.root / "user",
                out=self.root / "output", override_stems=[], player_count=1,
                race=False, spoiler=False, seed=123, progress=None,
            ), timeout=15)

    @staticmethod
    def core_mode(log):
        return next(json.loads(line.removeprefix("CORE_MODE:"))
                    for line in log.splitlines() if line.startswith("CORE_MODE:"))

    async def test_real_core_assertion_differs_between_debug_and_release_execution(self):
        environment = dict(os.environ, PYTHONOPTIMIZE="0", PYTHONDONTWRITEBYTECODE="1")
        debug_child = await self.original_spawn(
            sys.executable, str(self.probe), str(ROOT / "Archipelago"), "duplicates",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=environment,
        )
        self.children.append(debug_child)
        debug_output, _ = await asyncio.wait_for(debug_child.communicate(), timeout=15)
        debug_log = debug_output.decode("utf-8", errors="replace")
        self.assertNotEqual(debug_child.returncode, 0)
        self.assertIn("AssertionError: Offline repeated location already exists in the location cache.", debug_log)
        self.assertEqual(self.core_mode(debug_log), {"optimize": 0, "debug": True, "docstrings": True})

        rc, log = await self.run_generation_probe()

        self.assertEqual(rc, 0, log)
        self.assertIn("DUPLICATE_FIXTURE_ACCEPTED", log)
        self.assertEqual(self.core_mode(log), {"optimize": 1, "debug": False, "docstrings": True})
        self.assertFalse(self.engine._active_processes)

    async def test_inherited_optimization_two_is_overridden_only_for_generator(self):
        parent_mode = sys.flags.optimize
        with patch.dict(os.environ, {"PYTHONOPTIMIZE": "2"}):
            rc, log = await self.run_generation_probe()

            self.assertEqual(rc, 0, log)
            self.assertEqual(self.core_mode(log), {"optimize": 1, "debug": False, "docstrings": True})
            self.assertEqual(self.launches[0][1]["PYTHONOPTIMIZE"], "1")
            self.assertEqual(os.environ["PYTHONOPTIMIZE"], "2")
            # Preflight, hints and the parent retain their existing environment.
            self.assertEqual(self.engine._env()["PYTHONOPTIMIZE"], "2")
            self.assertEqual(sys.flags.optimize, parent_mode)

    async def test_explicit_validation_errors_still_fail_in_release_mode(self):
        rc, log = await self.run_generation_probe("explicit_error")

        self.assertNotEqual(rc, 0)
        self.assertIn("ValueError: Offline explicit validation is still enforced", log)
        self.assertNotIn("DUPLICATE_FIXTURE_ACCEPTED", log)
        self.assertEqual(self.core_mode(log)["optimize"], 1)
        self.assertFalse(self.engine._active_processes)


if __name__ == "__main__":
    unittest.main()

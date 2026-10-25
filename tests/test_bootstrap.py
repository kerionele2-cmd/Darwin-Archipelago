"""Bootstrap checks use isolated fixtures and mocked installers only."""
from __future__ import annotations

import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import bootstrap_archipelago as bootstrap


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-bootstrap-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.venv = self.root / ".venv"
        self.ap = self.root / "Archipelago"
        self.ap.mkdir()
        self.paths = patch.multiple(bootstrap, ROOT=self.root, VENV=self.venv, AP_DIR=self.ap)
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def fake_python(self):
        py = bootstrap.venv_python()
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text("isolated fake executable")
        return py

    def world_requirements(self):
        core = self.ap / "requirements.txt"
        core.write_text("example-core==1.0\n")
        (self.ap / "ModuleUpdate.py").write_text("# fixture\n")
        paths = []
        for name in ("zeta", "alpha"):
            req = self.ap / "worlds" / name / "requirements.txt"
            req.parent.mkdir(parents=True)
            req.write_text("example-world==1.0 --hash=sha256:fixture\n")
            paths.append(req)
        return core, sorted(paths)

    def test_platform_python_paths(self):
        with patch.object(bootstrap, "os", SimpleNamespace(name="nt")):
            self.assertEqual(bootstrap.venv_python(), self.venv / "Scripts" / "python.exe")
        with patch.object(bootstrap, "os", SimpleNamespace(name="posix")):
            self.assertEqual(bootstrap.venv_python(), self.venv / "bin" / "python")

    def test_valid_existing_environment_is_reused_and_refresh_is_repeatable(self):
        py = self.fake_python()
        sentinel = self.venv / "keep.txt"
        sentinel.write_text("preserve this environment")
        with patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(stdout="3.12 64\n")) as probe, \
                patch.object(bootstrap, "run") as install, \
                patch.object(bootstrap.venv, "EnvBuilder") as builder:
            bootstrap.create_venv()
            bootstrap.create_venv()
        builder.assert_not_called()
        self.assertEqual(probe.call_count, 2)
        self.assertTrue(all(call.kwargs["check"] for call in probe.call_args_list))
        self.assertEqual(install.call_count, 4)
        self.assertEqual(install.call_args_list[0].args[0], [
            str(py), "-m", "pip", "install", "--upgrade", "pip", "setuptools>=75,<81", "wheel",
        ])
        self.assertEqual(install.call_args_list[1].args[0][-2:], ["-r", str(self.root / "requirements.txt")])
        self.assertEqual(sentinel.read_text(), "preserve this environment")
        self.assertEqual(py.read_text(), "isolated fake executable")

    def test_new_environment_is_created_once_then_reused(self):
        builder = Mock()
        builder.create.side_effect = lambda _: self.fake_python()
        with patch.object(bootstrap.venv, "EnvBuilder", return_value=builder) as factory, \
                patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(stdout="3.12 64")), \
                patch.object(bootstrap, "run"):
            bootstrap.create_venv()
            bootstrap.create_venv()
        factory.assert_called_once_with(with_pip=True, symlinks=bootstrap.os.name != "nt")
        builder.create.assert_called_once_with(self.venv)

    def test_incompatible_environment_is_preserved(self):
        for version in ("3.11 64", "3.12 32"):
            py = self.fake_python()
            with self.subTest(version=version), \
                    patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(stdout=version)), \
                    patch.object(bootstrap, "run") as install, \
                    patch.object(bootstrap.venv, "EnvBuilder") as builder:
                with self.assertRaises(RuntimeError):
                    bootstrap.create_venv()
                install.assert_not_called()
                builder.assert_not_called()
                self.assertEqual(py.read_text(), "isolated fake executable")

    def test_unverifiable_environment_is_preserved(self):
        py = self.fake_python()
        with patch.object(bootstrap.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "fake-probe")), \
                patch.object(bootstrap, "run") as install:
            with self.assertRaises(RuntimeError):
                bootstrap.create_venv()
        install.assert_not_called()
        self.assertTrue(py.exists())

    def test_existing_unrecognized_environment_is_not_removed(self):
        self.venv.mkdir()
        important = self.venv / "keep.txt"
        important.write_text("keep")
        with patch.object(bootstrap.venv, "EnvBuilder") as builder:
            with self.assertRaises(RuntimeError):
                bootstrap.create_venv()
        builder.assert_not_called()
        self.assertEqual(important.read_text(), "keep")

    def test_commands_are_noninteractive_and_preserve_failures(self):
        with patch.object(bootstrap.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "fake-pip")) as command:
            with self.assertRaises(subprocess.CalledProcessError):
                bootstrap.run(["fake-python", "-m", "pip", "install", "package"], cwd=self.root)
        kwargs = command.call_args.kwargs
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["cwd"], str(self.root))
        self.assertEqual(kwargs["env"]["PIP_NO_INPUT"], "1")
        self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_core_and_every_world_are_installed_with_original_constraints(self):
        core, worlds = self.world_requirements()
        originals = {p: p.read_bytes() for p in [core, *worlds]}
        with patch.object(bootstrap, "run") as run:
            bootstrap.install_archipelago_dependencies()
        calls = run.call_args_list
        self.assertEqual(calls[0].args[0][-2:], ["-r", str(core)])
        self.assertEqual([c.args[0][-3] for c in calls[1:-1]], [str(p) for p in worlds])
        for call in calls[1:-1]:
            self.assertEqual(call.args[0][-2:], ["--constraint", str(core)])
        self.assertEqual(calls[-1].args[0][-2:], ["pip", "check"])
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)

    def test_dependency_failure_stops_before_readiness_or_configuration(self):
        self.world_requirements()
        with patch.object(bootstrap, "check_python"), \
                patch.object(bootstrap, "verify_bundled_archipelago"), \
                patch.object(bootstrap, "detect_version", return_value="0.6.8"), \
                patch.object(bootstrap, "create_venv"), \
                patch.object(bootstrap, "install_archipelago_dependencies", side_effect=subprocess.CalledProcessError(1, "fake-pip")), \
                patch.object(bootstrap, "make_env") as configure:
            with self.assertRaises(subprocess.CalledProcessError):
                bootstrap.main()
        configure.assert_not_called()

    def test_each_install_command_propagates_its_failure(self):
        self.world_requirements()
        with patch.object(bootstrap, "run", side_effect=subprocess.CalledProcessError(1, "fake-pip")) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                bootstrap.install_archipelago_dependencies()
        self.assertEqual(run.call_count, 1)

    def test_configuration_template_does_not_overwrite_existing_settings(self):
        template = self.root / ".env.example"
        template.write_text("DISCORD_TOKEN=\n")
        bootstrap.make_env()
        self.assertEqual((self.root / ".env").read_text(), "DISCORD_TOKEN=\n")
        (self.root / ".env").write_text("OPERATOR_NAME=keep-local\n")
        bootstrap.make_env()
        self.assertEqual((self.root / ".env").read_text(), "OPERATOR_NAME=keep-local\n")

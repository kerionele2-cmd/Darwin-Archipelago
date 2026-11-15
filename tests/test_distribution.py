from pathlib import Path
import tempfile
import unittest
import zipfile

from crear_distribucion import REQUIRED_ROOT_FILES, empaquetar
from runtime_common import REQUIRED_ARCHIPELAGO_RUNTIME_FILES


class DistributionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-distribution-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "source"
        self.root.mkdir()
        self.output = Path(self.tmp.name) / "Farol.zip"
        for name in REQUIRED_ROOT_FILES:
            (self.root / name).write_bytes(f"source {name}".encode())
        for name in REQUIRED_ARCHIPELAGO_RUNTIME_FILES:
            self.write("Archipelago/" + name, b"runtime resource")
        self.write("Archipelago/LICENSE", b"runtime license")

    def write(self, name, content=b"resource"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def names(self):
        with zipfile.ZipFile(self.output) as archive:
            return set(archive.namelist())

    def test_root_has_only_launcher_and_program_folder(self):
        self.write("VERSION.txt", b"version")
        self.write("start.bat", b"legacy")
        self.write("Darwin_Panel.bat", b"legacy")
        self.write("README.md", b"developer docs")
        self.write("crear_paquete_amigos.py", b"export helper")
        self.write("tests/test_private.py", b"test")
        self.write("vigia/vigia.py", b"optional watcher")
        self.write("actualizaciones/old.zip", b"old release")

        self.assertEqual(empaquetar(self.root, self.output), self.output)

        names = self.names()
        self.assertEqual({n.split("/", 1)[0] for n in names}, {"INICIAR.vbs", "Farol"})
        self.assertIn("Farol/INICIAR.bat", names)
        self.assertIn("Farol/iniciar_darwin.py", names)
        self.assertIn("Farol/session_overview.py", names)
        self.assertIn("Farol/VERSION.txt", names)
        self.assertNotIn("Farol/crear_paquete_amigos.py", names)
        self.assertNotIn("Farol/start.bat", names)
        self.assertFalse(any("actualizaciones/" in name or "/tests/" in name for name in names))

    def test_private_files_roms_and_caches_are_not_exported(self):
        excluded = (
            ".env", ".venv/Scripts/python.exe", "data/.archipelago-webhost-session.json",
            "data/sessions/123-456/state.json", ".git/config", "__pycache__/bot.pyc",
            "Archipelago/.env", "Archipelago/_persistent_storage.yaml", "Archipelago/host.yaml",
            "Archipelago/logs/server.txt", "Archipelago/output/seed.zip", "Archipelago/Players/player.yaml",
            "Archipelago/.github/workflows/job.yml", "Archipelago/worlds/game/__pycache__/data.pyc",
            "Archipelago/dk64.z64", "Archipelago/worlds/game/private.n64",
        )
        for name in excluded:
            self.write(name, b"private-marker-do-not-export")

        empaquetar(self.root, self.output)

        with zipfile.ZipFile(self.output) as archive:
            for name in archive.namelist():
                self.assertNotIn(b"private-marker-do-not-export", archive.read(name), name)
            self.assertIn("Farol/.env.example", archive.namelist())

    def test_runtime_binary_and_zip_resources_are_byte_exact(self):
        resources = {
            "Archipelago/data/basepatch.bsdiff4": b"\x00patch\xff",
            "Archipelago/worlds/oot/data/resources.zip": b"\x00compressed-resource\xff",
            "Archipelago/worlds/sm/data/base.ips": b"PATCH\x00EOF",
            "Archipelago/worlds/game/data/logic.bin": b"\x01\x02binary\xff",
            "Archipelago/worlds/game/requirements.txt": b"package==1.0\n",
            "Archipelago/worlds/game/data/config.json": b'{"game":"data"}',
        }
        for name, body in resources.items():
            self.write(name, body)

        empaquetar(self.root, self.output)

        with zipfile.ZipFile(self.output) as archive:
            self.assertIsNone(archive.testzip())
            for name, body in resources.items():
                self.assertEqual(archive.read("Farol/" + name), body)

    def test_missing_entrypoint_fails_without_replacing_existing_archive(self):
        self.output.write_bytes(b"existing-user-output")
        (self.root / "iniciar_darwin.py").unlink()

        with self.assertRaisesRegex(ValueError, "iniciar_darwin.py"):
            empaquetar(self.root, self.output)

        self.assertEqual(self.output.read_bytes(), b"existing-user-output")

    def test_missing_generated_runtime_resource_cannot_ship_incomplete_generator(self):
        (self.root / "Archipelago/worlds/lingo/data/generated.dat").unlink()
        with self.assertRaisesRegex(ValueError, "generated.dat"):
            empaquetar(self.root, self.output)
        self.assertFalse(self.output.exists())

    def test_symlinked_app_file_cannot_export_external_content(self):
        outside = Path(self.tmp.name) / "private.py"
        outside.write_bytes(b"private-external-marker")
        target = self.root / "bot.py"
        target.unlink()
        try:
            target.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")

        with self.assertRaisesRegex(ValueError, "enlace"):
            empaquetar(self.root, self.output)

        self.assertFalse(self.output.exists())

    def test_symlinked_runtime_directory_cannot_export_external_content(self):
        outside = Path(self.tmp.name) / "private-dir"
        outside.mkdir()
        (outside / "private.txt").write_text("private")
        target = self.root / "Archipelago" / "external"
        try:
            target.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")

        with self.assertRaisesRegex(ValueError, "enlace"):
            empaquetar(self.root, self.output)

        self.assertFalse(self.output.exists())

    def test_private_symlink_directory_is_not_traversed(self):
        outside = Path(self.tmp.name) / "private-dir"
        outside.mkdir()
        (outside / "secret.txt").write_text("private")
        target = self.root / "data"
        try:
            target.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")

        empaquetar(self.root, self.output)

        self.assertFalse(any("secret" in name for name in self.names()))

    def test_archive_cannot_replace_a_selected_program_file(self):
        destination = self.root / "bot.py"
        previous = destination.read_bytes()
        with self.assertRaisesRegex(ValueError, "reemplazar"):
            empaquetar(self.root, destination)
        self.assertEqual(destination.read_bytes(), previous)

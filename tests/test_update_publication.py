"""Update artifacts are deterministic, complete, and contain only program files."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from crear_distribucion import APP_MODULES
import publicar_actualizacion as publisher


class UpdatePublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="darwin-update-publication-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "source"
        self.root.mkdir()
        self.output = self.root / "actualizaciones"
        self.names = (*APP_MODULES, "VERSION.txt", ".env.example", "requirements.txt")
        for name in self.names:
            (self.root / name).write_text(f"# Fixture for {name}\n", encoding="utf-8")
        (self.root / "VERSION.txt").write_text(
            "Darwin Archipelago REMAKE 1.4.0\nBase Archipelago: 0.6.8 runtime completo\n", encoding="utf-8",
        )
        (self.root / "requirements.txt").write_bytes(b"offline-package==1.0\n")
        # --origen files are never imported. The publication command uses its
        # installed updater contract, which is represented by this fixture.
        self.contract = SimpleNamespace(UPDATABLE_FILES=self.names)
        module_patch = patch.dict("sys.modules", actualizador=self.contract)
        module_patch.start()
        self.addCleanup(module_patch.stop)

    def package(self, manifest):
        return self.output / "paquetes" / manifest["package"].rsplit("/", 1)[1]

    def publish(self, **options):
        return publisher.publicar(self.root, **options)

    def old_manifest(self):
        self.output.mkdir(exist_ok=True)
        path = self.output / "update.json"
        path.write_bytes(b'{"previous":"working-publication"}\n')
        return path, path.read_bytes()

    def test_complete_verified_code_package_and_manual_alias_exclude_private_state(self):
        private_names = (
            ".env", "permisos_discord.json", "data/sessions/123-456/state.json",
            ".updates/settings.json", ".venv/Scripts/python.exe", "Archipelago/worlds/custom.apworld",
        )
        for name in private_names:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"private-publication-sentinel")

        manifest = self.publish(notas="Actualizaciones automáticas.")
        package = self.package(manifest)
        body = package.read_bytes()
        self.assertEqual(manifest["version"], "1.4.0")
        self.assertEqual(manifest["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(manifest["size"], len(body))
        self.assertEqual(manifest["requirements_sha256"], hashlib.sha256(
            (self.root / "requirements.txt").read_bytes()).hexdigest())
        self.assertEqual(manifest["python"], "3.12")
        self.assertEqual(manifest["archipelago"], "0.6.8")
        self.assertEqual((self.output / "actualizaciones_automaticas.zip").read_bytes(), body)
        self.assertEqual(json.loads((self.output / "update.json").read_text()), manifest)
        self.assertRegex(package.name, r"^darwin-bot-1\.4\.0-[0-9a-f]{12}\.zip$")
        with zipfile.ZipFile(package) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(set(archive.namelist()), {f"Darwin/{name}" for name in self.names})
            for name in self.names:
                self.assertEqual(archive.read(f"Darwin/{name}"), (self.root / name).read_bytes())
            for info in archive.infolist():
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertNotIn(b"private-publication-sentinel", archive.read(info))

    def test_farol_name_keeps_the_update_contract_used_by_installed_darwin_clients(self):
        (self.root / "VERSION.txt").write_text(
            "Farol Archipelago REMAKE 1.6.0\nBase Archipelago: 0.6.8 runtime completo\n")
        manifest = self.publish()
        self.assertEqual(manifest["version"], "1.6.0")
        self.assertIn("/darwin-bot-1.6.0-", manifest["package"])
        with zipfile.ZipFile(self.package(manifest)) as archive:
            self.assertEqual({name.split("/")[0] for name in archive.namelist()}, {"Darwin"})
            self.assertIn(b"Farol Archipelago", archive.read("Darwin/VERSION.txt"))

    def test_unchanged_content_has_identical_hash_despite_mtime_and_notes_changes(self):
        first = self.publish(notas="First notes")
        package = self.package(first)
        initial_stamp = package.stat().st_mtime_ns
        for name in self.names:
            os.utime(self.root / name, (1800000000, 1800000000))
        second = self.publish(notas="Different notes")
        self.assertEqual(second["sha256"], first["sha256"])
        self.assertEqual(second["package"], first["package"])
        self.assertEqual(package.stat().st_mtime_ns, initial_stamp)
        self.assertEqual(len(list((self.output / "paquetes").glob("*.zip"))), 1)
        self.assertEqual(second["notes"], "Different notes")

    def test_missing_program_module_preserves_the_previous_manifest(self):
        manifest, previous = self.old_manifest()
        (self.root / "actualizador.py").unlink()
        with self.assertRaisesRegex(ValueError, "actualizador.py"):
            self.publish()
        self.assertEqual(manifest.read_bytes(), previous)
        self.assertFalse((self.output / "actualizaciones_automaticas.zip").exists())

    def test_private_or_incomplete_updater_contract_cannot_publish(self):
        manifest, previous = self.old_manifest()
        for names in (self.names + (".env",), self.names[1:], self.names + ("BOT.PY",)):
            with self.subTest(names=names):
                self.contract.UPDATABLE_FILES = names
                with self.assertRaisesRegex(ValueError, "lista del actualizador"):
                    self.publish()
                self.assertEqual(manifest.read_bytes(), previous)

    def test_invalid_version_or_changed_archipelago_abi_cannot_publish(self):
        manifest, previous = self.old_manifest()
        for version in (
            "Darwin Archipelago REMAKE 01.4.0\nBase Archipelago: 0.6.8 runtime completo\n",
            "Darwin Archipelago REMAKE 1.1000000.0\nBase Archipelago: 0.6.8 runtime completo\n",
            "Darwin Archipelago REMAKE 1.4.0-dev\nBase Archipelago: 0.6.8 runtime completo\n",
            "Darwin Archipelago REMAKE 1.4.0\nBase Archipelago: 0.7.0 runtime completo\n",
            "unknown\n",
        ):
            with self.subTest(version=version):
                (self.root / "VERSION.txt").write_text(version)
                with self.assertRaises(ValueError):
                    self.publish()
                self.assertEqual(manifest.read_bytes(), previous)

    def test_program_symlink_is_rejected_before_publication(self):
        manifest, previous = self.old_manifest()
        outside = self.root.parent / "private.py"
        outside.write_bytes(b"private-symlink-marker")
        target = self.root / "bot.py"
        target.unlink()
        try:
            target.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        with self.assertRaisesRegex(ValueError, "enlace"):
            self.publish()
        self.assertEqual(manifest.read_bytes(), previous)

    def test_symlinked_package_directory_does_not_export_elsewhere(self):
        manifest, previous = self.old_manifest()
        outside = self.root.parent / "external-publication"
        outside.mkdir()
        try:
            (self.output / "paquetes").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        with self.assertRaisesRegex(ValueError, "enlaces"):
            self.publish()
        self.assertEqual(manifest.read_bytes(), previous)
        self.assertFalse(list(outside.iterdir()))

    def test_manifest_link_is_never_replaced_or_written_through(self):
        self.output.mkdir()
        outside = self.root.parent / "keep.json"
        outside.write_bytes(b"private-settings")
        try:
            (self.output / "update.json").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        with self.assertRaisesRegex(ValueError, "enlace"):
            self.publish()
        self.assertEqual(outside.read_bytes(), b"private-settings")
        self.assertFalse((self.output / "paquetes").exists())

    def test_existing_immutable_package_is_not_overwritten_if_corrupted(self):
        first = self.publish()
        manifest = self.output / "update.json"
        previous = manifest.read_bytes()
        package = self.package(first)
        package.write_bytes(b"existing-different-content")
        with self.assertRaisesRegex(ValueError, "inmutable"):
            self.publish()
        self.assertEqual(package.read_bytes(), b"existing-different-content")
        self.assertEqual(manifest.read_bytes(), previous)

    def test_failed_manual_alias_write_does_not_advertise_the_new_package(self):
        manifest, previous = self.old_manifest()
        write = publisher._atomic_write
        def fail_alias(path, body):
            if path.name == "actualizaciones_automaticas.zip":
                raise OSError("offline publication fixture")
            return write(path, body)
        with patch.object(publisher, "_atomic_write", side_effect=fail_alias):
            with self.assertRaisesRegex(OSError, "publication fixture"):
                self.publish()
        self.assertEqual(manifest.read_bytes(), previous)

    def test_manifest_is_published_only_after_complete_verified_artifact_and_alias(self):
        writes = []
        write = publisher._atomic_write
        def observed(path, body):
            writes.append(path.name)
            if path.name == "update.json":
                manifest = json.loads(body)
                package = self.package(manifest)
                self.assertTrue(package.is_file())
                self.assertEqual((self.output / "actualizaciones_automaticas.zip").read_bytes(), package.read_bytes())
                with zipfile.ZipFile(package) as archive:
                    self.assertIsNone(archive.testzip())
            return write(path, body)
        with patch.object(publisher, "_atomic_write", side_effect=observed):
            self.publish()
        self.assertEqual(writes, ["actualizaciones_automaticas.zip", "update.json"])

    def test_large_selected_file_cannot_publish_a_partial_manifest(self):
        manifest, previous = self.old_manifest()
        with patch.object(publisher, "MAX_FILE_BYTES", 100):
            (self.root / "bot.py").write_bytes(b"x" * 101)
            with self.assertRaisesRegex(ValueError, "supera el límite"):
                self.publish()
        self.assertEqual(manifest.read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()

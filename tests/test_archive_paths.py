"""Read saved seeds after a folder move without selecting another session's ZIP."""
from __future__ import annotations

from pathlib import Path, PureWindowsPath
import json
import tempfile
from types import SimpleNamespace
import unittest

from storage import SessionStore


class ArchivePathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = SessionStore(SimpleNamespace(data_dir=self.root / "data"))
        self.key = "123-456"
        self.store.save(self.key, self.store._default())

    def saved_path(self, value):
        state = self.store.load(self.key)
        state["generation"] = {"archive": value, "created_at": 1.0}
        self.store.save(self.key, state)

    def archive(self, name="AP_same_seed.zip", *, key=None):
        output = self.store.session_dir(key or self.key) / "output"
        output.mkdir(parents=True, exist_ok=True)
        path = output / name
        path.write_bytes(b"unchanged seed bytes")
        return path

    def symlink(self, link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are unavailable")

    def test_existing_plain_external_archive_keeps_precedence(self):
        local = self.archive()
        external = self.root / local.name
        external.write_bytes(b"explicitly stored external seed")
        self.saved_path(str(external))

        self.assertEqual(self.store.generated_archive(self.key), external)

    def test_moved_posix_archive_resolves_exact_local_file_without_writing_state(self):
        local = self.archive()
        self.saved_path(str(self.root / "old-installation" / "output" / local.name))
        state_path = self.store.state_path(self.key)
        before = state_path.read_bytes()
        modified = state_path.stat().st_mtime_ns

        self.assertEqual(self.store.generated_archive(self.key), local)
        self.assertEqual(local.read_bytes(), b"unchanged seed bytes")
        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(state_path.stat().st_mtime_ns, modified)

    def test_windows_saved_path_recovers_the_same_filename_on_any_platform(self):
        local = self.archive()
        self.saved_path(str(PureWindowsPath(r"Z:\old-darwin\data\sessions\123-456\output") / local.name))

        self.assertEqual(self.store.generated_archive(self.key), local)

    def test_missing_archive_never_chooses_a_different_or_newest_zip(self):
        self.archive("AP_newer_seed.zip")
        self.saved_path(str(self.root / "old-installation" / "AP_missing_seed.zip"))

        self.assertIsNone(self.store.generated_archive(self.key))

    def test_same_filename_in_another_session_or_imports_is_not_a_fallback(self):
        other = self.archive(key="123-789")
        imported = self.store.config.data_dir / "imports" / other.name
        imported.write_bytes(b"another seed")
        self.saved_path(str(self.root / "old-installation" / other.name))

        self.assertIsNone(self.store.generated_archive(self.key))

    def test_lookup_does_not_create_missing_output_directory(self):
        self.saved_path(str(self.root / "old-installation" / "AP_missing.zip"))
        output = self.store.session_dir(self.key) / "output"

        self.assertIsNone(self.store.generated_archive(self.key))
        self.assertFalse(output.exists())

    def test_file_symlink_is_rejected_even_if_its_target_exists(self):
        local = self.archive()
        outside = self.root / "redirect.zip"
        self.symlink(outside, local)
        self.saved_path(str(outside))

        self.assertIsNone(self.store.generated_archive(self.key))

    def test_output_directory_symlink_cannot_supply_a_fallback(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "AP_same_seed.zip").write_bytes(b"outside seed")
        output = self.store.session_dir(self.key) / "output"
        self.symlink(output, outside, directory=True)
        self.saved_path(str(self.root / "old-installation" / "AP_same_seed.zip"))

        self.assertIsNone(self.store.generated_archive(self.key))

    def test_linked_state_cannot_redirect_the_archive_lookup(self):
        local = self.archive()
        external_state = self.root / "outside-state.json"
        external_state.write_text(json.dumps({"generation": {"archive": str(local)}}))
        state = self.store.state_path(self.key)
        state.unlink()
        self.symlink(state, external_state)

        self.assertIsNone(self.store.generated_archive(self.key))

    def test_traversal_and_invalid_values_do_not_resolve_a_local_archive(self):
        local = self.archive()
        for saved in ("../" + local.name, str(PureWindowsPath(r"C:\old\..") / local.name), 123, "", "AP\0.zip"):
            with self.subTest(saved=saved):
                self.saved_path(saved)
                self.assertIsNone(self.store.generated_archive(self.key))
        for key in ("../123-456", "123/456", "", None):
            with self.subTest(key=key):
                self.assertIsNone(self.store.generated_archive(key))


if __name__ == "__main__":
    unittest.main()

"""Real-file removal and persistent history suppression; no Discord or network."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from storage import SessionStore, StateError


class InputRemovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-input-removal-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.config = SimpleNamespace(data_dir=self.data, max_players=999, max_apworlds=999)
        self.store = SessionStore(self.config)
        self.key = "123-456"
        self.store.save(self.key, self.store._default())

    async def yaml(self, filename="player.yaml", *, attachment_id=11, message_id=100, uploader_id=7):
        return await self.store.add_yaml(
            self.key, filename=filename, original_name=filename,
            content=f"name: {filename}\ngame: APQuest\n".encode(),
            uploader_id=uploader_id, source_message_id=message_id,
            source_attachment_id=attachment_id, slots=[filename], games=["APQuest"], document_count=1,
        )

    async def apworld(self, filename="world.apworld", *, attachment_id=12, message_id=100, uploader_id=7):
        return await self.store.add_apworld(
            self.key, filename=filename, original_name=filename,
            content=b"saved-world", uploader_id=uploader_id,
            source_message_id=message_id, source_attachment_id=attachment_id,
            game="Offline", world_version="1", package_root="offline", sha256=filename,
        )

    async def test_removal_suppresses_original_and_aliases_but_preserves_other_feedback(self):
        await self.yaml()
        await self.apworld()
        self.store.set_ui(self.key, attachment_check_aliases={
            "21": {"message_id": 200, "kind": "yaml", "filename": "player.yaml"},
            "22": {"message_id": 300, "kind": "apworld", "filename": "world.apworld"},
        }, attachment_check_retry_message_ids=[100, 200, 300, 400])
        state = self.store.load(self.key)
        state["generation"] = {"archive": "old.zip"}
        state["completion"] = {"announced": True}
        self.store.save(self.key, state)

        self.assertTrue(await self.store.remove_input(self.key, "yaml", "player.yaml", requester_id=7))

        self.assertFalse((self.store.session_dir(self.key) / "Players" / "player.yaml").exists())
        self.assertTrue((self.store.session_dir(self.key) / "APWorlds" / "world.apworld").is_file())
        state = self.store.load(self.key)
        self.assertEqual(state["yamls"], {})
        self.assertEqual(state["slot_owners"], {})
        self.assertEqual(state["generation"], {})
        self.assertEqual(state["completion"], {})
        self.assertEqual(set(state["ui"]["attachment_check_aliases"]), {"22"})
        # Message 100 still carries the other saved file.
        self.assertEqual(state["ui"]["attachment_check_retry_message_ids"], [100, 300, 400])
        reloaded = SessionStore(self.config)
        self.assertEqual(reloaded.suppressed_attachment_ids(self.key), {11, 21})
        self.assertFalse(await reloaded.remove_input(self.key, "yaml", "player.yaml", organizer=True))
        self.assertEqual(reloaded.suppressed_attachment_ids(self.key), {11, 21})

    async def test_reupload_with_new_attachment_id_can_be_saved(self):
        await self.yaml()
        await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        await self.yaml(attachment_id=50, message_id=500)
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11})
        self.assertEqual(self.store.source_attachment_ids(self.key), {50})

    async def test_message_removal_can_keep_other_attachments_in_same_message(self):
        await self.yaml()
        await self.apworld()
        await self.yaml("other.yaml", attachment_id=13, message_id=200)

        self.assertEqual(await self.store.remove_by_message(self.key, 100, {12}), (1, 0))

        self.assertEqual([record.filename for record in self.store.yaml_records(self.key)], ["other.yaml"])
        self.assertEqual([record.filename for record in self.store.apworld_records(self.key)], ["world.apworld"])
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11})
        self.assertEqual(await self.store.remove_by_message(self.key, 100), (0, 1))
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11, 12})

    async def test_deleting_only_duplicate_alias_message_preserves_original_file(self):
        await self.yaml()
        self.store.set_ui(self.key, attachment_check_aliases={
            "21": {"message_id": 200, "kind": "yaml", "filename": "player.yaml"},
        })
        self.assertEqual(await self.store.remove_by_message(self.key, 200), (0, 0))
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), set())

    async def test_clear_removes_only_requesters_inputs_and_then_organizer_can_remove_rest(self):
        await self.yaml()
        await self.yaml("other.yaml", attachment_id=13, message_id=200, uploader_id=8)
        await self.apworld()
        self.assertEqual(await self.store.clear_inputs(self.key, requester_id=7, organizer=False), (1, 1))
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11, 12})
        self.assertEqual([record.filename for record in self.store.yaml_records(self.key)], ["other.yaml"])
        self.assertEqual(await self.store.clear_inputs(self.key, requester_id=7, organizer=True), (1, 0))
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11, 12, 13})

    async def test_uploader_and_assigned_owner_permissions_are_preserved(self):
        await self.yaml()
        with self.assertRaises(StateError):
            await self.store.remove_input(self.key, "yaml", "player.yaml", requester_id=8)
        self.store.ensure_discord_player(self.key, 8, name="Assigned")
        self.store.assign_input_owner(self.key, "yaml", "player.yaml", "discord:8")
        self.assertTrue(await self.store.remove_input(self.key, "yaml", "player.yaml", requester_id=8))

    async def test_stale_file_fingerprint_is_checked_after_waiting_for_lock(self):
        await self.yaml()
        old_sha = self.store.yaml_records(self.key)[0].sha256
        await self.store.lock(self.key).acquire()
        removal = asyncio.create_task(self.store.remove_input(
            self.key, "yaml", "player.yaml", organizer=True, expected_sha256=old_sha,
        ))
        await asyncio.sleep(0)
        data = self.store.load(self.key)
        data["yamls"]["player.yaml"]["sha256"] = "replacement-hash"
        self.store.save(self.key, data)
        self.store.lock(self.key).release()
        with self.assertRaises(StateError):
            await removal
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), set())

    async def test_invalid_keys_kinds_and_filenames_cannot_escape(self):
        await self.yaml()
        important = self.root / "important.yaml"
        important.write_text("keep")
        for key in ("../outside", "a/b", "a\\b", "", None):
            with self.subTest(key=key), self.assertRaises(StateError):
                await self.store.remove_input(key, "yaml", "player.yaml", organizer=True)
        for kind in ("YAML", "other", "", None):
            with self.subTest(kind=kind), self.assertRaises(StateError):
                await self.store.remove_input(self.key, kind, "player.yaml", organizer=True)
        for filename in ("../important.yaml", "..", "a/b.yaml", "a\\b.yaml", "C:foo.yaml", "a\x00b"):
            with self.subTest(filename=filename), self.assertRaises(StateError):
                await self.store.remove_input(self.key, "yaml", filename, organizer=True)
        self.assertEqual(important.read_text(), "keep")
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)

    async def test_linked_file_or_directory_is_rejected_without_touching_target(self):
        await self.yaml()
        external = self.root / "external"
        external.mkdir()
        important = external / "player.yaml"
        important.write_text("keep")
        filename = self.store.session_dir(self.key) / "Players" / "player.yaml"
        filename.unlink()
        filename.symlink_to(important)
        with self.assertRaises(StateError):
            await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        self.assertEqual(important.read_text(), "keep")
        filename.unlink()
        filename.parent.rmdir()
        filename.parent.symlink_to(external, target_is_directory=True)
        with self.assertRaises(StateError):
            await self.store.clear_inputs(self.key, requester_id=7, organizer=True)
        self.assertEqual(important.read_text(), "keep")

    async def test_linked_state_temporary_file_cannot_redirect_atomic_save(self):
        await self.yaml()
        important = self.root / "important.txt"
        important.write_text("keep")
        self.store.state_path(self.key).with_suffix(".tmp").symlink_to(important)
        with self.assertRaises(StateError):
            await self.store.remove_by_message(self.key, 100)
        self.assertEqual(important.read_text(), "keep")
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())

    async def test_locked_file_reports_failure_and_keeps_its_record(self):
        await self.yaml()
        original_replace = Path.replace
        target = self.store.session_dir(self.key) / "Players" / "player.yaml"
        def fail_target(path, *args, **kwargs):
            if path == target:
                raise PermissionError("offline locked file")
            return original_replace(path, *args, **kwargs)
        with patch.object(Path, "replace", new=fail_target), self.assertRaises(StateError):
            await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        self.assertTrue(target.is_file())
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), set())
        self.assertTrue(await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True))

    async def test_partial_batch_failure_records_successful_removals_for_safe_retry(self):
        await self.yaml()
        await self.apworld()
        original_replace = Path.replace
        target = self.store.session_dir(self.key) / "APWorlds" / "world.apworld"
        def fail_target(path, *args, **kwargs):
            if path == target:
                raise PermissionError("offline locked file")
            return original_replace(path, *args, **kwargs)
        with patch.object(Path, "replace", new=fail_target), self.assertRaises(StateError):
            await self.store.clear_inputs(self.key, requester_id=7, organizer=True)
        self.assertEqual(self.store.yaml_records(self.key), [])
        self.assertEqual(len(self.store.apworld_records(self.key)), 1)
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11})
        self.assertEqual(await self.store.clear_inputs(self.key, requester_id=7, organizer=True), (0, 1))
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11, 12})

    async def test_state_save_failure_restores_file_and_can_be_retried(self):
        await self.yaml()
        with patch.object(self.store, "save", side_effect=PermissionError("offline state locked")):
            with self.assertRaises(StateError):
                await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())
        self.assertFalse(list(self.store.session_dir(self.key).glob("Players/.darwin-remove-*")))
        self.assertTrue(await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True))
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {11})

    async def test_staged_unlink_failure_restores_file_and_metadata(self):
        await self.yaml()
        original_unlink = Path.unlink
        def fail_staged(path, *args, **kwargs):
            if path.name.startswith(".darwin-remove-"):
                raise PermissionError("offline staged unlink blocked")
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", new=fail_staged), self.assertRaises(StateError):
            await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), set())
        self.assertFalse(list(self.store.session_dir(self.key).glob("Players/.darwin-remove-*")))

    async def test_removed_attachment_id_is_rejected_by_ingest_under_lock(self):
        await self.yaml()
        await self.apworld()
        await self.store.clear_inputs(self.key, requester_id=7, organizer=True)
        with self.assertRaises(StateError):
            await self.yaml()
        with self.assertRaises(StateError):
            await self.apworld()
        self.assertEqual(self.store.yaml_records(self.key), [])
        self.assertEqual(self.store.apworld_records(self.key), [])
        self.assertFalse((self.store.session_dir(self.key) / "Players" / "player.yaml").exists())
        self.assertFalse((self.store.session_dir(self.key) / "APWorlds" / "world.apworld").exists())
        await self.yaml(attachment_id=111, message_id=1100)
        await self.apworld(attachment_id=112, message_id=1100)
        self.assertEqual(self.store.source_attachment_ids(self.key), {111, 112})

    async def test_message_tombstone_blocks_inflight_yaml_and_apworld_with_any_attachment_id(self):
        await self.store.remember_deleted_messages(self.key, {100})
        with self.assertRaises(StateError):
            await self.yaml(attachment_id=999)
        with self.assertRaises(StateError):
            await self.apworld(attachment_id=998)
        self.assertEqual(self.store.yaml_records(self.key), [])
        self.assertEqual(self.store.apworld_records(self.key), [])
        reloaded = SessionStore(self.config)
        self.assertEqual(reloaded.suppressed_message_ids(self.key), {100})
        await self.yaml(attachment_id=999, message_id=101)
        self.assertEqual(len(self.store.yaml_records(self.key)), 1)

    async def test_individual_file_removal_does_not_tombstone_its_whole_message(self):
        await self.yaml()
        await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        await self.apworld()
        self.assertEqual(self.store.suppressed_message_ids(self.key), set())
        self.assertEqual(len(self.store.apworld_records(self.key)), 1)

    async def test_message_tombstone_capacity_is_explicit_and_keeps_previous_entries(self):
        await self.store.remember_deleted_messages(self.key, {100, 101})
        with patch.object(self.store, "MAX_REMOVED_ATTACHMENT_IDS", 2), self.assertRaises(StateError):
            await self.store.remember_deleted_messages(self.key, {102})
        self.assertEqual(self.store.suppressed_message_ids(self.key), {100, 101})
        await self.store.remember_deleted_messages("123-999", {100})
        self.assertFalse(self.store.session_dir("123-999").exists())

    async def test_capacity_error_never_discards_older_tombstones_or_deletes_file(self):
        await self.yaml()
        self.store.set_ui(self.key, removed_attachment_ids=[1, 2])
        with patch.object(self.store, "MAX_REMOVED_ATTACHMENT_IDS", 2), self.assertRaises(StateError):
            await self.store.remove_input(self.key, "yaml", "player.yaml", organizer=True)
        self.assertEqual(self.store.suppressed_attachment_ids(self.key), {1, 2})
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())

    async def test_missing_or_retired_session_is_never_recreated(self):
        self.assertFalse(await self.store.remove_input("123-999", "yaml", "player.yaml", organizer=True))
        self.assertEqual(await self.store.clear_inputs("123-999", requester_id=7, organizer=True), (0, 0))
        self.assertFalse(self.store.session_dir("123-999").exists())
        await self.yaml()
        await self.store.lock(self.key).acquire()
        removal = asyncio.create_task(self.store.remove_by_message(self.key, 100))
        await asyncio.sleep(0)
        self.store.retire_session(self.key)
        self.store.lock(self.key).release()
        with self.assertRaises(StateError):
            await removal
        self.assertTrue((self.store.session_dir(self.key) / "Players" / "player.yaml").is_file())

    async def test_noop_clear_does_not_invalidate_existing_generation(self):
        state = self.store.load(self.key)
        state["generation"] = {"archive": "keep.zip"}
        self.store.save(self.key, state)
        self.assertEqual(await self.store.clear_inputs(self.key, requester_id=7, organizer=True), (0, 0))
        self.assertEqual(self.store.load(self.key)["generation"], {"archive": "keep.zip"})


if __name__ == "__main__":
    unittest.main()

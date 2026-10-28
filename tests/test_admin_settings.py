"""Local administrator settings override stale environments without touching games."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import config


ADMIN_ID = 123456789012345678
OLD_ADMIN_ID = 223456789012345678


class AdminSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="darwin-admin-settings-")
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "Darwin"
        self.project.mkdir()
        self.settings = self.project / "permisos_discord.json"
        self.env_file = self.project / ".env"
        self.env_file.write_bytes(
            b"DISCORD_TOKEN=offline-fixture-only\nDATA_DIR=./data\nUNRELATED=keep\n"
        )
        self.session = self.project / "data" / "sessions" / "123-456" / "state.json"
        self.session.parent.mkdir(parents=True)
        self.session.write_bytes(b'{"event":{"creator_user_id":7},"generation":{"archive":"seed.zip"}}')
        self.original = self.env_file.read_bytes(), self.session.read_bytes()

    def write_settings(self, value):
        self.settings.write_text(json.dumps(value), encoding="utf-8")

    def assert_games_and_env_unchanged(self):
        self.assertEqual((self.env_file.read_bytes(), self.session.read_bytes()), self.original)

    def test_absent_local_file_uses_optional_environment_fallback(self):
        self.assertIsNone(config.load_admin_user_id(self.project))
        self.assertIsNone(config.load_admin_user_id(self.project, ""))
        self.assertEqual(config.load_admin_user_id(self.project, str(ADMIN_ID)), ADMIN_ID)
        self.assertFalse(self.settings.exists(), "Reading a fallback must not create local configuration")
        self.assert_games_and_env_unchanged()

    def test_local_file_overrides_blank_and_previous_environment_values(self):
        self.write_settings({"admin_user_id": str(ADMIN_ID)})
        for inherited in ("", str(OLD_ADMIN_ID)):
            with self.subTest(inherited=inherited):
                self.assertEqual(config.load_admin_user_id(self.project, inherited), ADMIN_ID)
        self.assert_games_and_env_unchanged()

    def test_local_file_is_authoritative_for_actual_config_despite_inherited_environment(self):
        self.write_settings({"admin_user_id": str(ADMIN_ID)})
        for inherited in ("", str(OLD_ADMIN_ID)):
            with self.subTest(inherited=inherited):
                with patch.object(config, "ADMIN_SETTINGS_ROOT", self.project), patch.dict(os.environ, {
                    "DISCORD_TOKEN": "offline-fixture-only", "DISCORD_ADMIN_USER_ID": inherited,
                }, clear=True):
                    loaded = config.Config.from_env()
                self.assertEqual(loaded.discord_admin_user_id, ADMIN_ID)

    def test_explicit_blank_or_null_revokes_environment_account(self):
        for value in (None, "", " "):
            with self.subTest(value=value):
                self.write_settings({"admin_user_id": value})
                self.assertIsNone(config.load_admin_user_id(self.project, str(OLD_ADMIN_ID)))
        self.assert_games_and_env_unchanged()

    def test_malformed_or_unknown_schema_does_not_fall_back_to_environment(self):
        for value in (None, [], "user", {}, {"other_id": str(ADMIN_ID)},
                      {"admin_user_id": True}, {"admin_user_id": ADMIN_ID},
                      {"admin_user_id": "name"}, {"admin_user_id": "0"}):
            with self.subTest(value=value):
                self.write_settings(value)
                with self.assertRaises(RuntimeError):
                    config.load_admin_user_id(self.project, str(OLD_ADMIN_ID))
        for content in ("", "{", '{"admin_user_id":'):
            with self.subTest(content=content):
                self.settings.write_text(content, encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    config.load_admin_user_id(self.project, str(OLD_ADMIN_ID))
        self.assert_games_and_env_unchanged()

    def test_existing_unreadable_path_does_not_fall_back_to_environment(self):
        self.settings.mkdir()
        with self.assertRaises(RuntimeError):
            config.load_admin_user_id(self.project, str(OLD_ADMIN_ID))
        self.assert_games_and_env_unchanged()

    def test_saving_settings_preserves_environment_and_session_bytes(self):
        config.save_admin_user_id(self.project, f" {ADMIN_ID} ")
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), {
            "admin_user_id": str(ADMIN_ID),
        })
        self.assertEqual(config.load_admin_user_id(self.project, str(OLD_ADMIN_ID)), ADMIN_ID)
        config.save_admin_user_id(self.project, str(OLD_ADMIN_ID))
        self.assertEqual(config.load_admin_user_id(self.project), OLD_ADMIN_ID)
        self.assert_games_and_env_unchanged()
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)

    def test_saving_blank_disables_administrator_even_with_old_environment(self):
        config.save_admin_user_id(self.project, str(ADMIN_ID))
        config.save_admin_user_id(self.project, "")
        self.assertIsNone(config.load_admin_user_id(self.project, str(OLD_ADMIN_ID)))
        self.assert_games_and_env_unchanged()

    def test_invalid_save_keeps_previous_settings_and_does_not_create_new_file(self):
        for invalid in ("name", f"<@{ADMIN_ID}>", "-1", str(2**64)):
            with self.subTest(invalid=invalid):
                with self.assertRaises(RuntimeError):
                    config.save_admin_user_id(self.project, invalid)
                self.assertFalse(self.settings.exists())
        config.save_admin_user_id(self.project, str(ADMIN_ID))
        before = self.settings.read_bytes()
        with self.assertRaises(RuntimeError):
            config.save_admin_user_id(self.project, "name")
        self.assertEqual(self.settings.read_bytes(), before)
        self.assert_games_and_env_unchanged()

    def test_config_uses_installation_settings_after_working_directory_changes(self):
        self.write_settings({"admin_user_id": str(ADMIN_ID)})
        elsewhere = self.project.parent / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "permisos_discord.json").write_text(
            json.dumps({"admin_user_id": str(OLD_ADMIN_ID)}), encoding="utf-8",
        )
        previous = Path.cwd()
        try:
            os.chdir(elsewhere)
            with patch.object(config, "ADMIN_SETTINGS_ROOT", self.project), patch.dict(os.environ, {
                "DISCORD_TOKEN": "offline-fixture-only", "DISCORD_ADMIN_USER_ID": "",
            }, clear=True):
                self.assertEqual(config.Config.from_env().discord_admin_user_id, ADMIN_ID)
        finally:
            os.chdir(previous)
        self.assert_games_and_env_unchanged()


if __name__ == "__main__":
    unittest.main()

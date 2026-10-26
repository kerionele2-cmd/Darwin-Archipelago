from __future__ import annotations

import json
from pathlib import Path
import queue
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from session_overview import SessionFile, SessionOverview, SessionSnapshot, read_session_snapshot


class SessionOverviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "data"

    def state(self, key="123-456", **updates):
        directory = self.root / "sessions" / key
        directory.mkdir(parents=True, exist_ok=True)
        data = {
            "event": {"name": "Partida del viernes"}, "closed": False,
            "yamls": {}, "apworlds": {}, "generation": {},
        }
        data.update(updates)
        (directory / "state.json").write_text(json.dumps(data), encoding="utf-8")
        return directory

    def test_missing_data_directory_is_not_created(self):
        self.assertEqual(read_session_snapshot(self.root), SessionSnapshot())
        self.assertFalse(self.root.exists())

    def test_preparing_active_and_closed_sessions_can_all_be_managed(self):
        self.state()
        generated = self.state("123-457", generation={"archive": "old-location/seed.zip"})
        hosted = self.state("123-458")
        (hosted / "hosted-room.json").write_text("not read; may contain private metadata")
        self.state("123-459", closed=True)
        overview = read_session_snapshot(self.root)
        self.assertEqual([row.key for row in overview.sessions], ["123-456", "123-457", "123-458", "123-459"])
        self.assertEqual([row.status for row in overview.sessions], ["Preparando", "Generada", "Sala creada", "Cerrada"])
        self.assertEqual(overview.unreadable, 0)
        self.assertTrue((generated / "state.json").is_file())

    def test_registered_inputs_show_presence_slots_and_games(self):
        fingerprint = "a" * 64
        directory = self.state(
            yamls={
                "player.yaml": {"original_name": "Mi jugador.yaml", "slots": ["Ana"], "games": ["APQuest"], "sha256": fingerprint},
                "missing.yaml": {"slots": ["Luis"], "games": ["A Link to the Past"]},
            },
            apworlds={"custom.apworld": {"original_name": "juego.apworld", "game": "Juego comunitario"}},
        )
        (directory / "Players").mkdir()
        (directory / "Players" / "player.yaml").write_text("the contents are never parsed")
        (directory / "APWorlds").mkdir()
        (directory / "APWorlds" / "custom.apworld").write_bytes(b"not opened as an archive")
        session = read_session_snapshot(self.root).sessions[0]
        files = {file.filename: file for file in session.files}
        self.assertEqual(len(session.yamls), 2)
        self.assertEqual(sum(file.present for file in session.yamls), 1)
        self.assertEqual(files["Mi jugador.yaml"].slots, ("Ana",))
        self.assertEqual(files["Mi jugador.yaml"].games, ("APQuest",))
        self.assertEqual(files["Mi jugador.yaml"].stored_filename, "player.yaml")
        self.assertEqual(files["Mi jugador.yaml"].sha256, fingerprint)
        self.assertFalse(files["missing.yaml"].present)
        self.assertTrue(files["juego.apworld"].present)
        self.assertEqual(files["juego.apworld"].games, ("Juego comunitario",))

    def test_malformed_state_is_reported_without_modifying_any_file(self):
        valid = self.state()
        bad = self.root / "sessions" / "123-999"
        bad.mkdir()
        (bad / "state.json").write_text("{truncated")
        owner = self.root / ".archipelago-webhost-session.json"
        owner.write_text("private fake cookie; never read or overwritten")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        result = read_session_snapshot(self.root)
        self.assertEqual(len(result.sessions), 1)
        self.assertEqual(result.unreadable, 1)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertTrue((valid / "state.json").exists())

    def test_missing_session_during_scan_is_not_a_corruption_warning(self):
        self.state()
        with patch("session_overview._read_state", side_effect=FileNotFoundError):
            self.assertEqual(read_session_snapshot(self.root), SessionSnapshot())

    def test_bad_record_shapes_are_tolerated(self):
        self.state(event=[], yamls={"skip.yaml": None, "ok.yaml": {"slots": "not a list", "games": ["APQuest", "APQuest", {}]}}, apworlds=[])
        row = read_session_snapshot(self.root).sessions[0]
        self.assertEqual(row.name, "Partida sin nombre")
        self.assertEqual(row.yamls[0].slots, ())
        self.assertEqual(row.yamls[0].games, ("APQuest",))
        self.assertEqual(row.apworlds, ())

    def test_input_path_escape_does_not_look_outside_its_folder(self):
        directory = self.state(yamls={"../private.yaml": {}, "/tmp/private.yaml": {}, "C:\\private.yaml": {}})
        (directory / "private.yaml").write_text("private")
        row = read_session_snapshot(self.root).sessions[0]
        self.assertFalse(any(file.present for file in row.files))

    def test_oversized_state_is_reported_instead_of_loaded(self):
        directory = self.state()
        (directory / "state.json").write_bytes(b" " * (2 * 1024 * 1024 + 1))
        row = read_session_snapshot(self.root)
        self.assertEqual(row.sessions, ())
        self.assertEqual(row.unreadable, 1)

    def test_symbolic_link_sessions_are_not_read(self):
        directory = self.state("outside")
        linked = self.root / "sessions" / "linked"
        try:
            linked.symlink_to(directory, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        row = read_session_snapshot(self.root)
        self.assertEqual([session.key for session in row.sessions], ["outside"])


class FakeTree:
    def __init__(self):
        self.rows = {}
        self.selected = ()

    def selection(self):
        return self.selected

    def selection_set(self, key):
        self.selected = (key,)

    def focus(self, _key):
        pass

    def get_children(self):
        return tuple(self.rows)

    def delete(self, key):
        self.rows.pop(key)
        if self.selected == (key,):
            self.selected = ()

    def insert(self, _parent, _position, *, iid, values, **_kwargs):
        self.rows[iid] = values


class PanelSessionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from darwin_panel import App
        except (ImportError, SystemExit):
            raise unittest.SkipTest("panel requires tkinter")
        cls.App = App

    def app(self):
        app = self.App.__new__(self.App)
        app.runner = SimpleNamespace(data_dir=Path("/temporary-data"))
        app._session_updates = queue.Queue()
        app._sessions_loading = False
        app._next_session_refresh = 0
        app._session_snapshot = None
        app._sessions_by_key = {}
        app.sessions_tree = FakeTree()
        app.files_tree = FakeTree()
        app.session_summary = Mock()
        app.session_detail = Mock()
        return app

    def test_refresh_preserves_selection_and_updates_detected_files(self):
        app = self.app()
        first = SessionOverview("a", "Primera", "Preparando", ())
        second = SessionOverview("b", "Segunda", "Sala creada", (SessionFile("YAML", "player.yaml", True, ("Ana",), ("APQuest",)),))
        app._session_updates.put((app.runner.data_dir, SessionSnapshot((first, second))))
        app._apply_session_updates()
        app.sessions_tree.selection_set("b")
        changed = SessionOverview("b", "Segunda", "Sala creada", (SessionFile("YAML", "missing.yaml", False),))
        app._session_updates.put((app.runner.data_dir, SessionSnapshot((first, changed))))
        app._apply_session_updates()
        self.assertEqual(app.sessions_tree.selection(), ("b",))
        self.assertEqual(app.sessions_tree.rows["b"][2], "0 / 1")
        self.assertIn("Falta", app.files_tree.rows["0"][2])

    def test_stale_scan_from_old_data_dir_is_ignored(self):
        app = self.app()
        app._sessions_loading = True
        app._session_updates.put((Path("/old-data"), SessionSnapshot((SessionOverview("a", "Old", "Preparando", ()),))))
        app._apply_session_updates()
        self.assertEqual(app.sessions_tree.rows, {})
        self.assertFalse(app._sessions_loading)
        self.assertEqual(app._next_session_refresh, 0)

    def test_snapshot_reads_run_on_worker_without_touching_widgets(self):
        app = self.app()
        main_thread = threading.get_ident()
        workers = []

        def read(_directory):
            workers.append(threading.get_ident())
            return SessionSnapshot()

        with patch("darwin_panel.read_session_snapshot", side_effect=read):
            app._request_sessions_refresh(force=True)
            directory, snapshot = app._session_updates.get(timeout=2)
        self.assertEqual(directory, app.runner.data_dir)
        self.assertEqual(snapshot, SessionSnapshot())
        self.assertTrue(workers)
        self.assertNotEqual(workers[0], main_thread)
        app.session_summary.configure.assert_not_called()
        self.assertEqual(app.sessions_tree.rows, {})

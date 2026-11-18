"""Fault injection against disposable files; no Discord, credentials or network."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import durable_json
import integrity_checks as checks
from storage import SessionStore, StateError


class DataProtectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='farol-protection-')
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name).resolve() / 'data'
        self.store = SessionStore(SimpleNamespace(data_dir=self.data))
        self.key = '123-456'
        self.store.save(self.key, self.store._default())
        self.state = self.store.state_path(self.key)

    def test_interrupted_replace_keeps_the_previous_session_and_backup(self):
        before = self.state.read_bytes()
        replace = Path.replace
        def fail_primary(path, target):
            if target == self.state:
                raise PermissionError('offline disk failure')
            return replace(path, target)
        data = self.store.load(self.key)
        data['closed'] = True
        with patch.object(Path, 'replace', fail_primary):
            with self.assertRaises(PermissionError):
                self.store.save(self.key, data)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(durable_json.backup_path(self.state).read_bytes(), before)
        self.assertFalse(list(self.state.parent.glob('.farol-save-*')))

    def test_corrupt_primary_is_not_overwritten_or_automatically_rolled_back(self):
        original = durable_json.backup_path(self.state).read_bytes()
        self.state.write_bytes(b'{truncated')
        with self.assertRaises(StateError):
            self.store.save(self.key, self.store._default())
        report = checks.check_local_data(self.data)
        self.assertEqual(len(report.findings), 1)
        self.assertTrue(report.findings[0].recoverable)
        self.assertEqual(self.state.read_bytes(), b'{truncated')
        self.assertEqual(durable_json.backup_path(self.state).read_bytes(), original)

    def test_access_failure_is_not_a_new_empty_session(self):
        with patch.object(self.store, '_stamp', side_effect=PermissionError('offline lock')):
            with self.assertRaisesRegex(StateError, 'conservan'):
                self.store.load(self.key)

    def test_legacy_session_gets_its_first_backup_without_rewriting_its_state(self):
        durable_json.backup_path(self.state).unlink()
        before = self.state.read_bytes()
        stamp = self.state.stat().st_mtime_ns
        SessionStore(SimpleNamespace(data_dir=self.data)).load(self.key)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(self.state.stat().st_mtime_ns, stamp)
        self.assertEqual(durable_json.backup_path(self.state).read_bytes(), before)

    def test_missing_state_with_backup_cannot_be_recreated_as_an_empty_session(self):
        self.state.unlink()
        with self.assertRaises(StateError):
            self.store.load(self.key)
        with self.assertRaises(StateError):
            self.store.save(self.key, self.store._default())
        finding, = checks.check_local_data(self.data).findings
        self.assertEqual(finding.code, 'missing')
        self.assertTrue(finding.recoverable)
        checks.restore_backup(self.data, finding)
        self.assertIsInstance(self.store.load(self.key), dict)

    def test_backup_failure_does_not_report_a_successful_save_as_failed(self):
        writer = durable_json.atomic_bytes
        def fail_backup(path, value):
            if path == durable_json.backup_path(self.state):
                raise OSError('offline backup disk error')
            return writer(path, value)
        with patch('durable_json.atomic_bytes', side_effect=fail_backup):
            with self.assertLogs('farol.proteccion', level='WARNING') as output:
                self.store.save(self.key, dict(self.store.load(self.key), closed=True))
                self.store.save(self.key, dict(self.store.load(self.key), closed=True))
        self.assertEqual(len(output.output), 1)
        self.assertTrue(self.store.load(self.key)['closed'])
        durable_json._backup_warnings.discard(self.state)

    def test_healthy_checks_are_read_only_and_never_include_cookie_content(self):
        cookie = self.data / '.archipelago-webhost-session.json'
        durable_json.write_object(cookie, {'cookies': {'session': 'private-offline-cookie'}})
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.data.rglob('*') if path.is_file()}
        report = checks.check_local_data(self.data)
        self.assertFalse(report.findings)
        self.assertEqual(report.unverified, 0)
        self.assertNotIn('private-offline-cookie', report.text())
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before})

    def test_transient_invalid_read_is_not_a_confirmed_problem(self):
        probe = checks._json_probe
        first = True
        def temporary_failure(path):
            nonlocal first
            if path == self.state and first:
                first = False
                return 'invalid', 'transient', None
            return probe(path)
        with patch('integrity_checks._json_probe', side_effect=temporary_failure):
            report = checks.check_local_data(self.data)
        self.assertFalse(report.findings)

    def test_permission_failure_is_unverified_and_not_corruption(self):
        probe = checks._json_probe
        def locked(path):
            if path == self.state:
                raise PermissionError('temporarily locked')
            return probe(path)
        with patch('integrity_checks._json_probe', side_effect=locked):
            report = checks.check_local_data(self.data)
        self.assertFalse(report.findings)
        self.assertEqual(report.unverified, 1)

    def input(self, content=b'original', stored=b'original'):
        source = self.store.players_dir(self.key) / 'player.yaml'
        source.write_bytes(content)
        data = self.store.load(self.key)
        data['yamls']['player.yaml'] = {'sha256': hashlib.sha256(stored).hexdigest()}
        self.store.save(self.key, data)
        return source

    def test_modified_and_missing_inputs_require_repeatable_evidence(self):
        source = self.input(content=b'changed')
        report = checks.check_local_data(self.data)
        self.assertEqual([f.code for f in report.findings], ['input_changed'])
        source.unlink()
        report = checks.check_local_data(self.data)
        self.assertEqual([f.code for f in report.findings], ['input_missing'])
        self.assertFalse(report.findings[0].recoverable)

    def test_a_session_change_during_check_does_not_report_an_old_mismatch(self):
        self.input(content=b'changed')
        original = checks._hash
        def changed_state(path):
            data = self.store.load(self.key)
            data['yamls'] = {}
            self.store.save(self.key, data)
            return original(path)
        with patch('integrity_checks._hash', side_effect=changed_state):
            report = checks.check_local_data(self.data)
        self.assertFalse(report.findings)
        self.assertEqual(report.unverified, 1)

    def test_explicit_restore_keeps_the_broken_bytes_and_valid_backup(self):
        expected = self.state.read_bytes()
        self.state.write_bytes(b'{broken')
        finding, = checks.check_local_data(self.data).findings
        checks.restore_backup(self.data, finding)
        self.assertEqual(self.state.read_bytes(), expected)
        self.assertEqual(self.state.with_name('state.json.damaged').read_bytes(), b'{broken')
        self.assertEqual(durable_json.backup_path(self.state).read_bytes(), expected)
        self.assertFalse(checks.check_local_data(self.data).findings)

    def test_stale_restore_cannot_overwrite_a_session_that_is_healthy_again(self):
        self.state.write_bytes(b'{broken')
        finding, = checks.check_local_data(self.data).findings
        self.state.write_text('{"closed": true}')
        with self.assertRaisesRegex(ValueError, 'cambió'):
            checks.restore_backup(self.data, finding)
        self.assertEqual(json.loads(self.state.read_bytes()), {'closed': True})

    def test_cleanup_in_progress_is_not_resurrected_from_a_backup(self):
        self.state.unlink()
        markers = self.data / '.session-cleanup'
        markers.mkdir()
        (markers / (self.key + '.json')).write_text('{}')
        self.assertFalse(checks.check_local_data(self.data).findings)

    def test_cleanup_starting_between_checks_does_not_create_a_warning(self):
        self.state.unlink()
        def begin_cleanup(_delay):
            markers = self.data / '.session-cleanup'
            markers.mkdir()
            (markers / (self.key + '.json')).write_text('{}')
        with patch('integrity_checks.time.sleep', side_effect=begin_cleanup):
            self.assertFalse(checks.check_local_data(self.data).findings)

    def test_links_are_not_read_or_restored(self):
        original = self.state.read_bytes()
        self.state.unlink()
        outside = self.data.parent / 'outside.json'
        outside.write_bytes(original)
        try:
            self.state.symlink_to(outside)
        except OSError:
            self.skipTest('symlinks unavailable')
        report = checks.check_local_data(self.data)
        self.assertFalse(report.findings)
        self.assertGreater(report.unverified, 0)
        self.assertEqual(outside.read_bytes(), original)

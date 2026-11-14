"""Index caching avoids repeated AST scans and detects changed core worlds."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime_common import builtin_game_index, _class_game_names


class BuiltinIndexCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='darwin-game-index-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = self.root / 'Archipelago'
        self.package = self.runtime / 'worlds' / 'alpha'
        self.package.mkdir(parents=True)
        self.source = self.package / 'world.py'
        self.source.write_text("raise AssertionError('Do not import this world')\nclass Alpha:\n    game = 'First Game'\n")
        self.cache = self.root / 'data' / 'builtin_games.json'

    def index(self):
        return builtin_game_index(self.runtime, cache_path=self.cache)

    def test_unchanged_sources_reuse_the_index_without_parsing_worlds(self):
        self.assertEqual(self.index(), {'first game': 'alpha'})
        with patch('runtime_common.ast.parse', side_effect=AssertionError('No second AST scan')) as parse:
            self.assertEqual(self.index(), {'first game': 'alpha'})
        parse.assert_not_called()

    def test_changed_source_invalidates_even_when_its_size_is_unchanged(self):
        self.index()
        info = self.source.stat()
        self.source.write_text(self.source.read_text().replace('First Game', 'Other Game'))
        os.utime(self.source, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000000))
        self.assertEqual(self.index(), {'other game': 'alpha'})

    def test_added_and_removed_modules_and_worlds_update_the_index(self):
        self.index()
        extra = self.package / 'extra.py'
        extra.write_text("class Second:\n    game: str = 'Second Game'\n")
        self.assertEqual(self.index(), {'first game': 'alpha', 'second game': 'alpha'})
        extra.unlink()
        self.assertEqual(self.index(), {'first game': 'alpha'})
        other = self.runtime / 'worlds' / 'beta'
        other.mkdir()
        manifest = other / 'archipelago.json'
        manifest.write_text(json.dumps({'game': 'Manifest Game'}))
        self.assertEqual(self.index(), {'first game': 'alpha', 'manifest game': 'beta'})
        manifest.unlink()
        self.assertEqual(self.index(), {'first game': 'alpha'})

    def test_unrelated_data_does_not_force_a_new_ast_scan(self):
        expected = self.index()
        (self.package / 'notes.txt').write_text('Not part of game discovery')
        with patch('runtime_common.ast.parse', side_effect=AssertionError('No rescan')) as parse:
            self.assertEqual(self.index(), expected)
        parse.assert_not_called()

    def test_corrupt_or_invalid_cache_is_rebuilt(self):
        expected = self.index()
        original = json.loads(self.cache.read_text())
        for value in ('broken JSON', '[]', json.dumps(dict(original, games=['invalid'])),
                      json.dumps(dict(original, games={'game': '../outside'}))):
            with self.subTest(value=value):
                self.cache.write_text(value)
                self.assertEqual(self.index(), expected)
                self.assertEqual(json.loads(self.cache.read_text())['games'], expected)

    def test_linked_cache_is_ignored_and_does_not_replace_its_target(self):
        self.cache.parent.mkdir()
        target = self.root / 'outside.json'
        target.write_text('untouched')
        self.cache.symlink_to(target)
        self.assertEqual(self.index(), {'first game': 'alpha'})
        self.assertEqual(target.read_text(), 'untouched')
        self.assertTrue(self.cache.is_symlink())

    def test_cache_write_failure_does_not_prevent_discovery(self):
        with patch('runtime_common.tempfile.NamedTemporaryFile', side_effect=PermissionError('read-only cache')):
            self.assertEqual(self.index(), {'first game': 'alpha'})

    def test_large_tables_without_classes_are_not_parsed(self):
        table = self.package / 'locations.py'
        table.write_text('data = ' + repr(dict.fromkeys(range(20000), 'location')))
        with patch('runtime_common.ast.parse', side_effect=AssertionError('No class can be found')) as parse:
            self.assertEqual(_class_game_names(table), set())
        parse.assert_not_called()

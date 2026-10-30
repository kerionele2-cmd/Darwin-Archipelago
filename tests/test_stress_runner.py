"""Stress tests clone input options and never mutate or host real sessions."""
from __future__ import annotations

import asyncio
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import yaml

from config import Config
from generation import GenerationCancelled, GenerationError
from resource_usage import MemorySample
from storage import SessionStore
import stress_runner as stress


ROOT = Path(__file__).resolve().parents[1]
SAFE = MemorySample(16*2**30, 12*2**30, 200*2**20)


class StressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='darwin-stress-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root/'data'
        self.key = '123-456'
        self.config = SimpleNamespace(data_dir=self.data, max_players=1000, max_apworlds=1000)
        self.store = SessionStore(self.config)
        env = patch.dict(os.environ, {'DISCORD_TOKEN': 'offline-stress-only', 'DISCORD_GUILD_ID': '',
             'ARCHIPELAGO_LOBBY_CHANNEL_ID': '', 'DATA_DIR': str(self.data), 'PYTHON_DOTENV_DISABLED': '1',
             'ARCHIPELAGO_DIR': str(ROOT/'Archipelago')}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        root = patch('config.ADMIN_SETTINGS_ROOT', self.root)
        root.start()
        self.addCleanup(root.stop)
        block = patch('aiohttp.ClientSession', side_effect=AssertionError('No live HTTP during stress tests'))
        block.start()
        self.addCleanup(block.stop)

    async def source(self, content=b'name: Original\ngame: APQuest\nAPQuest: {}\n', world=False):
        self.content = content
        await self.store.add_yaml(self.key, filename='original.yaml', original_name='original.yaml', content=content,
                                  uploader_id=7, source_message_id=100, source_attachment_id=101,
                                  slots=['Original'], games=['APQuest'], document_count=1)
        if world:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as archive:
                archive.writestr('demo/__init__.py', '# Offline fixture\n')
                archive.writestr('demo/archipelago.json', json.dumps({'game': 'Demo', 'world_version': '1.0'}))
            self.world = stream.getvalue()
            await self.store.add_apworld(self.key, filename='demo.apworld', original_name='demo.apworld', content=self.world,
                                         uploader_id=7, source_message_id=102, source_attachment_id=103,
                                         game='Demo', world_version='1.0', package_root='demo', sha256=hashlib.sha256(self.world).hexdigest())
        (self.data/'.archipelago-webhost-session.json').write_bytes(b'private owner credential fixture')
        self.before = {path: path.read_bytes() for path in (self.data/'sessions').rglob('*') if path.is_file()}

    def unchanged(self):
        self.assertEqual(self.before, {path: path.read_bytes() for path in (self.data/'sessions').rglob('*') if path.is_file()})
        self.assertEqual((self.data/'.archipelago-webhost-session.json').read_bytes(), b'private owner credential fixture')

    def test_stages_validate_bounds_order_and_duplicates_before_creating_run(self):
        self.assertEqual(stress.parse_stages('25, 50,100,150,200,250'), [25, 50, 100, 150, 200, 250])
        for stages in ('', '0', '-5', '1001', '50,25', '25,25', 'abc', ',25', ','.join(str(n) for n in range(1, 22))):
            with self.subTest(stages=stages), self.assertRaises(ValueError):
                stress.create_run(self.data, self.key, stages, 85, 20)
        self.assertFalse((self.data/'stress-tests').exists())

    def test_direct_script_refuses_to_start_without_the_panel_supervisor(self):
        with patch('stress_runner.run_suite') as generate, redirect_stdout(io.StringIO()):
            self.assertEqual(stress.main(), 1)
        generate.assert_not_called()
        self.assertFalse((self.data/'report.json').exists())

    def test_temporary_windows_reader_lock_does_not_abort_or_truncate_report(self):
        path = self.root/'report.json'
        stress.write_json(path, {'status': 'running'})
        replace = Path.replace
        attempts = []
        def temporarily_locked(source, target):
            attempts.append(1)
            if len(attempts) < 3:
                self.assertEqual(json.loads(path.read_text()), {'status': 'running'})
                raise PermissionError('Windows sharing violation fixture')
            return replace(source, target)
        with patch.object(Path, 'replace', temporarily_locked), patch('stress_runner.time.sleep'):
            stress.write_json(path, {'status': 'completed', 'largest_completed': 151})
        self.assertEqual(json.loads(path.read_text())['largest_completed'], 151)
        self.assertEqual(len(attempts), 3)
        self.assertFalse(path.with_suffix('.tmp').exists())

    def test_csv_locked_by_excel_keeps_json_current_and_can_be_exported_later(self):
        report = {'status': 'completed', 'largest_completed': 151, 'results': [
            {'slots': 151, 'status': 'ok', 'seconds': 1, 'peak_ram_mb': 200, 'minimum_available_mb': 8000, 'detail': ''}]}
        replace = Path.replace
        def excel_lock(source, target):
            if target.name == 'report.csv':
                raise PermissionError('Excel share lock fixture')
            return replace(source, target)
        with patch.object(Path, 'replace', excel_lock):
            stress.save_report(self.root, report)
        saved = json.loads((self.root/'report.json').read_text())
        self.assertTrue(saved['csv_pending'])
        self.assertEqual(saved['largest_completed'], 151)
        stress.save_report(self.root, saved)
        self.assertNotIn('csv_pending', json.loads((self.root/'report.json').read_text()))
        self.assertIn('151', (self.root/'report.csv').read_text(encoding='utf-8-sig'))

    async def test_copies_multidocument_quantity_and_options_with_unique_names_above_150(self):
        await self.source(b'name: First\nquantity: 2\ngame: APQuest\nAPQuest: {some_option: 7}\n---\nname: Second\ngame: Demo\nDemo: {other_option: true}\n', world=True)
        baseline = self.root/'baseline'
        baseline.mkdir()
        templates, worlds = stress.snapshot_inputs(self.data, self.key, baseline)
        self.assertEqual(len(templates), 3)
        config = Config.from_env()
        store = SessionStore(SimpleNamespace(**{**config.__dict__, 'data_dir': self.root/'private-copies'}))
        await stress.stage_inputs(store, 'test', 175, templates, worlds, baseline)
        records = store.yaml_records('test')
        self.assertEqual(len(records), 175)
        names = []
        for index, record in enumerate(records):
            copy = yaml.safe_load(store.yaml_path('test', record.filename).read_bytes())
            names.append(copy.pop('name'))
            self.assertNotIn('quantity', copy)
            original = dict(templates[index % 3])
            original.pop('name')
            self.assertEqual(copy, original)
        self.assertEqual(len(set(names)), 175)
        self.assertTrue(all(len(name) <= 16 for name in names))
        self.assertEqual(store.apworld_path('test', 'demo.apworld').read_bytes(), self.world)
        self.unchanged()

    async def test_snapshot_rejects_changed_or_linked_input_without_reading_other_files(self):
        await self.source()
        baseline = self.root/'baseline'
        baseline.mkdir()
        path = self.store.yaml_path(self.key, 'original.yaml')
        path.write_bytes(b'changed since upload')
        with self.assertRaisesRegex(ValueError, 'cambió'):
            stress.snapshot_inputs(self.data, self.key, baseline)
        path.unlink()
        outside = self.root/'outside.yaml'
        outside.write_bytes(self.content)
        try:
            path.symlink_to(outside)
        except OSError:
            self.skipTest('symlinks unavailable')
        with self.assertRaises(ValueError):
            stress.snapshot_inputs(self.data, self.key, baseline)

    async def run_fake(self, *, stages='2,4,151', failure=None, samples=None, stop=False, timeout=False, wait_for_cancel=False, disk_low=False):
        await self.source()
        run = stress.create_run(self.data, self.key, stages, 85, 1)
        if stop:
            (run/'stop.request').write_text('stop')
        self.counts, cancelled = [], asyncio.Event()
        outer = self
        class Engine:
            def __init__(self, config, store):
                outer.assertFalse(config.archipelago_auto_host)
                outer.assertEqual(config.max_players, max(stress.parse_stages(stages)))
                self.store = store
                self.active = False
            async def generate(self, key, **kwargs):
                self.active = True
                count = len(self.store.yaml_records(key))
                outer.counts.append(count)
                if failure and count == failure:
                    raise GenerationError('El YAML o el world de ejemplo falló; no es un límite de RAM.')
                if stop or timeout or wait_for_cancel or disk_low:
                    await cancelled.wait()
                    raise GenerationCancelled('cancelled fixture')
                return SimpleNamespace(elapsed_seconds=.1)
            async def cancel(self, key):
                if self.active:
                    cancelled.set()
        patches = [patch('generation.GenerationEngine', Engine), patch('stress_runner.memory_sample', side_effect=samples or [SAFE]*100)]
        if timeout:
            patches.append(patch('stress_runner.time', SimpleNamespace(monotonic=iter([0,61,62,63]).__next__, time=lambda: 0)))
        if disk_low:
            patches.append(patch('stress_runner.shutil.disk_usage', side_effect=[SimpleNamespace(free=4*2**30), SimpleNamespace(free=2**29)]))
        from contextlib import ExitStack
        with ExitStack() as stack, redirect_stdout(io.StringIO()):
            for item in patches:
                stack.enter_context(item)
            report = await asyncio.wait_for(stress.run_suite(run), timeout=5)
        self.unchanged()
        self.assertFalse((run/'baseline').exists())
        self.assertFalse(list((run/'work/sessions').iterdir()))
        self.assertTrue((run/'report.json').is_file())
        self.assertTrue((run/'report.csv').is_file())
        return report

    async def test_suite_exceeds_99_only_in_copies_and_records_each_completed_stage(self):
        report = await self.run_fake()
        self.assertEqual(self.counts, [2,4,151])
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['largest_completed'], 151)
        self.assertEqual([row['status'] for row in report['results']], ['ok']*3)
        self.assertTrue(all(row['peak_ram_mb'] > 0 for row in report['results']))

    async def test_generation_error_does_not_claim_pc_memory_capacity(self):
        report = await self.run_fake(failure=4)
        self.assertEqual(self.counts, [2,4])
        self.assertEqual(report['status'], 'generation_error')
        self.assertEqual(report['largest_completed'], 2)
        self.assertIn('YAML', report['results'][-1]['detail'])

    async def test_memory_guard_cancels_and_does_not_try_a_larger_stage(self):
        high = MemorySample(16*2**30, 1*2**30, 500*2**20)
        report = await self.run_fake(samples=[SAFE,SAFE,high], wait_for_cancel=True)
        self.assertEqual(report['status'], 'memory_limit')
        self.assertEqual(self.counts, [2])
        self.assertEqual(report['largest_completed'], 0)

    async def test_ram_measurements_start_fresh_for_each_stage(self):
        first = MemorySample(16*2**30, 8*2**30, 500*2**20)
        second = MemorySample(16*2**30, 12*2**30, 250*2**20)
        report = await self.run_fake(stages='2,4', samples=[SAFE,first,second])
        self.assertEqual(report['status'], 'completed')
        self.assertEqual([row['peak_ram_mb'] for row in report['results']], [500,250])
        self.assertEqual([row['minimum_available_mb'] for row in report['results']], [8192,12288])

    async def test_stop_file_cancels_the_current_stage(self):
        report = await self.run_fake(stop=True)
        self.assertEqual(report['status'], 'cancelled')
        self.assertEqual(self.counts, [2])

    async def test_disk_guard_stops_generation_before_the_drive_is_filled(self):
        report = await self.run_fake(disk_low=True)
        self.assertEqual(report['status'], 'disk_limit')
        self.assertEqual(self.counts, [2])

    async def test_timeout_is_distinct_from_a_generation_or_memory_error(self):
        report = await self.run_fake(timeout=True)
        self.assertEqual(report['status'], 'timeout')
        self.assertEqual(self.counts, [2])


if __name__ == '__main__':
    unittest.main()

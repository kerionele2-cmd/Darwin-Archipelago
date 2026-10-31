"""Silent generators retain their phase and expose a read-only stack trace."""
from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from generation import GenerationEngine
from native_generate_runner import run_with_diagnostics


ROOT = Path(__file__).resolve().parents[1]


class SilentGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def probe(self, program):
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-u', '-c', program,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        with tempfile.TemporaryDirectory(prefix='darwin-silent-phase-') as temporary:
            root = Path(temporary)
            engine = GenerationEngine(SimpleNamespace(
                archipelago_dir=root, generation_timeout_seconds=60,
            ), SimpleNamespace())
            progress = AsyncMock()
            try:
                with patch('generation.asyncio.create_subprocess_exec', AsyncMock(return_value=child)), \
                        patch('generation.GENERATION_READ_POLL_SECONDS', .01), \
                        patch('generation.GENERATION_SILENCE_NOTICE_SECONDS', .02), \
                        self.assertLogs('darwin.generacion', level='INFO') as logs:
                    code, output = await asyncio.wait_for(engine._run_attempt(
                        key='123-456', players=root, user_dir=root, out=root, override_stems=[],
                        player_count=1, race=False, spoiler=False, seed=None, progress=progress,
                    ), timeout=5)
                self.assertEqual(code, 0, output)
                self.assertFalse(engine._active_processes)
                return progress.await_args_list, '\n'.join(logs.output), output
            finally:
                if child.returncode is None:
                    child.kill()
                await child.wait()

    async def test_no_stdout_does_not_invent_thirty_percent_or_claim_generation_started(self):
        calls, logs, output = await self.probe('import time;time.sleep(.18)')
        self.assertTrue(calls)
        self.assertEqual(output, '')
        for call in calls:
            self.assertEqual(call.args[0], 18)
            self.assertIn('Esperando la primera salida', call.args[1])
            self.assertIn('avance sin confirmar', call.args[1])
            self.assertNotIn('proceso activo', call.args[1])
        self.assertIn('proceso creado, PID', logs)
        self.assertIn('no confirma que avance', logs)

    async def test_split_core_stage_is_detected_and_retained_during_silence(self):
        calls, logs, output = await self.probe(
            'import os,time;os.write(1,b"Creating Multi");time.sleep(.04);'
            'os.write(1,b"World.\\n");time.sleep(.14)'
        )
        stages = [call for call in calls if call.args[0] == 36]
        self.assertTrue(stages, output)
        self.assertIn('Creando regiones y ubicaciones', calls[-1].args[1])
        self.assertEqual(calls[-1].args[0], 36)
        self.assertIn('sin nueva salida', calls[-1].args[1])

    async def test_old_lower_stage_cannot_replace_the_current_phase(self):
        calls, logs, output = await self.probe(
            'import os,time;os.write(1,b"Filling the multiworld with 10 items.\\n");'
            'time.sleep(.04);os.write(1,b"DARWIN_STAGE:runtime_ready\\n");time.sleep(.14)'
        )
        self.assertEqual(calls[-1].args[0], 62)
        self.assertIn('Repartiendo los objetos', calls[-1].args[1])


class StackDiagnosticTests(unittest.TestCase):
    def test_generator_cannot_read_the_panels_open_lifetime_pipe(self):
        import subprocess
        program = '''
import asyncio,sys,tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from generation import GenerationEngine

async def main():
    spawn=asyncio.create_subprocess_exec
    baseline=await spawn(sys.executable,'-c','import sys;sys.stdin.read(1)',
                         stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
    await asyncio.sleep(.1)
    if baseline.returncode is not None:
        raise RuntimeError('The parent fixture must keep its input pipe open')
    baseline.kill(); await baseline.wait()
    children=[]
    async def probe_spawn(*command,**options):
        index=next(i for i,arg in enumerate(command) if Path(arg).name=='native_generate_runner.py')
        child=await spawn(*command[:index],'-c',
                          'import sys;value=sys.stdin.read(1);print("WORKER_STDIN_EOF" if value=="" else "UNEXPECTED_INPUT")',
                          **options)
        children.append(child)
        return child
    try:
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            engine=GenerationEngine(SimpleNamespace(archipelago_dir=root,generation_timeout_seconds=60),SimpleNamespace())
            with patch('generation.asyncio.create_subprocess_exec',side_effect=probe_spawn):
                rc,log=await asyncio.wait_for(engine._run_attempt(
                    key='123-456',players=root,user_dir=root,out=root,override_stems=[],
                    player_count=1,race=False,spoiler=False,seed=None,progress=None),timeout=2)
            if rc!=0 or 'WORKER_STDIN_EOF' not in log:
                raise RuntimeError('Worker inherited the panel input pipe: '+log)
            print('LIFETIME_PIPE_ISOLATED',flush=True)
    finally:
        for child in children:
            if child.returncode is None: child.kill()
            await child.wait()
asyncio.run(main())
'''
        # Keep this stdin writer open until the parent exits. communicate()
        # would close it and conceal the original inherited-input problem.
        parent = subprocess.Popen([sys.executable, '-u', '-c', program], cwd=ROOT,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            code = parent.wait(timeout=7)
            output = parent.stdout.read().decode('utf-8', errors='replace')
            self.assertEqual(code, 0, output)
            self.assertIn('LIFETIME_PIPE_ISOLATED', output)
        finally:
            if parent.poll() is None:
                parent.kill()
            parent.wait(timeout=5)
            parent.stdin.close()
            parent.stdout.close()

    def test_real_cpu_busy_child_produces_safe_stacks_and_stops_dumps_on_exit(self):
        import subprocess
        program = '''
import sys,time
from unittest.mock import patch
from native_generate_runner import run_with_diagnostics
def waiting_for_fixture():
    deadline=time.monotonic()+.15
    while time.monotonic()<deadline:
        sum(range(1000))
    return 0
with patch('faulthandler.dump_traceback_later',side_effect=AssertionError('Native watchdog must not be armed')) as native:
    result=run_with_diagnostics(waiting_for_fixture, interval=.03)
    assert not native.called
print('DIAGNOSTIC_FINISHED', flush=True)
time.sleep(.08)
raise SystemExit(result)
'''
        result = subprocess.run(
            [sys.executable, '-u', '-c', program], cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        before, after = result.stdout.split('DIAGNOSTIC_FINISHED', 1)
        self.assertIn('DARWIN_STAGE:runner_start', before)
        self.assertIn('waiting_for_fixture', before)
        self.assertIn('DARWIN_DIAGNOSTIC:stack_snapshot', before)
        self.assertNotIn('Timeout', result.stdout)
        self.assertNotIn('DARWIN_DIAGNOSTIC', after)

    def test_diagnostic_thread_is_stopped_when_generation_raises(self):
        def fail_after_snapshot():
            time.sleep(.06)
            raise ValueError('offline validation')
        with patch('native_generate_runner._stack_snapshot', return_value='SAFE_SNAPSHOT') as snapshot, \
                patch('sys.stdout', new_callable=io.StringIO), \
                patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, 'offline validation'):
                run_with_diagnostics(fail_after_snapshot, interval=.01)
            self.assertTrue(snapshot.called)
            calls = snapshot.call_count
            time.sleep(.04)
            self.assertEqual(snapshot.call_count, calls)
        self.assertFalse(any(worker.name == 'DarwinGenerationDiagnostics' for worker in threading.enumerate()))

    def test_optional_diagnostic_failure_does_not_change_generator_result(self):
        with patch('native_generate_runner.threading.Thread.start', side_effect=RuntimeError('no diagnostic thread')), \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(run_with_diagnostics(lambda: 17), 17)

    def test_sampling_failure_is_optional_and_does_not_expose_exception_values(self):
        def complete_after_snapshot():
            time.sleep(.06)
            return 17
        with patch('native_generate_runner.sys._current_frames', side_effect=RuntimeError('private-fixture-value')), \
                patch('sys.stdout', new_callable=io.StringIO), \
                patch('sys.stderr', new_callable=io.StringIO) as errors:
            self.assertEqual(run_with_diagnostics(complete_after_snapshot, interval=.01), 17)
        self.assertIn('diagnostic_stack=unavailable', errors.getvalue())
        self.assertNotIn('private-fixture-value', errors.getvalue())

    def test_snapshot_is_bounded_and_never_reads_locals_or_source(self):
        from native_generate_runner import _stack_snapshot

        class Frame:
            f_code = SimpleNamespace(co_filename='custom.apworld/game.py', co_name='fill_fixture')
            f_lineno = 42
            @property
            def f_locals(self):
                raise AssertionError('Locals must not be inspected')
            @property
            def f_back(self):
                return self  # a deeper-than-allowed stack

        with patch('native_generate_runner.sys._current_frames', return_value={-1: Frame()}), \
                patch('linecache.getline', side_effect=AssertionError('Source must not be read')):
            snapshot = _stack_snapshot()
        self.assertIn('fill_fixture', snapshot)
        self.assertIn('máximo de 64', snapshot)
        self.assertLess(len(snapshot), 32000)


class FailureDiagnosisTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = GenerationEngine(SimpleNamespace(), SimpleNamespace(
            yaml_records=lambda key: [], apworld_records=lambda key: [],
        ))

    def test_long_log_keeps_startup_confirmation_outside_traceback_tail(self):
        # Matches the supplied 150-slot report: startup succeeded, then a long
        # game listing pushed the marker out of the last 16 KB. No input error.
        log = ('DARWIN_INFO:external_weights_meta=disabled_sentinel\n' + 'Galaxy output\n' * 4000
               + 'Balancing multiworld progression for 150 Players.\n'
               + 'Timeout (0:02:00)!\nThread 0x00002f00 (most recent call first):\n  File ')
        detail = self.engine._diagnose('stress-150', log)
        self.assertNotIn('weights/meta', detail)
        self.assertNotIn('antes de confirmar', detail)
        self.assertIn('generation_error.log', detail)

    def test_native_failure_retains_windows_exit_code_without_blame_on_inputs(self):
        log = ('DARWIN_INFO:external_weights_meta=disabled_sentinel\n'
               'Balancing multiworld progression for 150 Players.\n'
               'DARWIN_PROCESS_EXIT: returncode=3221225477 hex=0xC0000005\n')
        detail = self.engine._diagnose('stress-150', log)
        self.assertIn('0xC0000005', detail)
        self.assertIn('sin una excepción de Python registrada', detail)
        self.assertNotIn('weights/meta', detail)

    async def test_real_process_exit_code_is_saved_even_without_python_exception(self):
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-u', '-c',
            'import os;print("Balancing multiworld progression for 150 Players.",flush=True);os._exit(7)',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.engine.config = SimpleNamespace(generation_timeout_seconds=60, archipelago_dir=root)
                with patch('generation.asyncio.create_subprocess_exec', AsyncMock(return_value=child)):
                    code, log = await asyncio.wait_for(self.engine._run_attempt(
                        key='stress-150', players=root, user_dir=root, out=root, override_stems=[],
                        player_count=150, race=False, spoiler=False, seed=83171, progress=None,
                    ), timeout=5)
            self.assertEqual(code, 7)
            self.assertIn('Balancing multiworld', log)
            self.assertIn('DARWIN_PROCESS_EXIT: returncode=7 hex=0x00000007', log)
        finally:
            if child.returncode is None:
                child.kill()
            await child.wait()


if __name__ == '__main__':
    unittest.main()

"""Silent generators retain their phase and expose a read-only stack trace."""
from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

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

    def test_real_silent_child_produces_stack_without_cancelling_and_stops_dumps_on_exit(self):
        import subprocess
        program = '''
import sys,time
from native_generate_runner import run_with_diagnostics
def waiting_for_fixture():
    time.sleep(.15)
    return 0
result=run_with_diagnostics(waiting_for_fixture, interval=.03)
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
        self.assertIn('Timeout', before)
        self.assertNotIn('Timeout', after)

    def test_diagnostic_timer_is_cancelled_when_generation_raises(self):
        with patch('faulthandler.dump_traceback_later') as arm, \
                patch('faulthandler.cancel_dump_traceback_later') as cancel, \
                patch('sys.stdout', new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, 'offline validation'):
                run_with_diagnostics(Mock(side_effect=ValueError('offline validation')))
        arm.assert_called_once()
        cancel.assert_called_once()

    def test_optional_diagnostic_failure_does_not_change_generator_result(self):
        with patch('faulthandler.dump_traceback_later', side_effect=OSError('no diagnostic stream')), \
                patch('faulthandler.cancel_dump_traceback_later') as cancel, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(run_with_diagnostics(lambda: 17), 17)
        cancel.assert_not_called()


if __name__ == '__main__':
    unittest.main()

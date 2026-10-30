"""Real owned processes: no Discord connection, credentials, or user sessions."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from process_lifetime import WindowsJob
from bot_runner import BotRunner


ROOT = Path(__file__).resolve().parents[1]
FAKE_BOT = '''
import json, os, subprocess, sys, time
from pathlib import Path
data=Path(os.environ['DATA_DIR']); data.mkdir(parents=True, exist_ok=True)
child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL)
(data/'processes.json').write_text(json.dumps({'bot':os.getpid(),'generator':child.pid}))
print('Darwin listo', flush=True)
while os.environ.get('IGNORE_STOP') == '1' or not (data/'stop.request').exists():
    time.sleep(.02)
'''


def alive(pid):
    try:
        os.kill(pid, 0)
        # Container init may leave an exited orphan as a zombie. It cannot run
        # commands or hold a gateway connection and must count as stopped.
        stat = Path(f'/proc/{pid}/stat')
        if stat.exists() and stat.read_text().split(') ', 1)[1].startswith('Z'):
            return False
        return True
    except ProcessLookupError:
        return False


@unittest.skipUnless(os.name == 'posix', 'real POSIX process-group integration')
class SupervisorProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='darwin-supervised-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / 'external data'
        self.data.mkdir()
        self.saved = self.data / 'sessions/123-456/state.json'
        self.saved.parent.mkdir(parents=True)
        self.saved.write_bytes(b'{"event":{"name":"unchanged game"}}')
        (self.root / 'bot.py').write_text(FAKE_BOT)
        (self.root / 'stress_runner.py').write_text(FAKE_BOT)
        (self.data / 'request.json').write_text('{"ram_percent":95}')
        for name in ('bot_supervisor.py', 'process_lifetime.py', 'status_panel.py', 'update_lock.py'):
            shutil.copyfile(ROOT/name, self.root/name)
        (self.root/'.env').write_text(f'DISCORD_TOKEN=offline-fixture\nDATA_DIR={self.data}\nARCHIPELAGO_LOBBY_CHANNEL_ID=\n')
        self.environment = dict(os.environ, DATA_DIR=str(self.data), DISCORD_TOKEN='offline-fixture',
                                ARCHIPELAGO_LOBBY_CHANNEL_ID='', DARWIN_MANAGED_INSTANCE_ID='offline1')
        self.children = []
        self.pids = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
        for pid in self.pids:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)

    def launch(self, *, ignore_stop=False, program='bot'):
        environment = dict(self.environment, IGNORE_STOP='1' if ignore_stop else '')
        command = [
            sys.executable, '-u', str(ROOT/'bot_supervisor.py'), '--root', str(self.root),
            '--grace-seconds', '.3',
        ]
        if program != 'bot':
            command += ['--program', program]
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment)
        self.children.append(child)
        return child

    def wait_until(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(.02)
        self.fail('Owned test processes did not reach the expected state')

    def records(self):
        def read():
            try:
                return json.loads((self.data/'processes.json').read_text())
            except (OSError, ValueError):
                return None
        records = self.wait_until(read)
        self.pids.extend(records.values())
        return records

    def assert_stopped(self, records):
        self.wait_until(lambda: all(not alive(pid) for pid in records.values()))
        self.assertEqual(self.saved.read_bytes(), b'{"event":{"name":"unchanged game"}}')

    def test_lost_panel_pipe_stops_bot_and_its_generator_without_deleting_sessions(self):
        supervisor = self.launch()
        records = self.records()
        supervisor.stdin.close()
        self.assertEqual(supervisor.wait(timeout=8), 0)
        self.assert_stopped(records)

    def test_unresponsive_bot_is_forced_down_with_its_generator(self):
        supervisor = self.launch(ignore_stop=True)
        records = self.records()
        supervisor.stdin.close()
        self.assertNotEqual(supervisor.wait(timeout=8), 0)
        self.assert_stopped(records)

    def test_force_killing_supervisor_reclaims_the_owned_bot_process_group(self):
        supervisor = self.launch(ignore_stop=True)
        records = self.records()
        supervisor.kill()
        supervisor.wait(timeout=5)
        self.assert_stopped(records)

    def test_lost_panel_pipe_stops_the_stress_worker_and_its_generator(self):
        supervisor = self.launch(program='stress')
        records = self.records()
        supervisor.stdin.close()
        self.assertEqual(supervisor.wait(timeout=8), 0)
        self.assert_stopped(records)

    def test_force_killing_stress_supervisor_reclaims_its_owned_process_group(self):
        supervisor = self.launch(ignore_stop=True, program='stress')
        records = self.records()
        supervisor.kill()
        supervisor.wait(timeout=5)
        self.assert_stopped(records)

    def test_child_never_executes_bot_without_containment_handshake(self):
        child = subprocess.Popen([
            sys.executable, str(ROOT/'bot_supervisor.py'), '--child', '--root', str(self.root),
        ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.environment)
        self.children.append(child)
        self.assertNotEqual(child.wait(timeout=5), 0)
        self.assertFalse((self.data/'processes.json').exists())

    def test_force_killing_actual_panel_owner_stops_only_its_children(self):
        # Run the actual desktop runner, then terminate its owning process.
        panel_script = self.root/'panel.py'
        panel_script.write_text('''
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from bot_runner import BotRunner
runner=BotRunner(Path(sys.argv[2]))
runner.python_path=lambda:Path(sys.executable)
runner.start()
Path(os.environ['DATA_DIR'],'supervisor.pid').write_text(str(runner.proc.pid))
while True:
    runner.tick()
    time.sleep(.1)
''')
        unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        self.children.append(unrelated)
        panel = subprocess.Popen([sys.executable, str(panel_script), str(ROOT), str(self.root)],
                                 env=self.environment)
        self.children.append(panel)
        records = self.records()
        panel.kill()
        panel.wait(timeout=5)
        self.assert_stopped(records)
        self.assertIsNone(unrelated.poll(), 'An unrelated Python process must survive')

    def test_actual_runner_reports_ready_then_stops_bot_and_outliving_generator(self):
        with patch.dict(os.environ, self.environment):
            runner = BotRunner(self.root)
            runner.python_path = lambda: Path(sys.executable)
            runner.start()
        self.children.append(runner.proc)
        records = self.records()
        def ready():
            runner.tick()
            return runner.state == 'on'
        self.wait_until(ready)
        self.assertTrue(runner.stop(grace_seconds=5))
        self.assertEqual(runner.state, 'off')
        self.assert_stopped(records)


class WindowsContainmentTests(unittest.TestCase):
    def fake_api(self, *, assign=True, configure=True):
        functions = {}
        for name, value in (
            ('CreateJobObjectW', 41), ('SetInformationJobObject', configure),
            ('AssignProcessToJobObject', assign), ('CloseHandle', True),
            ('TerminateJobObject', True),
        ):
            functions[name] = Mock(return_value=value)
        return SimpleNamespace(**functions)

    def create_job(self, api):
        with patch.object(ctypes, 'WinDLL', return_value=api, create=True), \
                patch.object(ctypes, 'get_last_error', return_value=5, create=True), \
                patch.object(ctypes, 'WinError', side_effect=lambda code: OSError(code, 'offline API fixture'), create=True):
            return WindowsJob()

    def test_private_job_has_kill_on_close_and_assigns_only_owned_process(self):
        api = self.fake_api()
        flags = []
        api.SetInformationJobObject.side_effect = lambda handle, kind, info, size: flags.append(
            info._obj.BasicLimitInformation.LimitFlags) or True
        job = self.create_job(api)
        job.attach(SimpleNamespace(_handle=73))
        job.close()
        job.close()
        api.CreateJobObjectW.assert_called_once_with(None, None)
        self.assertEqual(flags, [0x2000])
        api.AssignProcessToJobObject.assert_called_once_with(41, 73)
        api.CloseHandle.assert_called_once_with(41)

    def test_configuration_failure_closes_the_job_and_refuses_unprotected_start(self):
        api = self.fake_api(configure=False)
        with self.assertRaises(OSError):
            self.create_job(api)
        api.CloseHandle.assert_called_once_with(41)
        api.AssignProcessToJobObject.assert_not_called()

    def test_assignment_failure_is_reported_before_start_handshake_can_be_sent(self):
        api = self.fake_api(assign=False)
        job = self.create_job(api)
        with patch.object(ctypes, 'get_last_error', return_value=5, create=True), \
                patch.object(ctypes, 'WinError', side_effect=lambda code: OSError(code, 'assignment failed'), create=True):
            with self.assertRaises(OSError):
                job.attach(SimpleNamespace(_handle=73))
        job.close()
        api.CloseHandle.assert_called_once_with(41)


if __name__ == '__main__':
    unittest.main()

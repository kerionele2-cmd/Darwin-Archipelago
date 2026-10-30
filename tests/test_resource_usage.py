"""RAM measurement includes owned descendants and excludes unrelated processes."""
import ctypes
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import resource_usage
from process_lifetime import WindowsJob


class ResourceUsageTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'Linux process memory integration')
    def test_real_memory_sample_includes_child_and_reports_system_capacity(self):
        child = subprocess.Popen([sys.executable, '-u', '-c',
            'import sys; hold=bytearray(16*1024*1024);print("ready",flush=True);sys.stdin.read()'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline(), b'ready\n')
            tree = resource_usage.memory_sample()
            only_child = resource_usage.memory_sample(child.pid)
            self.assertGreater(tree.total, 0)
            self.assertGreater(tree.available, 0)
            self.assertLessEqual(tree.available, tree.total)
            self.assertGreater(tree.process_rss, only_child.process_rss)
            self.assertGreater(only_child.process_rss, 16*2**20)
        finally:
            child.stdin.close()
            child.wait(timeout=5)
            child.stdout.close()

    def windows_api(self, *, root_access=True):
        api = SimpleNamespace(**{name: Mock() for name in ('GlobalMemoryStatusEx', 'CreateToolhelp32Snapshot',
             'Process32FirstW', 'Process32NextW', 'OpenProcess', 'CloseHandle', 'K32GetProcessMemoryInfo')})
        def memory(pointer):
            pointer._obj.ullTotalPhys = 16*2**30
            pointer._obj.ullAvailPhys = 12*2**30
            return True
        api.GlobalMemoryStatusEx.side_effect = memory
        api.CreateToolhelp32Snapshot.return_value = 777
        records = iter([(100, 1), (101, 100), (999, 1)])
        def entry(handle, pointer):
            try:
                pid, parent = next(records)
            except StopIteration:
                return False
            pointer._obj.th32ProcessID = pid
            pointer._obj.th32ParentProcessID = parent
            return True
        api.Process32FirstW.side_effect = api.Process32NextW.side_effect = entry
        api.OpenProcess.side_effect = lambda permissions, inherited, pid: 0 if pid == 100 and not root_access else pid
        def counters(handle, pointer, size):
            pointer._obj.WorkingSetSize = (10 if handle == 100 else 20)*2**20
            return True
        api.K32GetProcessMemoryInfo.side_effect = counters
        return api

    def test_windows_native_measurement_counts_only_test_tree_and_closes_handles(self):
        api = self.windows_api()
        with patch.object(ctypes, 'WinDLL', return_value=api, create=True):
            sample = resource_usage._windows_sample(100)
        self.assertEqual(sample.total, 16*2**30)
        self.assertEqual(sample.available, 12*2**30)
        self.assertEqual(sample.process_rss, 30*2**20)
        self.assertEqual(sample.percent, 25)
        self.assertEqual({call.args[0] for call in api.CloseHandle.call_args_list}, {777,100,101})
        self.assertEqual({call.args[2] for call in api.OpenProcess.call_args_list}, {100,101})

    def test_unknown_windows_measurement_fails_instead_of_claiming_zero_ram_use(self):
        api = self.windows_api(root_access=False)
        with patch.object(ctypes, 'WinDLL', return_value=api, create=True), self.assertRaises(RuntimeError):
            resource_usage._windows_sample(100)

    def test_stress_windows_job_sets_a_group_memory_budget_as_well_as_kill_on_close(self):
        api = SimpleNamespace(**{name: Mock(return_value=True) for name in ('SetInformationJobObject',
             'AssignProcessToJobObject', 'TerminateJobObject', 'CloseHandle')})
        api.CreateJobObjectW = Mock(return_value=41)
        limits = []
        api.SetInformationJobObject.side_effect = lambda handle, kind, pointer, size: limits.append(
            (pointer._obj.BasicLimitInformation.LimitFlags, pointer._obj.JobMemoryLimit)) or True
        with patch.object(ctypes, 'WinDLL', return_value=api, create=True):
            job = WindowsJob(memory_limit_bytes=8*2**30)
        job.close()
        self.assertEqual(limits, [(0x2200,8*2**30)])
        api.CloseHandle.assert_called_once_with(41)


if __name__ == '__main__':
    unittest.main()

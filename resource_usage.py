"""Sample local RAM and a process tree without optional dependencies."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


@dataclass(frozen=True)
class MemorySample:
    total: int
    available: int
    process_rss: int

    @property
    def percent(self) -> float:
        return 100.0 * (1 - self.available / self.total)


def _descendants(root: int, parents: dict[int, int]) -> set[int]:
    result = {root}
    remaining = dict(parents)
    while True:
        found = {pid for pid, parent in remaining.items() if parent in result}
        if not found:
            return result
        result.update(found)
        for pid in found:
            remaining.pop(pid)


def memory_sample(root_pid: int | None = None) -> MemorySample:
    root_pid = os.getpid() if root_pid is None else root_pid
    return _windows_sample(root_pid) if os.name == "nt" else _linux_sample(root_pid)


def _linux_sample(root_pid: int) -> MemorySample:
    values = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        name, _, value = line.partition(':')
        if name in {'MemTotal', 'MemAvailable'}:
            values[name] = int(value.split()[0]) * 1024
    total, available = values['MemTotal'], values['MemAvailable']
    try:
        limit = int(Path('/sys/fs/cgroup/memory.max').read_text())
        used = int(Path('/sys/fs/cgroup/memory.current').read_text())
        if 0 < limit < total:
            total, available = limit, min(available, max(0, limit - used))
    except (OSError, ValueError):
        pass
    parents, rss = {}, {}
    page_size = os.sysconf('SC_PAGE_SIZE')
    for directory in Path('/proc').iterdir():
        if not directory.name.isdigit():
            continue
        try:
            stat = (directory/'stat').read_text().rsplit(') ', 1)[1].split()
            parents[int(directory.name)] = int(stat[1])
            rss[int(directory.name)] = int((directory/'statm').read_text().split()[1]) * page_size
        except (OSError, ValueError, IndexError):
            continue
    if root_pid not in rss:
        raise RuntimeError('No se pudo medir la memoria del proceso de prueba.')
    return MemorySample(total, available, sum(rss.get(pid, 0) for pid in _descendants(root_pid, parents)))


def _windows_sample(root_pid: int) -> MemorySample:
    import ctypes
    from ctypes import wintypes as w

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('dwLength', w.DWORD), ('dwMemoryLoad', w.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in ('ullTotalPhys', 'ullAvailPhys', 'ullTotalPageFile',
            'ullAvailPageFile', 'ullTotalVirtual', 'ullAvailVirtual', 'ullAvailExtendedVirtual')]

    class ProcessEntry(ctypes.Structure):
        _fields_ = [('dwSize', w.DWORD), ('cntUsage', w.DWORD), ('th32ProcessID', w.DWORD),
                    ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', w.DWORD),
                    ('cntThreads', w.DWORD), ('th32ParentProcessID', w.DWORD),
                    ('pcPriClassBase', w.LONG), ('dwFlags', w.DWORD), ('szExeFile', w.WCHAR * 260)]

    class Counters(ctypes.Structure):
        _fields_ = [('cb', w.DWORD), ('PageFaultCount', w.DWORD)] + [
            (name, ctypes.c_size_t) for name in ('PeakWorkingSetSize', 'WorkingSetSize',
            'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
            'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage', 'PrivateUsage')]

    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.GlobalMemoryStatusEx.argtypes, api.GlobalMemoryStatusEx.restype = [ctypes.POINTER(MemoryStatus)], w.BOOL
    api.CreateToolhelp32Snapshot.argtypes, api.CreateToolhelp32Snapshot.restype = [w.DWORD, w.DWORD], w.HANDLE
    for name in ('Process32FirstW', 'Process32NextW'):
        function = getattr(api, name)
        function.argtypes, function.restype = [w.HANDLE, ctypes.POINTER(ProcessEntry)], w.BOOL
    api.OpenProcess.argtypes, api.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    api.CloseHandle.argtypes, api.CloseHandle.restype = [w.HANDLE], w.BOOL
    api.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.POINTER(Counters), w.DWORD]
    api.K32GetProcessMemoryInfo.restype = w.BOOL
    memory = MemoryStatus()
    memory.dwLength = ctypes.sizeof(memory)
    if not api.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise ctypes.WinError(ctypes.get_last_error())
    snapshot = api.CreateToolhelp32Snapshot(2, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    parents = {}
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = api.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            more = api.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        api.CloseHandle(snapshot)
    rss, measured_root = 0, False
    for pid in _descendants(root_pid, parents):
        handle = api.OpenProcess(0x410, False, pid)
        if not handle:
            continue
        try:
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            if api.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), ctypes.sizeof(counters)):
                rss += int(counters.WorkingSetSize)
                measured_root = measured_root or pid == root_pid
        finally:
            api.CloseHandle(handle)
    if not measured_root:
        raise RuntimeError('Windows no permitió medir la memoria de la prueba.')
    return MemorySample(int(memory.ullTotalPhys), int(memory.ullAvailPhys), rss)

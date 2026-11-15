"""Private Windows Python hosts with Farol's process name and PE resources.

Only derived files below this installation's virtual environment are written.
The installed interpreter, DLLs and pyvenv.cfg are never modified.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import tempfile


HOST_SCHEMA = 4
# Discord's game catalog maps darwin.exe to the unrelated Darwin Project game.
HOST_FILENAME = 'FarolArchipelago.exe'
ROLES = {'panel': (HOST_FILENAME, 'Farol'), 'bot': (HOST_FILENAME, 'Farol')}


def _align(value: bytes) -> bytes:
    return value + b'\0' * (-len(value) % 4)


def _version_block(key: str, value: bytes = b'', children=(), *, text: bool = True) -> bytes:
    header = _align(b'\0' * 6 + key.encode('utf-16le') + b'\0\0')
    content = header + value
    for child in children:
        content = _align(content) + child
    length = len(value) // 2 if text else len(value)
    return struct.pack('<HHH', len(content), length, int(text)) + content[6:]


def version_resource(description: str, filename: str, version: str) -> bytes:
    numbers = [int(number) for number in version.split('.')]
    if len(numbers) != 3 or any(not 0 <= number <= 65535 for number in numbers):
        raise ValueError('Invalid desktop version')
    major, minor, patch = numbers
    fixed = struct.pack('<13I', 0xFEEF04BD, 0x10000, major << 16 | minor, patch << 16,
                        major << 16 | minor, patch << 16, 0x3F, 0, 0x40004, 1, 0, 0, 0)
    fields = {'CompanyName': 'Farol Archipelago', 'FileDescription': description,
              'FileVersion': version + '.0', 'ProductName': 'Farol Archipelago',
              'ProductVersion': version + '.0', 'InternalName': Path(filename).stem,
              'OriginalFilename': filename,
              'LegalCopyright': 'Python runtime: Python Software Foundation. Farol desktop integration.'}
    strings = [_version_block(key, (value + '\0').encode('utf-16le')) for key, value in fields.items()]
    table = _version_block('040904B0', children=strings)
    translations = _version_block('Translation', struct.pack('<HH', 0x409, 1200), text=False)
    return _version_block('VS_VERSION_INFO', fixed,
                          [_version_block('StringFileInfo', children=[table]),
                           _version_block('VarFileInfo', children=[translations])], text=False)


def icon_resources() -> list[tuple[int, int, bytes]]:
    from app_icon import _PNG_ICONS
    entries, resources = [], []
    for identifier, encoded in enumerate(_PNG_ICONS, 1):
        data = base64.b64decode(encoded, validate=True)
        if data[:8] != b'\x89PNG\r\n\x1a\n':
            raise ValueError('Invalid icon image')
        width, height = struct.unpack('>II', data[16:24])
        if not 0 < width <= 256 or not 0 < height <= 256:
            raise ValueError('Invalid icon dimensions')
        entries.append(struct.pack('<BBBBHHIH', width % 256, height % 256, 0, 0, 1, 32, len(data), identifier))
        resources.append((3, identifier, data))  # RT_ICON
    if not entries:
        raise ValueError('Missing desktop icon')
    resources.append((14, 1, struct.pack('<HHH', 0, 1, len(entries)) + b''.join(entries)))
    return resources


def _resource_api():
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    api.LoadLibraryExW.restype = wintypes.HMODULE
    api.FreeLibrary.argtypes = [wintypes.HMODULE]
    api.FreeLibrary.restype = wintypes.BOOL
    api.BeginUpdateResourceW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
    api.BeginUpdateResourceW.restype = wintypes.HANDLE
    api.UpdateResourceW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                    wintypes.WORD, ctypes.c_void_p, wintypes.DWORD]
    api.UpdateResourceW.restype = wintypes.BOOL
    api.EndUpdateResourceW.argtypes = [wintypes.HANDLE, wintypes.BOOL]
    api.EndUpdateResourceW.restype = wintypes.BOOL
    return api


def _identifier(value):
    return ctypes.c_void_p(value) if isinstance(value, int) else ctypes.cast(ctypes.c_wchar_p(value), ctypes.c_void_p)


def _old_brand_resources(api, path: Path) -> list[tuple[int, int | str, int]]:
    from ctypes import wintypes
    names_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.c_ssize_t)
    languages_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p,
                                            ctypes.c_void_p, wintypes.WORD, ctypes.c_ssize_t)
    api.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, names_callback, ctypes.c_ssize_t]
    api.EnumResourceNamesW.restype = wintypes.BOOL
    api.EnumResourceLanguagesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p,
                                          languages_callback, ctypes.c_ssize_t]
    api.EnumResourceLanguagesW.restype = wintypes.BOOL
    module = api.LoadLibraryExW(str(path), None, 0x2 | 0x20)  # data/image resources only
    if not module:
        raise ctypes.WinError(ctypes.get_last_error())
    records = []
    try:
        for resource_type in (3, 14, 16):
            def collect_name(module, kind, name, _parameter):
                key = int(name) if int(name) <= 0xFFFF else ctypes.wstring_at(name)
                def collect_language(_module, _type, _name, language, _unused):
                    records.append((resource_type, key, int(language)))
                    return True
                callback = languages_callback(collect_language)
                api.EnumResourceLanguagesW(module, kind, name, callback, 0)
                return True
            callback = names_callback(collect_name)
            api.EnumResourceNamesW(module, _identifier(resource_type), callback, 0)
    finally:
        api.FreeLibrary(module)
    return records


def _brand_copy(path: Path, description: str, version: str) -> None:
    api = _resource_api()
    previous = _old_brand_resources(api, path)
    handle = api.BeginUpdateResourceW(str(path), False)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for kind, name, language in previous:
            if not api.UpdateResourceW(handle, _identifier(kind), _identifier(name), language, None, 0):
                raise ctypes.WinError(ctypes.get_last_error())
        resources = [*icon_resources(), (16, 1, version_resource(description, path.name, version))]
        for kind, name, data in resources:
            buffer = ctypes.create_string_buffer(data)
            if not api.UpdateResourceW(handle, _identifier(kind), _identifier(name), 0, buffer, len(data)):
                raise ctypes.WinError(ctypes.get_last_error())
        committed, handle = handle, None
        if not api.EndUpdateResourceW(committed, False):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if handle:
            api.EndUpdateResourceW(handle, True)


def _sha(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _plain(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and not path.is_junction()


def _complete(directory: Path, fingerprint: str, names: set[str]) -> bool:
    try:
        if directory.is_symlink() or directory.is_junction():
            return False
        manifest = directory / 'host.json'
        if not _plain(manifest) or manifest.stat().st_size > 16384:
            return False
        data = json.loads(manifest.read_text(encoding='utf-8'))
        files = data.get('files', {})
        return (data.get('schema') == HOST_SCHEMA and data.get('fingerprint') == fingerprint
                and set(files) == names
                and all(_plain(directory / name) and _sha(directory / name) == digest for name, digest in files.items()))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def prepare_windows_hosts(project: Path) -> dict[str, Path]:
    """Build one shared desktop/worker host, leaving existing files intact."""
    if os.name != 'nt' or sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32:
        return {}
    project = Path(project).resolve()
    venv = project / '.venv'
    config = venv / 'pyvenv.cfg'
    if not _plain(config) or venv.is_symlink() or venv.is_junction():
        return {}
    base = Path(sys.base_prefix)
    sources = {name: base / name for name in ('python.exe', 'python312.dll')}
    if not all(_plain(path) for path in sources.values()):
        return {}
    for name in ('python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll'):
        if _plain(base / name):
            sources[name] = base / name
    from app_icon import _PNG_ICONS
    match = re.search(r'REMAKE (\d+\.\d+\.\d+)', (project / 'VERSION.txt').read_text(encoding='utf-8'))
    if match is None:
        return {}
    version = match[1]
    hashes = {name: _sha(path) for name, path in sources.items()}
    fingerprint = hashlib.sha256(json.dumps({'schema': HOST_SCHEMA, 'version': version, 'filename': HOST_FILENAME,
        'source': hashes, 'venv': _sha(config), 'icons': list(_PNG_ICONS)}, sort_keys=True).encode()).hexdigest()
    directory = venv / ('.farol-host-' + fingerprint[:16])
    names = {filename for filename in sources if filename.endswith('.dll')} | {role[0] for role in ROLES.values()}
    if not _complete(directory, fingerprint, names):
        if directory.exists() or directory.is_symlink() or directory.is_junction():
            raise OSError('La copia privada de los ejecutables de Farol no supera su verificación.')
        with tempfile.TemporaryDirectory(prefix='.farol-host-build-', dir=venv) as temporary:
            staging = Path(temporary) / 'ready'
            staging.mkdir()
            for name, source in sources.items():
                if name.endswith('.dll'):
                    shutil.copyfile(source, staging / name)
            for filename, description in set(ROLES.values()):
                shutil.copyfile(sources['python.exe'], staging / filename)
                _brand_copy(staging / filename, description, version)
            (staging / 'host.json').write_text(json.dumps({'schema': HOST_SCHEMA, 'fingerprint': fingerprint,
                'files': {name: _sha(staging / name) for name in sorted(names)}}), encoding='utf-8')
            try:
                staging.rename(directory)
            except OSError:
                if not _complete(directory, fingerprint, names):
                    raise
    return {role: directory / filename for role, (filename, _description) in ROLES.items()}


def desktop_python(project: Path, role: str) -> Path | None:
    if role not in ROLES:
        raise ValueError('Unknown desktop role')
    if os.environ.get('DARWIN_PLAIN_HOST') == '1':
        return None
    try:
        return prepare_windows_hosts(project).get(role)
    except (OSError, ValueError):
        return None  # a cosmetic host failure must not prevent using the bot


def host_environment(values: dict) -> dict:
    result = dict(values)
    for name in ('__PYVENV_LAUNCHER__', 'PYTHONEXECUTABLE'):
        result.pop(name, None)
    return result


def normalize_base_executable() -> None:
    # CPython's venv discovery assumes the base executable shares its name.
    # A private Farol host has a different name, so retain the real base
    # interpreter for packages which create another virtual environment.
    names = {HOST_FILENAME, 'DarwinArchipelago.exe', 'Darwin.exe', 'DarwinPanel.exe', 'DarwinBot.exe'}
    if os.name == 'nt' and Path(sys.executable).name in names:
        base = Path(sys.base_prefix) / 'python.exe'
        if base.is_file():
            sys._base_executable = str(base)
        from app_icon import set_taskbar_identity
        set_taskbar_identity()


normalize_base_executable()

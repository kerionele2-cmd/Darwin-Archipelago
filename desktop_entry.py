"""Install one GUI entry and back up only recognized, unmodified old launchers."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import tempfile

ENTRY_SCRIPT = b'Option Explicit\nDim fs, sh, base, app, python, command\nSet fs = CreateObject("Scripting.FileSystemObject")\nSet sh = CreateObject("WScript.Shell")\nbase = fs.GetParentFolderName(WScript.ScriptFullName)\napp = fs.BuildPath(base, "Farol")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = fs.BuildPath(base, "Darwin")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = base\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then\n  MsgBox "No encontre los archivos de Farol. Extrae el ZIP completo.", 16, "Farol"\n  WScript.Quit 1\nEnd If\nsh.CurrentDirectory = app\npython = fs.BuildPath(app, ".venv\\Scripts\\pythonw.exe")\nIf fs.FileExists(python) Then\n  command = Q(python)\nElse\n  command = "pyw.exe -3.12"\nEnd If\ncommand = command & " " & Q(fs.BuildPath(app, "iniciar_darwin.py"))\nOn Error Resume Next\nsh.Run command, 1, False\nIf Err.Number <> 0 Then\n  MsgBox "No se pudo abrir Farol. Instala Python 3.12 de 64 bits con el launcher de Windows e intentalo otra vez.", 16, "Farol"\n  WScript.Quit 1\nEnd If\nOn Error GoTo 0\n\nFunction Q(value)\n  Q = Chr(34) & value & Chr(34)\nEnd Function\n'

_SELECTION = b'app = fs.BuildPath(base, "Farol")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = fs.BuildPath(base, "Darwin")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = base'

LEGACY_BATCH_HASHES = frozenset({
    '222e015f0818991258a628c8bfd5210866985370fb9361bf2e7e150a71915eaa',
    '33b51cb1515d8021632b65b9b66ef3e55bc9155f2fc902aeaa83ac007de2c73a',
    '3480f741de0d0e2539bba4b7dcebed360668bb6ea16159d45cd8354429179176',
    '47044e406eee80d7a802a8d4c0d289646b33e088875bb20aac5849aa7b864c4c',
    '7815f09a0858b4c182118f6c5a14f045defe366429cd4c4e5714598f1630592a',
})


def _canonical(data: bytes) -> bytes:
    return data.replace(b'\r\n', b'\n')


def _digest(data: bytes) -> str:
    return hashlib.sha256(_canonical(data)).hexdigest()


def _script(layout: str) -> bytes:
    if layout == 'Darwin':
        lines = b'app = fs.BuildPath(base, "Darwin")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = fs.BuildPath(base, "Farol")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = base'
    elif layout == 'flat':
        lines = b'app = base\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = fs.BuildPath(base, "Farol")\nIf Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = fs.BuildPath(base, "Darwin")'
    else:
        return ENTRY_SCRIPT
    return ENTRY_SCRIPT.replace(_SELECTION, lines)


KNOWN_GUI_HASHES = frozenset(_digest(_script(layout)) for layout in ('Farol', 'Darwin', 'flat'))


def _plain(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and not path.is_junction()


def _owned_gui(path: Path) -> bool:
    return _plain(path) and _digest(path.read_bytes()) in KNOWN_GUI_HASHES


def _owned_batch(path: Path) -> bool:
    return _plain(path) and _digest(path.read_bytes()) in LEGACY_BATCH_HASHES


def _owned_native(path: Path) -> bool:
    import launcher_assets
    recognized=getattr(launcher_assets,'RECOGNIZED_HASHES',launcher_assets.HASHES.values())
    return _plain(path) and hashlib.sha256(path.read_bytes()).hexdigest() in recognized


def install_entry(root: Path) -> Path | None:
    """Install the native GUI entry, preserving the active install and old files."""
    from launcher_assets import HASHES, launcher_bytes
    temporary = None
    backup = None
    try:
        root = root.resolve()
        if (root / '.git').exists() or not _plain(root / 'iniciar_darwin.py'):
            return None
        directory, layout = root, 'flat'
        if root.name.casefold() in {'farol', 'darwin'}:
            parent = root.parent
            if (_owned_native(parent/'Farol.exe') or _owned_gui(parent/'INICIAR.vbs')
                    or _owned_batch(parent/'INICIAR.bat')):
                directory = parent
                layout = 'Farol' if root.name.casefold() == 'farol' else 'Darwin'
            elif any((parent/name).exists() or (parent/name).is_symlink()
                     for name in ('Farol.exe','INICIAR.vbs','INICIAR.bat')):
                return None
        if (directory / '.git').exists():
            return None
        target = directory/'Farol.exe'
        gui, batch = directory/'INICIAR.vbs', directory/'INICIAR.bat'
        if any(path.is_symlink() or path.is_junction() for path in (target,gui,batch)):
            return None
        if target.exists() and not _owned_native(target):
            return None
        if gui.exists() and not _owned_gui(gui):
            return None
        if batch.exists() and not _owned_batch(batch):
            return None
        if not _plain(target) or hashlib.sha256(target.read_bytes()).hexdigest()!=HASHES[layout]:
            data = launcher_bytes(layout)
            with tempfile.NamedTemporaryFile(dir=directory,prefix='.farol-inicio-',delete=False) as stream:
                temporary=Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(target)
            temporary=None
        retired = [path for path,owned in ((gui,_owned_gui),(batch,_owned_batch)) if owned(path)]
        if retired:
            backups=root/'inicio_anterior'
            if backups.is_symlink() or backups.is_junction():
                return target
            backups.mkdir(mode=0o700,exist_ok=True)
            for path in retired:
                fd,filename=tempfile.mkstemp(prefix='INICIAR-',suffix=path.suffix,dir=backups)
                os.close(fd)
                backup=Path(filename)
                path.replace(backup)
                backup=None
        return target
    except OSError:
        logging.getLogger('farol.startup').warning('No pude preparar el acceso Farol.exe; se conserva el acceso anterior.')
        return None
    finally:
        for path in (temporary,backup):
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

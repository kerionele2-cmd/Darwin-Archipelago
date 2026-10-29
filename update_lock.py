"""OS-backed leases prevent updates while a panel or its bot still uses files.

Lock files are stable names, not PID markers: the operating system releases a
lease when its owner exits, including force termination. Their descriptors are
never inherited by a subprocess.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import stat


_WINDOWS = os.name == "nt"


class InstallationBusy(RuntimeError):
    pass


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _lock_descriptor(descriptor: int) -> None:
    try:
        if _WINDOWS:
            import msvcrt
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            raise InstallationBusy("La instalación está siendo utilizada por otro proceso de Darwin.") from exc
        raise


def _unlock_descriptor(descriptor: int) -> None:
    if _WINDOWS:
        import msvcrt
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(descriptor, fcntl.LOCK_UN)


class InstallationLease:
    def __init__(self, root: Path, kind: str):
        if kind not in {"panel", "bot"}:
            raise ValueError("El bloqueo debe ser de panel o bot.")
        self.root = Path(root).resolve()
        self.kind = kind
        self._descriptor: int | None = None

    def __enter__(self) -> "InstallationLease":
        if self._descriptor is not None:
            raise RuntimeError("Este bloqueo ya está adquirido.")
        directory = self.root / ".updates"
        descriptor = None
        directory_descriptor = None
        try:
            if _linked(directory):
                raise RuntimeError("La carpeta .updates no puede ser un enlace.")
            directory.mkdir(exist_ok=True)
            if _linked(directory) or not directory.is_dir():
                raise RuntimeError("La carpeta .updates no es una carpeta local válida.")
            path = directory / f"{self.kind}.lock"
            if _linked(path):
                raise RuntimeError("El archivo de bloqueo no puede ser un enlace.")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOINHERIT", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            if not _WINDOWS:
                directory_descriptor = os.open(
                    directory, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                )
                descriptor = os.open(path.name, flags, 0o600, dir_fd=directory_descriptor)
                current = directory.stat(follow_symlinks=False)
                original = os.fstat(directory_descriptor)
                if current.st_dev != original.st_dev or current.st_ino != original.st_ino:
                    raise RuntimeError("La carpeta de actualizaciones cambió durante el acceso.")
            else:
                descriptor = os.open(path, flags, 0o600)
            os.set_inheritable(descriptor, False)
            details = os.fstat(descriptor)
            if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1 or _linked(path) or _linked(directory):
                raise RuntimeError("El bloqueo debe ser un archivo local sin enlaces.")
            if details.st_size == 0:
                os.write(descriptor, b"\0")
            _lock_descriptor(descriptor)
            self._descriptor = descriptor
            descriptor = None
            return self
        except InstallationBusy:
            label = "otro panel sigue abierto" if self.kind == "panel" else "el bot sigue ejecutándose"
            raise InstallationBusy(f"No se puede usar la instalación: {label}.") from None
        except OSError as exc:
            raise RuntimeError("No se pudo proteger la instalación mediante su archivo de bloqueo.") from exc
        finally:
            if directory_descriptor is not None:
                os.close(directory_descriptor)
            if descriptor is not None:
                os.close(descriptor)

    def close(self) -> None:
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            try:
                _unlock_descriptor(descriptor)
            except OSError:
                pass
            finally:
                os.close(descriptor)

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

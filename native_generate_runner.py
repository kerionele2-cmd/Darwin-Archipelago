from __future__ import annotations

import argparse
import atexit
import builtins
import hashlib
import os
import re
import runpy
import shutil
import sys
import threading
import traceback
import zlib
from pathlib import Path

from runtime_common import (
    configure_runtime,
    prime_known_apworld_dependencies,
    protect_archipelago_binary_dependencies,
)


def _stack_snapshot() -> str:
    """Inspect live Python frames with the GIL, without reading locals/source."""
    frames = sys._current_frames()
    frame = None
    try:
        own_id = threading.get_ident()
        main_id = threading.main_thread().ident
        identifiers = sorted(frames, key=lambda ident: (ident != main_id, ident))
        lines = ["DARWIN_DIAGNOSTIC:stack_snapshot (solo lectura; no cancela la generación)"]
        size = len(lines[0])
        for ident in [ident for ident in identifiers if ident != own_id][:16]:
            lines.append(f"Thread {ident} (most recent call first):")
            frame = frames[ident]
            for _ in range(64):
                if frame is None:
                    break
                code = frame.f_code
                # ascii() escapes paths/function names, including control
                # characters. Do not call linecache/importers or inspect locals.
                line = (f"  File {ascii(code.co_filename[:1000])}, line {frame.f_lineno}, "
                        f"in {ascii(code.co_name[:160])}")
                size += len(line)
                if size > 30000:
                    lines.append("  [diagnóstico limitado a 30 KB]")
                    return "\n".join(lines)
                lines.append(line)
                frame = frame.f_back
            if frame is not None:
                lines.append("  [máximo de 64 marcos por hilo]")
        return "\n".join(lines)
    finally:
        # Do not retain the generator's frames/objects between samples.
        frame = None
        frames.clear()


def _diagnostic_loop(stopped: threading.Event, interval: float) -> None:
    while not stopped.wait(interval):
        try:
            snapshot = _stack_snapshot()
        except Exception:
            snapshot = "DARWIN_INFO:diagnostic_stack=unavailable"
        if stopped.is_set():
            return
        try:
            print(snapshot, file=sys.stderr, flush=True)
        except Exception:
            # A closed/broken diagnostic stream must not affect generation.
            return


def run_with_diagnostics(action=None, *, interval: float = 120.0) -> int:
    """Optional Python-thread diagnostics never arm a native watchdog."""

    print("DARWIN_STAGE:runner_start", flush=True)
    print(f"DARWIN_INFO:python_optimize={sys.flags.optimize}", flush=True)
    stopped = threading.Event()
    worker = threading.Thread(target=_diagnostic_loop, args=(stopped, interval),
                              name="FarolGenerationDiagnostics", daemon=True)
    started = False
    try:
        try:
            worker.start()
            started = True
            print(
                "DARWIN_INFO:diagnostic_stack=python_thread; una traza periódica muestra dónde espera "
                "el proceso. No establece un límite de tiempo ni cancela la generación.",
                flush=True,
            )
        except (RuntimeError, OSError, ValueError):
            print("DARWIN_INFO:diagnostic_stack=unavailable", flush=True)
        return (main if action is None else action)()
    finally:
        stopped.set()
        if started:
            worker.join(timeout=1)


def _crc32_file(path: Path) -> str:
    crc = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            crc = zlib.crc32(chunk, crc)
    return f"{crc & 0xFFFFFFFF:08X}"


def _prepare_dk64_rom(ap_dir: Path, project_dir: Path, override_worlds: list[str]) -> None:
    """Prepare the DK64 base ROM in the directory DK64 actually sees."""
    if not any(str(name).casefold() == "dk64" for name in override_worlds):
        return

    expected = "D44B4FC6"
    imports_dir = project_dir / "data" / "imports"
    targets = [ap_dir / "dk64.z64", project_dir / "dk64.z64"]

    valid_source: Path | None = None
    for target in targets:
        if target.is_file():
            crc = _crc32_file(target)
            if crc == expected:
                valid_source = target
                break
            print(f"DARWIN_INFO:dk64_rom_target_invalid crc={crc} path={target}", flush=True)

    if valid_source is None and imports_dir.is_dir():
        candidates = []
        preferred = imports_dir / "dk64.z64"
        if preferred.is_file():
            candidates.append(preferred)
        for ext in ("*.z64", "*.n64", "*.v64"):
            for candidate in sorted(imports_dir.glob(ext), key=lambda x: x.name.casefold()):
                if candidate not in candidates:
                    candidates.append(candidate)
        seen_bad: list[tuple[str, str]] = []
        for candidate in candidates:
            try:
                crc = _crc32_file(candidate)
            except OSError:
                continue
            if crc == expected:
                valid_source = candidate
                break
            seen_bad.append((candidate.name, crc))
        if valid_source is None and seen_bad:
            details = ", ".join(f"{name}={crc}" for name, crc in seen_bad[:5])
            print(f"DARWIN_ERROR:dk64_rom_invalid expected={expected} found={details}", flush=True)
            raise RuntimeError(
                "DK64 ROM inválida. El APWorld DK64 v1.5.8 requiere la ROM vanilla USA "
                f"en big endian con CRC32 {expected}. Encontré: {details}."
            )

    if valid_source is None:
        print(f"DARWIN_ERROR:dk64_rom_missing expected={expected} dir={imports_dir}", flush=True)
        raise RuntimeError(
            "DK64 necesita una ROM base local para generar. Coloca tu ROM legalmente obtenida "
            f"de Donkey Kong 64 USA, vanilla y big endian (CRC32 {expected}) dentro de "
            "data/imports/; el nombre del archivo puede ser cualquiera."
        )

    for target in targets:
        try:
            if target.resolve() != valid_source.resolve():
                shutil.copy2(valid_source, target)
        except OSError as exc:
            raise RuntimeError(f"No pude preparar la ROM DK64 en {target}: {exc}") from exc
    print(
        f"DARWIN_INFO:dk64_rom=ready crc={expected} source={valid_source} runtime={targets[0]}",
        flush=True,
    )


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _players_need_core_oot(players_dir: Path) -> bool:
    """Return True only for the core `Ocarina of Time` world."""
    game_value = re.compile(
        r"^\s*game\s*:\s*[\"']?Ocarina of Time[\"']?\s*(?:#.*)?$",
        re.IGNORECASE | re.MULTILINE,
    )
    weighted_key = re.compile(
        r"^\s*[\"']?Ocarina of Time[\"']?\s*:\s*(?:[-+]?\d|\{)",
        re.IGNORECASE | re.MULTILINE,
    )
    for pattern in ("*.yaml", "*.yml"):
        for path in players_dir.glob(pattern):
            try:
                text = path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            if game_value.search(text) or weighted_key.search(text):
                return True
    return False


def _prepare_oot_rom(ap_dir: Path, user_dir: Path, project_dir: Path, players_dir: Path) -> None:
    """Make the legal OoT v1.0 base ROM available to core OoT generation."""
    if not _players_need_core_oot(players_dir):
        return

    expected_hashes = {
        "5bd1fe107bf8106b2ab6650abecd54d6",  # normal
        "6697768a7a7df2dd27a692a2638ea90b",  # byte-swapped
        "05f0f3ebacbc8df9243b6148ffe4792f",  # decompressed
    }
    target_name = "The Legend of Zelda - Ocarina of Time.z64"
    imports_dir = project_dir / "data" / "imports"
    targets = [user_dir / target_name, ap_dir / target_name]

    valid_source: Path | None = None
    valid_md5: str | None = None
    for target in targets:
        if not target.is_file():
            continue
        try:
            digest = _md5_file(target)
        except OSError:
            continue
        if digest in expected_hashes:
            valid_source, valid_md5 = target, digest
            break

    if valid_source is None and imports_dir.is_dir():
        candidates: list[Path] = []
        preferred_names = (
            "oot.z64",
            "Ocarina of Time.z64",
            target_name,
        )
        for name in preferred_names:
            candidate = imports_dir / name
            if candidate.is_file() and candidate not in candidates:
                candidates.append(candidate)
        for ext in ("*.z64", "*.n64", "*.v64"):
            for candidate in sorted(imports_dir.glob(ext), key=lambda x: x.name.casefold()):
                if candidate not in candidates:
                    candidates.append(candidate)
        for candidate in candidates:
            try:
                digest = _md5_file(candidate)
            except OSError:
                continue
            if digest in expected_hashes:
                valid_source, valid_md5 = candidate, digest
                break

    if valid_source is None:
        print(f"DARWIN_ERROR:oot_rom_missing dir={imports_dir}", flush=True)
        raise RuntimeError(
            "Ocarina of Time necesita su ROM base v1.0 para generar. Coloca tu copia legal "
            "dentro de data/imports/ (puede llamarse oot.z64, Ocarina of Time.z64 u otro nombre). "
            "Farol la identifica por MD5 y no abre selectores de archivo ocultos."
        )

    for target in targets:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.resolve() != valid_source.resolve():
                shutil.copy2(valid_source, target)
        except OSError as exc:
            raise RuntimeError(f"No pude preparar la ROM de Ocarina of Time en {target}: {exc}") from exc
    print(
        f"DARWIN_INFO:oot_rom=ready md5={valid_md5} source={valid_source} runtime={targets[0]}",
        flush=True,
    )


def _install_noninteractive_dialog_guard():
    """Fail fast instead of waiting forever on a hidden ROM/file picker."""
    restorers = []

    try:
        import Utils  # type: ignore
        if hasattr(Utils, "open_filename"):
            original = Utils.open_filename
            def blocked_open_filename(*args, **kwargs):  # type: ignore[no-untyped-def]
                title = args[0] if args else kwargs.get("title", "archivo")
                raise RuntimeError(
                    "DARWIN_INTERACTIVE_FILE_DIALOG_BLOCKED: "
                    f"un APWorld intentó abrir un selector de archivo ({title}). "
                    "Falta una ROM/archivo local requerido para generar."
                )
            Utils.open_filename = blocked_open_filename
            restorers.append(lambda: setattr(Utils, "open_filename", original))
    except Exception:
        pass

    try:
        from tkinter import filedialog  # type: ignore
        for name in ("askopenfilename", "askopenfilenames", "askopenfile", "askopenfiles"):
            if not hasattr(filedialog, name):
                continue
            original = getattr(filedialog, name)
            def blocked_dialog(*args, _name=name, **kwargs):  # type: ignore[no-untyped-def]
                title = kwargs.get("title") or _name
                raise RuntimeError(
                    "DARWIN_INTERACTIVE_FILE_DIALOG_BLOCKED: "
                    f"un APWorld intentó abrir un selector de archivo ({title}). "
                    "Configura el archivo requerido antes de generar."
                )
            setattr(filedialog, name, blocked_dialog)
            restorers.append(lambda n=name, o=original: setattr(filedialog, n, o))
    except Exception:
        pass

    def restore() -> None:
        for fn in reversed(restorers):
            try:
                fn()
            except Exception:
                pass
    return restore


def _install_executor_error_guard():
    """Avoid hanging forever in ThreadPoolExecutor.__exit__ when an error already happened.

    In Archipelago's Main.py, if an exception is raised inside ``with ThreadPoolExecutor()``
    while a world's worker thread (for example an OoT variant in ``fill_slot_data``)
    is waiting on a ``threading.Event`` that will never be set, ``shutdown(wait=True)``
    deadlocks and hides the real traceback. Normal error-free runs keep standard waiting.
    """
    aborted = False
    try:
        import concurrent.futures
        cls = concurrent.futures.ThreadPoolExecutor
        has_own = "__exit__" in cls.__dict__
        original_exit = cls.__exit__

        def guarded_exit(self, exc_type, exc_val, exc_tb):  # type: ignore[no-untyped-def]
            nonlocal aborted
            if exc_type is None:
                return original_exit(self, exc_type, exc_val, exc_tb)
            aborted = True
            print(
                f"DARWIN_INFO:executor_abort_on_error={getattr(exc_type, '__name__', exc_type)}",
                flush=True,
            )
            try:
                self.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                self.shutdown(wait=False)
            except Exception:
                pass
            return False

        cls.__exit__ = guarded_exit  # type: ignore[method-assign]

        def restore() -> None:
            if has_own:
                cls.__exit__ = original_exit  # type: ignore[method-assign]
            else:
                try:
                    delattr(cls, "__exit__")
                except AttributeError:
                    pass

        return restore, (lambda: aborted)
    except Exception:
        return (lambda: None), (lambda: False)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archipelago-dir", required=True)
    parser.add_argument("--user-dir", required=True)
    parser.add_argument("--players-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--multi", type=int, required=True)
    parser.add_argument("--spoiler", type=int, choices=(0, 2), default=2)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--race", action="store_true")
    parser.add_argument("--override-world", action="append", default=[])
    args = parser.parse_args()

    ap_dir = Path(args.archipelago_dir).resolve()
    user_dir = Path(args.user_dir).resolve()
    players = Path(args.players_dir).resolve()
    output = Path(args.output_dir).resolve()
    if not (ap_dir / "Generate.py").is_file():
        print(f"ERROR: Generate.py no encontrado en {ap_dir}", flush=True)
        return 2
    (user_dir / "worlds").mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)

    project_dir = Path(__file__).resolve().parent
    print("DARWIN_STAGE:checking_local_files", flush=True)
    _prepare_dk64_rom(ap_dir, project_dir, list(args.override_world))
    _prepare_oot_rom(ap_dir, user_dir, project_dir, players)

    print("DARWIN_STAGE:preparing_dependencies", flush=True)
    dependency_notes = prime_known_apworld_dependencies(user_dir)
    print("DARWIN_STAGE:loading_runtime", flush=True)
    hidden = configure_runtime(ap_dir, user_dir, set(args.override_world))
    restore_dialogs = _install_noninteractive_dialog_guard()
    restore_executor, executor_aborted = _install_executor_error_guard()
    print("DARWIN_INFO:noninteractive_dialog_guard=enabled", flush=True)
    print("DARWIN_STAGE:runtime_ready", flush=True)
    if hidden:
        print("DARWIN_INFO:hidden_builtin_worlds=" + ",".join(sorted(hidden)), flush=True)
    for note in dependency_notes:
        print("DARWIN_INFO:dependency=" + note, flush=True)

    generate_py = ap_dir / "Generate.py"

    disabled_weights = (user_dir / "__darwin_no_external_weights__.yaml").resolve()
    disabled_meta = (user_dir / "__darwin_no_external_meta__.yaml").resolve()
    for sentinel in (disabled_weights, disabled_meta):
        try:
            sentinel.unlink()
        except FileNotFoundError:
            pass

    argv = [
        str(generate_py),
        "--player_files_path", str(players),
        "--outputpath", str(output),
        "--multi", str(max(1, args.multi)),
        "--spoiler", str(args.spoiler),
        "--weights_file_path", str(disabled_weights),
        "--meta_file_path", str(disabled_meta),
    ]
    print("DARWIN_INFO:external_weights_meta=disabled_sentinel", flush=True)
    if args.race:
        argv.append("--race")
    if args.seed is not None:
        argv += ["--seed", str(args.seed)]

    # Generate.py registers an interactive atexit input. Suppress only that callback.
    real_register = atexit.register
    def safe_register(func, *cb_args, **cb_kwargs):  # type: ignore[no-untyped-def]
        if func is builtins.input and cb_args == ("Press enter to close.",):
            return func
        return real_register(func, *cb_args, **cb_kwargs)
    atexit.register = safe_register  # type: ignore[assignment]
    sys.argv = argv
    print("DARWIN_STAGE:generate_start", flush=True)
    failed_with_aborted_executor = False
    exit_code = 0
    try:
        with protect_archipelago_binary_dependencies(ap_dir):
            runpy.run_path(str(generate_py), run_name="__main__")
    except SystemExit as exc:
        if exc.code in (None, 0):
            return 0
        if executor_aborted():
            failed_with_aborted_executor = True
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr, flush=True)
            exit_code = exc.code if isinstance(exc.code, int) and exc.code != 0 else 1
        else:
            raise
    except BaseException:
        if executor_aborted():
            failed_with_aborted_executor = True
            traceback.print_exc()
            exit_code = 1
        else:
            raise
    finally:
        restore_executor()
        restore_dialogs()
        atexit.register = real_register  # type: ignore[assignment]

    if failed_with_aborted_executor:
        # Bypass concurrent.futures.thread._python_exit, which would otherwise join
        # orphaned worker threads forever after the error traceback was already printed.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exit_code)

    print("DARWIN_STAGE:generate_complete", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(run_with_diagnostics())

"""Read-only session summaries for the desktop panel; no Discord or credential access."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from durable_json import read_snapshot_bytes


MAX_STATE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class SessionFile:
    kind: str
    filename: str
    present: bool
    slots: tuple[str, ...] = ()
    games: tuple[str, ...] = ()
    stored_filename: str = ""
    sha256: str | None = None


@dataclass(frozen=True)
class SessionOverview:
    key: str
    name: str
    status: str
    files: tuple[SessionFile, ...]

    @property
    def yamls(self) -> tuple[SessionFile, ...]:
        return tuple(file for file in self.files if file.kind == "YAML")

    @property
    def apworlds(self) -> tuple[SessionFile, ...]:
        return tuple(file for file in self.files if file.kind == "APWorld")


@dataclass(frozen=True)
class SessionSnapshot:
    sessions: tuple[SessionOverview, ...] = ()
    unreadable: int = 0
    error: str | None = None


def _text(value: object, default: str = "") -> str:
    if not isinstance(value, str):
        return default
    return " ".join(value.split())[:500] or default


def _labels(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(label for item in value if (label := _text(item))))


def _plain_file(directory: Path, name: str) -> bool:
    if (not name or name in {".", ".."} or any(char in name for char in ("/", "\\", ":"))):
        return False
    candidate = directory / name
    try:
        return (not directory.is_symlink() and not candidate.is_symlink()
                and candidate.is_file())
    except OSError:
        return False


def _read_state(path: Path) -> dict:
    if path.is_symlink():
        raise ValueError("session state must not be a symbolic link")
    raw = read_snapshot_bytes(path, MAX_STATE_BYTES + 1)
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError("session state is too large")
    state = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(state, dict):
        raise ValueError("session state must be an object")
    return state


def _files(directory: Path, state: dict) -> tuple[SessionFile, ...]:
    result: list[SessionFile] = []
    for bucket, folder, kind in (("yamls", "Players", "YAML"), ("apworlds", "APWorlds", "APWorld")):
        records = state.get(bucket)
        if not isinstance(records, dict):
            continue
        for filename, record in sorted(records.items(), key=lambda pair: str(pair[0]).casefold()):
            if not isinstance(filename, str) or not isinstance(record, dict):
                continue
            games = _labels(record.get("games"))
            if not games and (game := _text(record.get("game"))):
                games = (game,)
            result.append(SessionFile(
                kind=kind, filename=_text(record.get("original_name"), filename),
                present=_plain_file(directory / folder, filename),
                slots=_labels(record.get("slots")), games=games,
                stored_filename=filename,
                sha256=(record["sha256"].lower()
                        if isinstance(record.get("sha256"), str)
                        and re.fullmatch(r"[a-fA-F0-9]{64}", record["sha256"]) else None),
            ))
    return tuple(result)


def read_session_snapshot(data_dir: Path) -> SessionSnapshot:
    """Inspect saved sessions without creating folders or touching stored state."""
    root = Path(data_dir) / "sessions"
    try:
        if not root.exists():
            return SessionSnapshot()
        directories = sorted(root.iterdir(), key=lambda path: path.name.casefold())
    except OSError:
        return SessionSnapshot(error="No se pudo leer la carpeta de sesiones.")
    sessions: list[SessionOverview] = []
    unreadable = 0
    for directory in directories:
        try:
            if directory.is_symlink() or not directory.is_dir():
                continue
            state_path = directory / "state.json"
            if not state_path.exists():
                continue
            state = _read_state(state_path)
            event = state.get("event")
            event = event if isinstance(event, dict) else {}
            status = "Preparando"
            generation = state.get("generation")
            if isinstance(generation, dict) and generation.get("archive"):
                status = "Generada"
            if _plain_file(directory, "hosted-room.json"):
                status = "Sala creada"
            if state.get("closed"):
                status = "Cerrada"
            sessions.append(SessionOverview(
                key=directory.name,
                name=_text(event.get("name"), "Partida sin nombre"),
                status=status, files=_files(directory, state),
            ))
        except FileNotFoundError:
            # A session can be removed by automatic cleanup during this scan.
            continue
        except (OSError, ValueError, TypeError, UnicodeError):
            unreadable += 1
    return SessionSnapshot(tuple(sessions), unreadable)

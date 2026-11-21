from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from config import Config
from durable_json import InvalidJSON, atomic_bytes, backup_path, ensure_backup, read_object, write_object


class StateError(RuntimeError):
    pass


class DuplicateInput(StateError):
    def __init__(self, filename: str):
        super().__init__('Ese archivo ya fue agregado a la sesión.')
        self.filename = filename


DEFAULT_ROOM_SETTINGS: dict[str, Any] = {
    "hint_cost": 10,
    "location_check_points": 1,
    "release_mode": "auto",
    "collect_mode": "auto",
    "remaining_mode": "goal",
    "joke_event_enabled": False,
}


@dataclass(frozen=True)
class InputRecord:
    kind: str
    filename: str
    original_name: str
    uploader_id: int | None
    owner_id: str | None
    source_message_id: int | None
    source_attachment_id: int | None
    slots: tuple[str, ...] = ()
    games: tuple[str, ...] = ()
    game: str | None = None
    world_version: str | None = None
    package_root: str | None = None
    sha256: str | None = None


class SessionStore:
    SCHEMA = 4
    MAX_REMOVED_ATTACHMENT_IDS = 32768

    def __init__(self, config: Config):
        self.config = config
        self.sessions_dir = config.data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        (config.data_dir / "imports").mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, asyncio.Lock] = {}
        self._deleted_keys: set[str] = set()
        self._frozen_inputs: set[str] = set()
        # Caché del estado ya validado/normalizado, validada por (mtime_ns, tamaño).
        # Antes cada consulta (embeds, autocompletados, paneles) releía y normalizaba
        # state.json completo desde disco.
        self._cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}

    @staticmethod
    def key(guild_id: int | None, channel_id: int) -> str:
        return f"{guild_id or 'dm'}-{channel_id}"

    def lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def is_deleted(self, key: str) -> bool:
        """Whether cleanup has removed or is currently removing this session."""
        return key in self._deleted_keys

    def freeze_inputs(self, key: str) -> None:
        self._frozen_inputs.add(key)

    def unfreeze_inputs(self, key: str) -> None:
        self._frozen_inputs.discard(key)

    def _ensure_inputs_mutable(self, key: str) -> None:
        if key in self._frozen_inputs:
            raise StateError('Espera a que termine la generación o detenla antes de cambiar sus archivos.')

    def retire_session(self, key: str) -> None:
        """Block writes while a confirmed cleanup waits for its tasks to stop."""
        self._deleted_keys.add(key)

    def _ensure_session_active(self, key: str) -> None:
        if self.is_deleted(key):
            raise StateError("La sesión fue eliminada y no puede volver a escribirse.")

    def session_dir(self, key: str) -> Path:
        return self.sessions_dir / key

    def state_path(self, key: str) -> Path:
        return self.session_dir(key) / "state.json"

    def players_dir(self, key: str) -> Path:
        self._ensure_session_active(key)
        p = self.session_dir(key) / "Players"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def apworlds_dir(self, key: str) -> Path:
        self._ensure_session_active(key)
        p = self.session_dir(key) / "APWorlds"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def output_dir(self, key: str) -> Path:
        self._ensure_session_active(key)
        p = self.session_dir(key) / "output"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def runtime_dir(self, key: str) -> Path:
        self._ensure_session_active(key)
        p = self.session_dir(key) / "runtime"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def generation_log_path(self, key: str) -> Path:
        return self.session_dir(key) / "generation_error.log"

    def hint_catalog_path(self, key: str) -> Path:
        return self.session_dir(key) / "hint_catalog.json"

    def exists(self, key: str) -> bool:
        return self.state_path(key).is_file()

    def list_keys(self) -> list[str]:
        if not self.sessions_dir.exists():
            return []
        return sorted(p.name for p in self.sessions_dir.iterdir() if p.is_dir() and (p / "state.json").is_file())

    def _default(self) -> dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "event": None,
            "room_settings": dict(DEFAULT_ROOM_SETTINGS),
            "yamls": {},
            "apworlds": {},
            "players": {},
            "slot_owners": {},
            "ui": {},
            "generation": {},
            "joke_event": {},
            "completion": {},
            "closed": False,
            "updated_at": time.time(),
        }

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def load(self, key: str) -> dict[str, Any]:
        path = self.state_path(key)
        try:
            stamp = self._stamp(path)
        except OSError as exc:
            raise StateError("No se pudo leer la sesión. Sus datos se conservan; vuelve a intentarlo.") from exc
        if stamp is None:
            self._cache.pop(key, None)
            if backup_path(path).exists():
                raise StateError('Falta el estado guardado, pero existe un respaldo. Revisa Protección en el panel; no se creará una sesión vacía encima.')
            return self._default()
        cached = self._cache.get(key)
        if cached is not None and cached[0] == stamp:
            # Se devuelve una copia: los llamadores modifican el dict y luego hacen save().
            return copy.deepcopy(cached[1])
        data = self._load_uncached(key, path)
        # Si el estado normalizado cambió algo, igualmente se cachea el resultado
        # normalizado; el archivo en disco solo se reescribe en el siguiente save().
        self._cache[key] = (stamp, copy.deepcopy(data))
        return data

    def _load_uncached(self, key: str, path: Path) -> dict[str, Any]:
        try:
            data = read_object(path)
        except (OSError, InvalidJSON) as exc:
            raise StateError('No se pudo leer el estado guardado. Sus datos se conservan; vuelve a intentarlo o revísalo en Protección.') from exc
        if not isinstance(data, dict):
            raise StateError("El estado de la sesión no es un objeto JSON válido.")
        ensure_backup(path)
        base = self._default()
        base.update(data)
        room = dict(DEFAULT_ROOM_SETTINGS)
        if isinstance(data.get("room_settings"), dict):
            room.update(data["room_settings"])
        base["room_settings"] = room
        for name in ("yamls", "apworlds", "players", "slot_owners", "ui", "generation", "joke_event", "completion"):
            if not isinstance(base.get(name), dict):
                base[name] = {}
        # Schema 3+: file ownership is independent from who uploaded the file.
        # IMPORTANT: an explicit owner_id=None means "sin asignar" and must survive
        # restarts. Only legacy records where the owner_id field did not exist are
        # migrated to the uploader.
        event = base.get("event")
        if isinstance(event, dict):
            for raw_uid in event.get("participants", []):
                try:
                    uid = int(raw_uid)
                except (TypeError, ValueError):
                    continue
                self._ensure_discord_player_data(base, uid, required_yaml=True)
        for bucket in ("yamls", "apworlds"):
            for meta in base[bucket].values():
                if not isinstance(meta, dict):
                    continue
                has_owner_field = "owner_id" in meta
                owner_id = str(meta.get("owner_id") or "").strip()
                if not owner_id and not has_owner_field:
                    # Legacy sessions (before independent ownership): files belonged
                    # to whoever uploaded them. Do this migration only once.
                    try:
                        uid = int(meta.get("uploader_id"))
                    except (TypeError, ValueError):
                        uid = 0
                    if uid:
                        owner_id = self._ensure_discord_player_data(base, uid, required_yaml=False)
                        meta["owner_id"] = owner_id
                elif owner_id.startswith("discord:"):
                    try:
                        uid = int(owner_id.split(":", 1)[1])
                    except (TypeError, ValueError):
                        uid = 0
                    if uid:
                        self._ensure_discord_player_data(base, uid, required_yaml=False)
        for slot_key, raw in list(base["slot_owners"].items()):
            if not isinstance(raw, dict):
                continue
            if not raw.get("player_id"):
                try:
                    uid = int(raw.get("user_id"))
                except (TypeError, ValueError):
                    uid = 0
                if uid:
                    raw["player_id"] = self._ensure_discord_player_data(base, uid, required_yaml=False)
        return base

    @staticmethod
    def discord_player_id(user_id: int) -> str:
        return f"discord:{int(user_id)}"

    def _ensure_discord_player_data(
        self,
        data: dict[str, Any],
        user_id: int,
        *,
        name: str | None = None,
        required_yaml: bool = False,
    ) -> str:
        uid = int(user_id)
        player_id = self.discord_player_id(uid)
        players = data.setdefault("players", {})
        raw = players.get(player_id)
        if not isinstance(raw, dict):
            raw = {
                "id": player_id,
                "name": (name or f"Discord {uid}").strip(),
                "discord_user_id": uid,
                "required_yaml": bool(required_yaml),
                "created_at": time.time(),
            }
            players[player_id] = raw
        else:
            raw["id"] = player_id
            raw["discord_user_id"] = uid
            if name and name.strip():
                raw["name"] = name.strip()
            elif not raw.get("name"):
                raw["name"] = f"Discord {uid}"
            if required_yaml:
                raw["required_yaml"] = True
            else:
                raw.setdefault("required_yaml", False)
        return player_id

    def players(self, key: str) -> list[dict[str, Any]]:
        data = self.load(key)
        result: list[dict[str, Any]] = []
        for player_id, raw in data["players"].items():
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            item["id"] = str(item.get("id") or player_id)
            try:
                item["discord_user_id"] = int(item["discord_user_id"]) if item.get("discord_user_id") is not None else None
            except (TypeError, ValueError):
                item["discord_user_id"] = None
            item["name"] = str(item.get("name") or "Jugador")
            item["required_yaml"] = bool(item.get("required_yaml", False))
            result.append(item)
        return sorted(result, key=lambda p: (0 if p.get("discord_user_id") else 1, str(p.get("name", "")).casefold()))

    def player(self, key: str, player_id: str) -> dict[str, Any] | None:
        wanted = str(player_id)
        for player in self.players(key):
            if player["id"] == wanted:
                return player
        return None

    def ensure_discord_player(
        self,
        key: str,
        user_id: int,
        *,
        name: str | None = None,
        required_yaml: bool = False,
    ) -> str:
        data = self.load(key)
        player_id = self._ensure_discord_player_data(data, user_id, name=name, required_yaml=required_yaml)
        self.save(key, data)
        return player_id

    def add_player(
        self,
        key: str,
        *,
        name: str,
        discord_user_id: int | None = None,
        required_yaml: bool = True,
    ) -> str:
        clean = str(name).strip()
        if not clean:
            raise StateError("Escribe un nombre para el jugador.")
        if len(clean) > 80:
            raise StateError("El nombre del jugador es demasiado largo.")
        data = self.load(key)
        if discord_user_id is not None:
            player_id = self._ensure_discord_player_data(
                data,
                int(discord_user_id),
                name=clean,
                required_yaml=required_yaml,
            )
        else:
            player_id = f"guest:{uuid.uuid4().hex[:12]}"
            data["players"][player_id] = {
                "id": player_id,
                "name": clean,
                "discord_user_id": None,
                "required_yaml": bool(required_yaml),
                "created_at": time.time(),
            }
        self.save(key, data)
        return player_id

    def link_player_discord(self, key: str, player_id: str, user_id: int, *, name: str | None = None) -> str:
        data = self.load(key)
        raw = data["players"].get(str(player_id))
        if not isinstance(raw, dict):
            raise StateError("No encuentro ese jugador de Farol.")
        uid = int(user_id)
        for other_id, other in data["players"].items():
            if other_id == str(player_id) or not isinstance(other, dict):
                continue
            try:
                other_uid = int(other.get("discord_user_id"))
            except (TypeError, ValueError):
                continue
            if other_uid == uid:
                raise StateError("Esa cuenta de Discord ya está vinculada a otro jugador.")
        raw["discord_user_id"] = uid
        if name and name.strip():
            raw["name"] = name.strip()
        # Keep the guest/player id stable so existing file assignments do not move.
        for slot_meta in data["slot_owners"].values():
            if isinstance(slot_meta, dict) and slot_meta.get("player_id") == str(player_id):
                slot_meta["user_id"] = uid
        self.save(key, data)
        return str(player_id)

    def set_player_required(self, key: str, player_id: str, required: bool) -> None:
        data = self.load(key)
        raw = data["players"].get(str(player_id))
        if isinstance(raw, dict):
            raw["required_yaml"] = bool(required)
            self.save(key, data)

    def remove_player(self, key: str, player_id: str) -> bool:
        data = self.load(key)
        pid = str(player_id)
        raw = data["players"].get(pid)
        if not isinstance(raw, dict):
            return False
        for bucket in ("yamls", "apworlds"):
            if any(isinstance(meta, dict) and meta.get("owner_id") == pid for meta in data[bucket].values()):
                raise StateError("Ese jugador todavía tiene archivos asignados. Reasígnalos primero.")
        data["players"].pop(pid, None)
        for skey, meta in list(data["slot_owners"].items()):
            if isinstance(meta, dict) and meta.get("player_id") == pid:
                data["slot_owners"].pop(skey, None)
        self.save(key, data)
        return True

    def save(self, key: str, data: dict[str, Any]) -> None:
        self._ensure_session_active(key)
        path = self.state_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = dict(data)
        data["schema"] = self.SCHEMA
        data["updated_at"] = time.time()
        try:
            write_object(path, data)
        except InvalidJSON as exc:
            raise StateError("La sesión guardada no se puede reemplazar. Revisa Protección en el panel; sus archivos y respaldo se conservan.") from exc
        except PermissionError as exc:
            raise StateError('No pude guardar la sesión: el archivo sigue bloqueado o la carpeta no permite escribir. '
                             'Los datos anteriores se conservan. Cuando se libere el bloqueo, pulsa Revisar archivos para volver a intentarlo.') from exc
        # Invalida la caché: la siguiente lectura re-normaliza desde el archivo recién escrito.
        self._cache.pop(key, None)

    def create_event(
        self,
        key: str,
        *,
        creator_user_id: int,
        name: str,
        start_unix: int,
        timezone: str,
        duration_minutes: int,
        capacity: int | None,
        parent_channel_id: int,
        event_message_id: int | None = None,
    ) -> dict[str, Any]:
        data = self.load(key)
        if data.get("event"):
            raise StateError("Este hilo ya tiene una partida configurada.")
        event = {
            "creator_user_id": int(creator_user_id),
            "name": str(name).strip(),
            "start_unix": int(start_unix),
            "timezone": str(timezone),
            "duration_minutes": int(duration_minutes),
            "capacity": int(capacity) if capacity is not None else None,
            "participants": [int(creator_user_id)],
            "parent_channel_id": int(parent_channel_id),
            "event_message_id": int(event_message_id) if event_message_id else None,
        }
        data["event"] = event
        self._ensure_discord_player_data(data, int(creator_user_id), required_yaml=True)
        data["closed"] = False
        self.save(key, data)
        return event

    def event(self, key: str) -> dict[str, Any] | None:
        raw = self.load(key).get("event")
        return dict(raw) if isinstance(raw, dict) else None

    def set_event_message_id(self, key: str, message_id: int | None) -> None:
        data = self.load(key)
        event = data.get("event")
        if not isinstance(event, dict):
            raise StateError("La sesión no tiene evento.")
        event["event_message_id"] = int(message_id) if message_id else None
        self.save(key, data)

    async def add_participant(self, key: str, user_id: int) -> bool:
        async with self.lock(key):
            data = self.load(key)
            event = data.get("event")
            if not isinstance(event, dict):
                raise StateError("La sesión no tiene evento.")
            participants = [int(x) for x in event.get("participants", [])]
            if user_id in participants:
                return False
            capacity = event.get("capacity")
            if capacity is not None and len(participants) >= int(capacity):
                raise StateError("La partida ya alcanzó el máximo de participantes.")
            participants.append(int(user_id))
            event["participants"] = participants
            self._ensure_discord_player_data(data, int(user_id), required_yaml=True)
            self.save(key, data)
            return True

    async def remove_participant(self, key: str, user_id: int) -> bool:
        async with self.lock(key):
            data = self.load(key)
            event = data.get("event")
            if not isinstance(event, dict):
                raise StateError("La sesión no tiene evento.")
            creator = int(event.get("creator_user_id", 0) or 0)
            if int(user_id) == creator:
                raise StateError("El organizador no puede salirse de su propia partida.")
            participants = [int(x) for x in event.get("participants", [])]
            if user_id not in participants:
                return False
            event["participants"] = [x for x in participants if x != user_id]
            player_id = self.discord_player_id(int(user_id))
            raw_player = data.get("players", {}).get(player_id)
            if isinstance(raw_player, dict):
                raw_player["required_yaml"] = False
            self.save(key, data)
            return True

    def room_settings(self, key: str) -> dict[str, Any]:
        return dict(self.load(key)["room_settings"])

    def set_room_settings(self, key: str, updates: dict[str, Any]) -> dict[str, Any]:
        data = self.load(key)
        current = dict(data["room_settings"])
        for name in DEFAULT_ROOM_SETTINGS:
            if name in updates:
                current[name] = updates[name]
        data["room_settings"] = current
        self.save(key, data)
        return current

    def ui(self, key: str) -> dict[str, Any]:
        return dict(self.load(key)["ui"])

    def set_ui(self, key: str, **updates: Any) -> dict[str, Any]:
        data = self.load(key)
        ui = dict(data["ui"])
        for k, v in updates.items():
            if v is None:
                ui.pop(k, None)
            else:
                ui[k] = v
        data["ui"] = ui
        self.save(key, data)
        return ui

    def _record(self, kind: str, filename: str, raw: dict[str, Any]) -> InputRecord:
        def opt_int(name: str) -> int | None:
            try:
                value = raw.get(name)
                return int(value) if value is not None else None
            except (TypeError, ValueError):
                return None
        return InputRecord(
            kind=kind,
            filename=filename,
            original_name=str(raw.get("original_name") or filename),
            uploader_id=opt_int("uploader_id"),
            owner_id=(
                (str(raw.get("owner_id")).strip() if raw.get("owner_id") else None)
                if "owner_id" in raw
                else (self.discord_player_id(opt_int("uploader_id")) if opt_int("uploader_id") is not None else None)
            ),
            source_message_id=opt_int("source_message_id"),
            source_attachment_id=opt_int("source_attachment_id"),
            slots=tuple(str(x) for x in raw.get("slots", []) if str(x).strip()),
            games=tuple(str(x) for x in raw.get("games", []) if str(x).strip()),
            game=str(raw.get("game")) if raw.get("game") else None,
            world_version=str(raw.get("world_version")) if raw.get("world_version") else None,
            package_root=str(raw.get("package_root")) if raw.get("package_root") else None,
            sha256=str(raw.get("sha256")) if raw.get("sha256") else None,
        )

    def yaml_records(self, key: str) -> list[InputRecord]:
        raw = self.load(key)["yamls"]
        return [self._record("yaml", fn, meta) for fn, meta in sorted(raw.items(), key=lambda kv: kv[0].casefold()) if isinstance(meta, dict)]

    def apworld_records(self, key: str) -> list[InputRecord]:
        raw = self.load(key)["apworlds"]
        return [self._record("apworld", fn, meta) for fn, meta in sorted(raw.items(), key=lambda kv: kv[0].casefold()) if isinstance(meta, dict)]

    async def refresh_apworld_metadata(self, key: str) -> int:
        """Fill missing game labels once from preserved files; keep all inputs/rooms."""
        from apworld_metadata import METADATA_VERSION, saved_game
        async with self.lock(key):
            if self.is_deleted(key) or key in self._frozen_inputs or not self.exists(key):
                return 0
            room_path = self.session_dir(key) / 'hosted-room.json'
            data = self.load(key)
            if data.get('closed') or room_path.exists():
                return 0
            results = []
            for filename, meta in data['apworlds'].items():
                if (not isinstance(meta, dict) or meta.get('game')
                        or (isinstance(meta.get('game_metadata_version'), int)
                            and meta['game_metadata_version'] >= METADATA_VERSION)):
                    continue
                if (not filename or filename in {'.', '..'}
                        or any(char in filename for char in '/\\:\0')):
                    continue
                path = self.session_dir(key) / 'APWorlds' / filename
                result = await asyncio.to_thread(saved_game, path,
                    package_root=meta.get('package_root') if isinstance(meta.get('package_root'), str) else None,
                    expected_sha256=meta.get('sha256') if isinstance(meta.get('sha256'), str) else None,
                    max_bytes=getattr(self.config, 'max_apworld_import_bytes', 512 * 1024 * 1024))
                if result is not None:
                    results.append((filename, meta.get('sha256'), path, result))
            if self.is_deleted(key) or key in self._frozen_inputs or room_path.exists():
                return 0
            # UI changes may have been saved while the disk reads yielded.
            latest = self.load(key)
            if latest.get('closed'):
                return 0
            changed = False
            identified = 0
            for filename, expected, path, result in results:
                meta = latest['apworlds'].get(filename)
                try:
                    unchanged = self._stamp(path) == result.stamp
                except OSError:
                    unchanged = False
                if not unchanged or not isinstance(meta, dict) or meta.get('sha256') != expected or meta.get('game'):
                    continue
                meta['game_metadata_version'] = METADATA_VERSION
                if result.game:
                    meta['game'] = result.game
                    identified += 1
                changed = True
            if changed:
                self.save(key, latest)
            return identified

    def yaml_path(self, key: str, filename: str) -> Path:
        return self.players_dir(key) / filename

    def apworld_path(self, key: str, filename: str) -> Path:
        return self.apworlds_dir(key) / filename

    def _unique_filename(self, directory: Path, filename: str, content: bytes,
                         registered_names: set[str] | None = None) -> str:
        stem, suffix = Path(filename).stem, Path(filename).suffix
        short = hashlib.sha256(content).hexdigest()[:8]
        candidate_name = filename
        counter = 0
        while True:
            candidate = directory / candidate_name
            if not candidate.exists() and not candidate.is_symlink():
                return candidate_name
            identical = False
            try:
                if not candidate.is_symlink() and not candidate.is_junction() and candidate.stat().st_size == len(content):
                    with candidate.open('rb') as source:
                        identical = True
                        offset = 0
                        for chunk in iter(lambda: source.read(1024 * 1024), b''):
                            if chunk != content[offset:offset + len(chunk)]:
                                identical = False
                                break
                            offset += len(chunk)
                        identical = identical and offset == len(content)
            except OSError:
                identical = False
            if identical:
                if registered_names is None or candidate_name in registered_names:
                    raise DuplicateInput(candidate_name)
                # An earlier state-save failure left this copy unregistered.
                # Reuse it, rather than report a duplicate that has no record.
                return candidate_name
            extra = '' if counter == 0 else f'-{counter}'
            candidate_name = f"{stem[:90]}-{short}{extra}{suffix}"
            counter += 1

    @staticmethod
    def _write_atomic(path: Path, content: bytes) -> None:
        """Escribe en un temporal y reemplaza: un corte a mitad de escritura no deja un archivo truncado."""
        atomic_bytes(path, content)

    async def add_yaml(
        self,
        key: str,
        *,
        filename: str,
        original_name: str,
        content: bytes,
        uploader_id: int | None,
        source_message_id: int | None,
        source_attachment_id: int | None,
        slots: list[str],
        games: list[str],
        document_count: int,
        assign_to_uploader: bool = True,
    ) -> str:
        async with self.lock(key):
            self._ensure_inputs_mutable(key)
            data = self.load(key)
            self._ensure_session_active(key)
            if (self._positive_id(source_attachment_id) in self._suppressed_attachment_ids(data)
                    or self._positive_id(source_message_id) in self._suppressed_message_ids(data)):
                raise StateError("Este adjunto fue retirado de la sesión. Vuelve a subirlo en otro mensaje si quieres añadirlo.")
            current_docs = sum(int(m.get("document_count", 1)) for m in data["yamls"].values() if isinstance(m, dict))
            if current_docs + int(document_count) > self.config.max_players:
                raise StateError(f"La sesión superaría el máximo de {self.config.max_players} slots YAML.")
            players_dir = self.players_dir(key)
            filename = await asyncio.to_thread(self._unique_filename, players_dir, filename, content, set(data['yamls']))
            await asyncio.to_thread(self._write_atomic, players_dir / filename, content)
            # Synchronous UI/participant updates can run while disk copying
            # yields. Merge this input into the current state, not the old copy.
            data = self.load(key)
            owner_id = None
            if uploader_id is not None:
                owner_id = self._ensure_discord_player_data(data, int(uploader_id), required_yaml=False)
            if not assign_to_uploader:
                owner_id = None
            data["yamls"][filename] = {
                "original_name": original_name,
                "uploader_id": uploader_id,
                "owner_id": owner_id,
                "source_message_id": source_message_id,
                "source_attachment_id": source_attachment_id,
                "slots": slots,
                "games": games,
                "document_count": int(document_count),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            self._rebuild_slot_owners(data)
            self._invalidate_generation_data(data)
            self.save(key, data)
            return filename

    async def add_apworld(
        self,
        key: str,
        *,
        filename: str,
        original_name: str,
        content: bytes,
        uploader_id: int | None,
        source_message_id: int | None,
        source_attachment_id: int | None,
        game: str | None,
        world_version: str | None,
        package_root: str | None,
        sha256: str,
        assign_to_uploader: bool = True,
    ) -> str:
        async with self.lock(key):
            self._ensure_inputs_mutable(key)
            data = self.load(key)
            self._ensure_session_active(key)
            if (self._positive_id(source_attachment_id) in self._suppressed_attachment_ids(data)
                    or self._positive_id(source_message_id) in self._suppressed_message_ids(data)):
                raise StateError("Este adjunto fue retirado de la sesión. Vuelve a subirlo en otro mensaje si quieres añadirlo.")
            if len(data["apworlds"]) >= self.config.max_apworlds:
                raise StateError(f"La sesión ya alcanzó el máximo de {self.config.max_apworlds} APWorlds.")
            for existing_name, meta in data["apworlds"].items():
                if isinstance(meta, dict) and meta.get("sha256") == sha256:
                    raise DuplicateInput(existing_name)
            apworlds_dir = self.apworlds_dir(key)
            filename = await asyncio.to_thread(self._unique_filename, apworlds_dir, filename, content, set(data['apworlds']))
            await asyncio.to_thread(self._write_atomic, apworlds_dir / filename, content)
            data = self.load(key)
            owner_id = None
            if uploader_id is not None:
                owner_id = self._ensure_discord_player_data(data, int(uploader_id), required_yaml=False)
            if not assign_to_uploader:
                owner_id = None
            data["apworlds"][filename] = {
                "original_name": original_name,
                "uploader_id": uploader_id,
                "owner_id": owner_id,
                "source_message_id": source_message_id,
                "source_attachment_id": source_attachment_id,
                "game": game,
                "world_version": world_version,
                "package_root": package_root,
                "sha256": sha256,
            }
            self._invalidate_generation_data(data)
            self.save(key, data)
            return filename

    def _rebuild_slot_owners(self, data: dict[str, Any]) -> None:
        owners: dict[str, Any] = {}
        players = data.get("players", {})
        for meta in data.get("yamls", {}).values():
            if not isinstance(meta, dict):
                continue
            owner_id = str(meta.get("owner_id") or "").strip() or None
            user_id = None
            if owner_id and isinstance(players.get(owner_id), dict):
                try:
                    user_id = int(players[owner_id].get("discord_user_id")) if players[owner_id].get("discord_user_id") is not None else None
                except (TypeError, ValueError):
                    user_id = None
            for slot in meta.get("slots", []):
                slot = str(slot).strip()
                if not slot:
                    continue
                owners[slot.casefold()] = {
                    "slot": slot,
                    "player_id": owner_id,
                    "user_id": user_id,
                }
        data["slot_owners"] = owners

    def input_owner_id(self, key: str, kind: str, filename: str) -> str | None:
        bucket = "yamls" if kind == "yaml" else "apworlds"
        raw = self.load(key)[bucket].get(filename)
        if not isinstance(raw, dict):
            return None
        owner = str(raw.get("owner_id") or "").strip()
        if owner:
            return owner
        try:
            uid = int(raw.get("uploader_id"))
        except (TypeError, ValueError):
            return None
        return self.discord_player_id(uid)

    def assign_input_owner(self, key: str, kind: str, filename: str, player_id: str | None) -> str | None:
        self._ensure_inputs_mutable(key)
        bucket = "yamls" if kind == "yaml" else "apworlds"
        data = self.load(key)
        meta = data[bucket].get(filename)
        if not isinstance(meta, dict):
            raise StateError(f"No encuentro `{filename}`.")
        normalized = str(player_id).strip() if player_id else None
        if normalized and not isinstance(data["players"].get(normalized), dict):
            raise StateError("No encuentro ese jugador de Farol.")
        meta["owner_id"] = normalized
        if kind == "yaml":
            self._rebuild_slot_owners(data)
        self._invalidate_generation_data(data)
        self.save(key, data)
        return normalized

    def _invalidate_generation_data(self, data: dict[str, Any]) -> None:
        data["generation"] = {}
        data["completion"] = {}
        data["ui"].pop("final_message_id", None)
        data["ui"].pop("room_controls_version", None)

    def invalidate_outputs(self, key: str) -> None:
        data = self.load(key)
        self._invalidate_generation_data(data)
        self.save(key, data)
        out = self.session_dir(key) / "output"
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        try:
            self.hint_catalog_path(key).unlink()
        except FileNotFoundError:
            pass

    @staticmethod
    def _positive_id(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            result = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return result if result > 0 else None

    @classmethod
    def _suppressed_attachment_ids(cls, data: dict[str, Any]) -> set[int]:
        values = data.get("ui", {}).get("removed_attachment_ids", [])
        if not isinstance(values, list):
            return set()
        return {parsed for value in values if (parsed := cls._positive_id(value)) is not None}

    def suppressed_attachment_ids(self, key: str) -> set[int]:
        """Attachments explicitly removed from this session must not return via history."""
        return self._suppressed_attachment_ids(self.load(key))

    @classmethod
    def _suppressed_message_ids(cls, data: dict[str, Any]) -> set[int]:
        values = data.get("ui", {}).get("removed_message_ids", [])
        if not isinstance(values, list):
            return set()
        return {parsed for value in values if (parsed := cls._positive_id(value)) is not None}

    def suppressed_message_ids(self, key: str) -> set[int]:
        """Deleted source messages also cover attachments still downloading at deletion."""
        return self._suppressed_message_ids(self.load(key))

    async def remember_deleted_messages(self, key: str, message_ids: set[int]) -> None:
        """Serialize tombstones with ingestion before removing a Discord message's files."""
        parsed_ids = {self._positive_id(value) for value in message_ids}
        if None in parsed_ids:
            raise StateError("El identificador del mensaje eliminado no es válido.")
        async with self.lock(key):
            if not self._removal_session_exists(key):
                return
            data = self.load(key)
            previous = self._suppressed_message_ids(data)
            suppressed = previous | parsed_ids
            if len(suppressed) > self.MAX_REMOVED_ATTACHMENT_IDS:
                raise StateError("Esta sesión tiene demasiados mensajes retirados; crea otra sesión antes de quitar más archivos.")
            if suppressed != previous:
                data["ui"]["removed_message_ids"] = sorted(suppressed)
                self.save(key, data)

    def _removal_session_exists(self, key: str) -> bool:
        if not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key) is None:
            raise StateError("La clave de la sesión no es válida para quitar archivos.")
        self._ensure_session_active(key)
        for path in (self.config.data_dir, self.sessions_dir, self.session_dir(key),
                     self.state_path(key), self.state_path(key).with_suffix(".tmp")):
            if path.is_symlink() or path.is_junction():
                raise StateError("No se pueden quitar archivos de una sesión que contiene enlaces.")
        return self.state_path(key).is_file()

    def _input_removal_path(self, key: str, kind: str, filename: str) -> Path:
        if kind not in {"yaml", "apworld"}:
            raise StateError("El tipo de archivo debe ser YAML o APWorld.")
        if (not isinstance(filename, str) or not filename or filename in {".", ".."}
                or any(char in filename for char in ("/", "\\", ":", "\x00"))):
            raise StateError("El nombre del archivo no es válido para quitarlo.")
        directory = self.session_dir(key) / ("Players" if kind == "yaml" else "APWorlds")
        candidate = directory / filename
        if (directory.is_symlink() or directory.is_junction()
                or candidate.is_symlink() or candidate.is_junction()):
            raise StateError("No se puede quitar un archivo cuya ruta sea un enlace.")
        if directory.exists() and not directory.is_dir():
            raise StateError("La carpeta de archivos de la sesión no es válida.")
        if candidate.exists() and not candidate.is_file():
            raise StateError("La ruta del archivo guardado no es un archivo normal.")
        if candidate.parent.resolve() != directory.resolve():
            raise StateError("El archivo está fuera de la carpeta de la sesión.")
        return candidate

    def _forget_input_feedback(self, data: dict[str, Any], kind: str, filename: str, meta: Any) -> None:
        ui = data["ui"]
        suppressed = self._suppressed_attachment_ids(data)
        affected_messages: set[int] = set()
        if isinstance(meta, dict):
            if (attachment_id := self._positive_id(meta.get("source_attachment_id"))) is not None:
                suppressed.add(attachment_id)
            if (message_id := self._positive_id(meta.get("source_message_id"))) is not None:
                affected_messages.add(message_id)
        aliases = ui.get("attachment_check_aliases", {})
        if isinstance(aliases, dict):
            aliases = dict(aliases)
            for attachment_id, alias in list(aliases.items()):
                if (isinstance(alias, dict) and alias.get("kind") == kind
                        and alias.get("filename") == filename):
                    if (parsed := self._positive_id(attachment_id)) is not None:
                        suppressed.add(parsed)
                    if (parsed := self._positive_id(alias.get("message_id"))) is not None:
                        affected_messages.add(parsed)
                    aliases.pop(attachment_id, None)
            ui["attachment_check_aliases"] = aliases
        # Never drop old tombstones to make room: doing so could silently restore
        # a removed input during the next history scan. This covers many years of
        # normal sessions; an exhausted session reports an error before deletion.
        if len(suppressed) > self.MAX_REMOVED_ATTACHMENT_IDS:
            raise StateError("Esta sesión tiene demasiados adjuntos retirados; crea otra sesión antes de quitar más archivos.")
        if suppressed:
            ui["removed_attachment_ids"] = sorted(suppressed)
        active_messages = {
            parsed
            for bucket in ("yamls", "apworlds")
            for record in data[bucket].values()
            if isinstance(record, dict)
            if (parsed := self._positive_id(record.get("source_message_id"))) is not None
        }
        if isinstance(aliases, dict):
            active_messages.update(
                parsed for alias in aliases.values() if isinstance(alias, dict)
                if (parsed := self._positive_id(alias.get("message_id"))) is not None
            )
        retries = ui.get("attachment_check_retry_message_ids")
        if isinstance(retries, list):
            ui["attachment_check_retry_message_ids"] = [
                value for value in retries
                if self._positive_id(value) not in affected_messages - active_messages
            ]

    def _remove_input_records(self, key: str, data: dict[str, Any], selected: list[tuple[str, str]]) -> tuple[int, int]:
        """Called with the session lock held; commit each successful unlink.

        Preflight every path and the complete tombstone set first. If Windows
        locks a later file, earlier removals stay recorded and a retry can finish
        the rest, without reporting the failed file as removed.
        """
        paths = {(kind, filename): self._input_removal_path(key, kind, filename)
                 for kind, filename in selected}
        preview = copy.deepcopy(data)
        for kind, filename in selected:
            bucket = "yamls" if kind == "yaml" else "apworlds"
            meta = preview[bucket].pop(filename, None)
            self._forget_input_feedback(preview, kind, filename, meta)
        removed_y = removed_a = 0
        for kind, filename in selected:
            bucket = "yamls" if kind == "yaml" else "apworlds"
            candidate = paths[kind, filename]
            next_data = copy.deepcopy(data)
            meta = next_data[bucket].pop(filename, None)
            self._forget_input_feedback(next_data, kind, filename, meta)
            if kind == "yaml":
                self._rebuild_slot_owners(next_data)
            self._invalidate_generation_data(next_data)
            # A same-directory rename is cheap even for very large APWorlds.
            # Keep the bytes recoverable until the new state is safely written.
            staged = candidate.with_name(f".darwin-remove-{uuid.uuid4().hex}.tmp")
            moved = committed = False
            try:
                if candidate.exists():
                    if staged.exists() or staged.is_symlink() or staged.is_junction():
                        raise OSError("El archivo temporal de retirada ya existe.")
                    candidate.replace(staged)
                    moved = True
                self.save(key, next_data)
                committed = True
                if moved:
                    staged.unlink()
            except (OSError, ValueError, StateError) as exc:
                try:
                    if moved:
                        if candidate.exists() or candidate.is_symlink() or candidate.is_junction():
                            raise OSError("No se puede restaurar sobre otro archivo.")
                        staged.replace(candidate)
                    if committed:
                        self.save(key, data)
                except (OSError, ValueError, StateError) as rollback_error:
                    raise StateError(
                        f"No pude completar ni revertir la retirada de `{filename}`. "
                        "Los archivos se han conservado; revisa los permisos de la carpeta y vuelve a intentarlo."
                    ) from rollback_error
                raise StateError(f"No pude quitar `{filename}` por un error de disco o porque está bloqueado. Actualiza la lista y vuelve a intentarlo.") from exc
            data = next_data
            if kind == "yaml":
                removed_y += 1
            else:
                removed_a += 1
        return removed_y, removed_a

    async def remove_input(self, key: str, kind: str, filename: str, *, requester_id: int | None = None, organizer: bool = False, expected_sha256: str | None = None) -> bool:
        if kind not in {"yaml", "apworld"}:
            raise StateError("El tipo de archivo debe ser YAML o APWorld.")
        async with self.lock(key):
            self._ensure_inputs_mutable(key)
            if not self._removal_session_exists(key):
                return False
            self._input_removal_path(key, kind, filename)
            bucket = "yamls" if kind == "yaml" else "apworlds"
            data = self.load(key)
            meta = data[bucket].get(filename)
            if not isinstance(meta, dict):
                return False
            if expected_sha256 is not None and meta.get("sha256") != expected_sha256:
                raise StateError("El archivo cambió desde que lo seleccionaste. Actualiza la lista y vuelve a intentarlo.")
            uploader = meta.get("uploader_id")
            logical_owner_uid = None
            logical_owner_id = str(meta.get("owner_id") or "").strip()
            if logical_owner_id:
                player = data.get("players", {}).get(logical_owner_id)
                if isinstance(player, dict):
                    logical_owner_uid = self._positive_id(player.get("discord_user_id"))
            if not organizer and requester_id is not None:
                allowed_ids = {value for value in (self._positive_id(uploader), logical_owner_uid)
                               if value is not None}
                if int(requester_id) not in allowed_ids:
                    raise StateError("Solo quien subió el archivo, su propietario asignado o el organizador puede quitarlo.")
            self._remove_input_records(key, data, [(kind, filename)])
            return True

    async def clear_inputs(self, key: str, *, requester_id: int, organizer: bool) -> tuple[int, int]:
        async with self.lock(key):
            self._ensure_inputs_mutable(key)
            if not self._removal_session_exists(key):
                return 0, 0
            data = self.load(key)
            selected = [
                (kind, filename)
                for bucket, kind in (("yamls", "yaml"), ("apworlds", "apworld"))
                for filename, meta in data[bucket].items()
                if organizer or (isinstance(meta, dict) and self._record_belongs_to_user(data, meta, requester_id))
            ]
            return self._remove_input_records(key, data, selected)

    async def remove_by_message(self, key: str, message_id: int, keep_attachment_ids: set[int] | None = None) -> tuple[int, int]:
        async with self.lock(key):
            self._ensure_inputs_mutable(key)
            if not self._removal_session_exists(key):
                return 0, 0
            data = self.load(key)
            selected = []
            for bucket, kind in (("yamls", "yaml"), ("apworlds", "apworld")):
                for filename, meta in data[bucket].items():
                    if not isinstance(meta, dict):
                        continue
                    if self._positive_id(meta.get("source_message_id")) != int(message_id):
                        continue
                    if keep_attachment_ids is not None and self._positive_id(meta.get("source_attachment_id")) in keep_attachment_ids:
                        continue
                    selected.append((kind, filename))
            return self._remove_input_records(key, data, selected)

    def _record_belongs_to_user(self, data: dict[str, Any], meta: dict[str, Any], user_id: int) -> bool:
        uid = int(user_id)
        owner_id = str(meta.get("owner_id") or "").strip()
        if owner_id:
            player = data.get("players", {}).get(owner_id)
            if isinstance(player, dict):
                try:
                    if player.get("discord_user_id") is not None and int(player.get("discord_user_id")) == uid:
                        return True
                except (TypeError, ValueError):
                    pass
        # Unassigned inputs may still be cleared by their original uploader.
        if not owner_id:
            try:
                return meta.get("uploader_id") is not None and int(meta.get("uploader_id")) == uid
            except (TypeError, ValueError):
                return False
        return False

    def source_attachment_ids(self, key: str) -> set[int]:
        """Attachment IDs already copied into Farol's local session storage."""
        result: set[int] = set()
        data = self.load(key)
        for bucket in ("yamls", "apworlds"):
            for meta in data[bucket].values():
                if not isinstance(meta, dict):
                    continue
                try:
                    aid = int(meta.get("source_attachment_id"))
                except (TypeError, ValueError):
                    continue
                result.add(aid)
        return result

    def linked_messages(self, key: str) -> dict[int, set[int]]:
        result: dict[int, set[int]] = {}
        data = self.load(key)
        for bucket in ("yamls", "apworlds"):
            for meta in data[bucket].values():
                if not isinstance(meta, dict):
                    continue
                try:
                    mid = int(meta.get("source_message_id"))
                    aid = int(meta.get("source_attachment_id"))
                except (TypeError, ValueError):
                    continue
                result.setdefault(mid, set()).add(aid)
        return result

    def slot_names(self, key: str) -> list[str]:
        names: list[str] = []
        for rec in self.yaml_records(key):
            names.extend(rec.slots)
        return list(dict.fromkeys(names))

    def player_games(self, key: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for rec in self.yaml_records(key):
            for i, slot in enumerate(rec.slots):
                if rec.games:
                    result[slot] = rec.games[min(i, len(rec.games) - 1)]
        return result

    def owner_for_slot(self, key: str, slot: str) -> int | None:
        raw = self.load(key)["slot_owners"].get(slot.casefold())
        if isinstance(raw, dict):
            try: return int(raw.get("user_id"))
            except (TypeError, ValueError): return None
        return None

    def player_for_slot(self, key: str, slot: str) -> dict[str, Any] | None:
        data = self.load(key)
        raw = data["slot_owners"].get(slot.casefold())
        if not isinstance(raw, dict):
            return None
        player_id = str(raw.get("player_id") or "").strip()
        if player_id:
            player = data.get("players", {}).get(player_id)
            if isinstance(player, dict):
                out = dict(player)
                out["id"] = player_id
                return out
        try:
            uid = int(raw.get("user_id"))
        except (TypeError, ValueError):
            return None
        return {
            "id": self.discord_player_id(uid),
            "name": f"Discord {uid}",
            "discord_user_id": uid,
            "required_yaml": False,
        }

    def slots_for_owner(self, key: str, user_id: int) -> list[str]:
        data = self.load(key)["slot_owners"]
        result: list[str] = []
        for meta in data.values():
            if not isinstance(meta, dict): continue
            try: uid = int(meta.get("user_id"))
            except (TypeError, ValueError): continue
            if uid == int(user_id):
                result.append(str(meta.get("slot")))
        return sorted(set(result), key=str.casefold)

    def link_slot(self, key: str, slot: str, user_id: int) -> str:
        matches = [s for s in self.slot_names(key) if s.casefold() == slot.strip().casefold()]
        if not matches:
            raise StateError(f"No encuentro el slot `{slot}`.")
        real = matches[0]
        data = self.load(key)
        player_id = self._ensure_discord_player_data(data, int(user_id), required_yaml=False)
        data["slot_owners"][real.casefold()] = {"slot": real, "player_id": player_id, "user_id": int(user_id)}
        self.save(key, data)
        return real

    def set_generation(self, key: str, *, archive: Path, seed_name: str | None = None) -> None:
        data = self.load(key)
        data["generation"] = {
            "archive": str(archive.resolve()),
            "seed_name": seed_name,
            "created_at": time.time(),
        }
        self.save(key, data)

    def generated_archive(self, key: str) -> Path | None:
        if (not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key) is None
                or self.is_deleted(key)):
            return None

        def linked(path: Path) -> bool:
            return any(part.is_symlink() or part.is_junction() for part in (path, *path.parents))

        # Reading an archive must not follow a redirected session or create an
        # output directory. This resolver is also used by autocomplete.
        session = self.session_dir(key)
        try:
            if linked(self.state_path(key)):
                return None
        except OSError:
            return None
        raw = self.load(key)["generation"].get("archive")
        if not isinstance(raw, str) or not raw or "\0" in raw:
            return None
        saved = PureWindowsPath(raw) if "\\" in raw else PurePosixPath(raw)
        if ".." in saved.parts:
            return None
        original = Path(raw)
        try:
            if linked(original):
                return None
            if original.exists():
                # Preserve existing ordinary absolute paths used by older
                # installations, including an intentionally external output.
                return original if original.is_file() else None
            name = saved.name
            if (not name or name in {".", ".."} or ":" in name
                    or any(separator in name for separator in ("/", "\\"))
                    or Path(name).suffix.casefold() != ".zip"):
                return None
            output = session / "output"
            candidate = output / name
            if linked(candidate) or candidate.parent.resolve() != output.resolve():
                return None
            # A folder move can invalidate the saved absolute path. Only the
            # same filename in this session is eligible; never guess the newest
            # ZIP or search other sessions/imports for a replacement seed.
            return candidate if candidate.is_file() else None
        except OSError:
            return None

    def joke_state(self, key: str) -> dict[str, Any]:
        return dict(self.load(key)["joke_event"])

    def set_joke_state(self, key: str, **updates: Any) -> dict[str, Any]:
        data = self.load(key)
        state = dict(data["joke_event"])
        state.update(updates)
        data["joke_event"] = state
        self.save(key, data)
        return state

    def completion_state(self, key: str) -> dict[str, Any]:
        return dict(self.load(key)["completion"])

    def set_completion_state(self, key: str, **updates: Any) -> dict[str, Any]:
        data = self.load(key)
        state = dict(data["completion"])
        state.update(updates)
        data["completion"] = state
        self.save(key, data)
        return state

    def close(self, key: str) -> None:
        data = self.load(key)
        data["closed"] = True
        self.save(key, data)

    async def reset_to_preparation(self, key: str) -> None:
        """Discard one generation while preserving all inputs and their ownership.

        The bot must stop room/hint tasks and block new work before calling.
        Keep the session lock until filesystem work finishes, even on shutdown.
        """
        if not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key) is None:
            raise StateError("La clave de la sesión no es válida.")
        async with self.lock(key):
            self._ensure_session_active(key)
            if not self.exists(key):
                raise StateError("La sesión ya no existe.")
            self.load(key)  # Reject unreadable state before removing anything.
            cleanup = asyncio.create_task(asyncio.to_thread(self._remove_generation_files, key))
            cancelled = None
            while True:
                try:
                    await asyncio.shield(cleanup)
                    break
                except asyncio.CancelledError as exc:
                    if cleanup.cancelled():
                        raise
                    cancelled = exc
            data = self.load(key)
            data["generation"] = {}
            data["completion"] = {}
            data["joke_event"] = {}
            data["closed"] = False
            for name in (
                "final_message_id", "room_controls_version", "tracker_url",
                "ready_room_url", "ready_message_id", "pending_ready_room_url",
                "starting_room_url", "starting_message_id", "pending_room_settings_url",
            ):
                data["ui"].pop(name, None)
            self.save(key, data)
            if cancelled is not None:
                raise cancelled

    def _remove_generation_files(self, key: str) -> None:
        session = self.session_dir(key)
        # Never follow a redirected root/state, and never use a saved absolute
        # archive path as a deletion target. Older installs may refer outside it.
        for path in (self.sessions_dir, session, self.state_path(key)):
            if path.is_symlink() or path.is_junction():
                raise StateError("No se puede reiniciar una sesión cuya ruta sea un enlace.")
        if session.parent.resolve() != self.sessions_dir.resolve() or not session.is_dir():
            raise StateError("La carpeta de la sesión no es válida.")
        targets = [session / name for name in (
            "output", "runtime", "hint_catalog.json", "generation_error.log",
            "room-log-offset.tmp", "room-log-offset.json", "hosted-room.json",
            "hosted-room.json.backup", "hosted-room.json.damaged",
        )]
        targets.extend(session.glob(".hint-catalog-*.tmp"))
        for target in targets:
            if target.is_symlink() or target.is_junction():
                raise StateError("Un resultado de la sesión es un enlace; no se borró su destino.")
        for target in targets:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)

    async def delete_session(self, key: str) -> bool:
        """Remove one session's local files, without touching shared data.

        Callers must first stop that session's generation/monitor tasks. Keep
        its lock after deletion so work already waiting on it remains serialized.
        """
        if not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key) is None:
            raise StateError("La clave de la sesión no es válida para eliminarla.")
        async with self.lock(key):
            was_deleted = self.is_deleted(key)
            # Block late callbacks as soon as removal starts, including while
            # rmtree runs in its worker thread and yields back to the event loop.
            self._deleted_keys.add(key)
            deletion = asyncio.create_task(asyncio.to_thread(self._delete_session_directory, key))
            cancelled = None
            try:
                while True:
                    try:
                        deleted = await asyncio.shield(deletion)
                        break
                    except asyncio.CancelledError as exc:
                        if deletion.cancelled():
                            # Shutdown cancelled the worker task too: its thread
                            # may still be deleting, so keep writes blocked.
                            raise
                        # Cancellation cannot stop rmtree's thread. Retain the
                        # session lock until it finishes, then propagate it.
                        cancelled = exc
            except asyncio.CancelledError:
                raise
            except BaseException:
                if not was_deleted:
                    self._deleted_keys.discard(key)
                raise
            self._cache.pop(key, None)
            if cancelled is not None:
                raise cancelled
            return deleted

    def _delete_session_directory(self, key: str) -> bool:
        target = self.sessions_dir / key
        # A session root must be an ordinary child directory. Reject links at
        # either root instead of risking deleting a redirected directory.
        if (self.sessions_dir.is_symlink() or self.sessions_dir.is_junction()
                or target.is_symlink() or target.is_junction()):
            raise StateError("No se puede eliminar una sesión cuya carpeta sea un enlace simbólico.")
        if target.parent.resolve() != self.sessions_dir.resolve():
            raise StateError("La carpeta de la sesión está fuera del directorio de sesiones.")
        if not target.exists():
            return False
        if not target.is_dir():
            raise StateError("La ruta de la sesión no es una carpeta.")
        try:
            # shutil.rmtree unlinks nested symlinks; it does not follow them.
            shutil.rmtree(target)
        except FileNotFoundError:
            if not target.exists():
                return False
            raise
        return True

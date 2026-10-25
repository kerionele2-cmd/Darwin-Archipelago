from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from storage import InputRecord


def game_key(value: str | None) -> str:
    if not value:
        return ""
    return "".join(ch for ch in value.casefold() if ch.isalnum())


def yaml_game_candidates(rec: InputRecord) -> tuple[str, ...]:
    out: list[str] = []
    for label in rec.games:
        for candidate in str(label).split(" / "):
            candidate = candidate.strip()
            if candidate and candidate != "…" and candidate not in out:
                out.append(candidate)
    return tuple(out)


def apworld_alias_keys(rec: InputRecord) -> set[str]:
    values = (rec.game, rec.package_root, Path(rec.filename).stem, Path(rec.original_name).stem)
    return {key for key in (game_key(value) for value in values) if key}


def apworld_label(rec: InputRecord) -> str:
    label = rec.game or rec.package_root or Path(rec.filename).stem
    if rec.world_version:
        label += f" v{rec.world_version}"
    return label


def find_apworld_for_game(game: str, apworlds: list[InputRecord]) -> InputRecord | None:
    wanted = game_key(game)
    if not wanted:
        return None
    for rec in apworlds:
        if wanted in apworld_alias_keys(rec):
            return rec
    return None


def record_owner_id(rec: InputRecord) -> str | None:
    if rec.owner_id:
        return str(rec.owner_id)
    if rec.uploader_id is not None:
        return f"discord:{int(rec.uploader_id)}"
    return None


@dataclass(frozen=True)
class GameRequirement:
    game: str
    apworld: InputRecord | None


@dataclass(frozen=True)
class PersonInputStatus:
    person_id: str
    name: str
    user_id: int | None
    is_participant: bool
    yamls: tuple[InputRecord, ...]
    owned_apworlds: tuple[InputRecord, ...]
    custom_requirements: tuple[GameRequirement, ...]
    missing_yaml: bool
    unknown_game: bool
    all_core: bool
    unpaired_owned_apworlds: tuple[str, ...]

    @property
    def missing_apworlds(self) -> tuple[str, ...]:
        return tuple(req.game for req in self.custom_requirements if req.apworld is None)

    @property
    def ready(self) -> bool:
        return not self.missing_yaml and not self.missing_apworlds and bool(self.yamls)


@dataclass(frozen=True)
class SessionInputStatus:
    people: tuple[PersonInputStatus, ...]
    anonymous_yamls: tuple[InputRecord, ...]
    anonymous_apworlds: tuple[InputRecord, ...]
    missing_messages: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return (not self.missing_messages and any(person.yamls for person in self.people)) or (
            not self.missing_messages and bool(self.anonymous_yamls)
        )


def analyze_inputs(
    *,
    event: dict,
    yamls: list[InputRecord],
    apworlds: list[InputRecord],
    builtin_game_names: set[str],
    players: list[dict[str, Any]] | None = None,
) -> SessionInputStatus:
    """Pair inputs by their Darwin player, not by the person who uploaded them.

    A file can be uploaded/forwarded by one Discord user and assigned to a different
    player, including a player with no Discord account. APWorlds remain session-wide:
    a single matching APWorld can satisfy multiple YAMLs.
    """
    builtin_keys = {game_key(name) for name in builtin_game_names if game_key(name)}
    participant_uids = [int(x) for x in event.get("participants", [])]

    people: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def put(person_id: str, *, name: str, discord_user_id: int | None, required_yaml: bool) -> None:
        pid = str(person_id)
        if pid not in people:
            order.append(pid)
            people[pid] = {
                "id": pid,
                "name": str(name or "Jugador"),
                "discord_user_id": discord_user_id,
                "required_yaml": bool(required_yaml),
            }
        else:
            if name:
                people[pid]["name"] = str(name)
            if discord_user_id is not None:
                people[pid]["discord_user_id"] = int(discord_user_id)
            if required_yaml:
                people[pid]["required_yaml"] = True

    for raw in players or []:
        if not isinstance(raw, dict):
            continue
        pid = str(raw.get("id") or "").strip()
        if not pid:
            continue
        try:
            uid = int(raw.get("discord_user_id")) if raw.get("discord_user_id") is not None else None
        except (TypeError, ValueError):
            uid = None
        put(
            pid,
            name=str(raw.get("name") or (f"Discord {uid}" if uid else "Jugador")),
            discord_user_id=uid,
            required_yaml=bool(raw.get("required_yaml", False)) or (uid in participant_uids if uid else False),
        )

    for uid in participant_uids:
        put(f"discord:{uid}", name=f"Discord {uid}", discord_user_id=uid, required_yaml=True)

    for rec in [*yamls, *apworlds]:
        owner_id = record_owner_id(rec)
        if not owner_id:
            continue
        if owner_id in people:
            continue
        uid = None
        if owner_id.startswith("discord:"):
            try:
                uid = int(owner_id.split(":", 1)[1])
            except (TypeError, ValueError):
                uid = None
        put(owner_id, name=f"Discord {uid}" if uid else "Jugador", discord_user_id=uid, required_yaml=False)

    statuses: list[PersonInputStatus] = []
    missing: list[str] = []
    for person_id in order:
        p = people[person_id]
        uid = p.get("discord_user_id")
        user_yamls = tuple(r for r in yamls if record_owner_id(r) == person_id)
        owned = tuple(r for r in apworlds if record_owner_id(r) == person_id)
        required_yaml = bool(p.get("required_yaml", False))
        missing_yaml = required_yaml and not user_yamls
        label = f"<@{uid}>" if uid is not None else str(p.get("name") or "Jugador sin Discord")
        if missing_yaml:
            missing.append(f"{label}: falta YAML")

        custom: dict[str, InputRecord | None] = {}
        unknown_game = False
        known_game_count = 0
        all_core = bool(user_yamls)
        own_game_keys: set[str] = set()
        for rec in user_yamls:
            candidates = yaml_game_candidates(rec)
            if not candidates:
                unknown_game = True
                all_core = False
                continue
            for game in candidates:
                known_game_count += 1
                key = game_key(game)
                if key:
                    own_game_keys.add(key)
                if key in builtin_keys:
                    continue
                all_core = False
                custom.setdefault(game, find_apworld_for_game(game, apworlds))

        for game, matched in custom.items():
            if matched is None:
                missing.append(f"{label}: falta APWorld para {game}")

        unpaired: list[str] = []
        if user_yamls:
            for rec in owned:
                if own_game_keys.intersection(apworld_alias_keys(rec)):
                    continue
                ap_label = rec.game or rec.package_root or Path(rec.filename).stem
                if ap_label not in unpaired:
                    unpaired.append(ap_label)

        statuses.append(
            PersonInputStatus(
                person_id=person_id,
                name=str(p.get("name") or "Jugador"),
                user_id=int(uid) if uid is not None else None,
                is_participant=required_yaml,
                yamls=user_yamls,
                owned_apworlds=owned,
                custom_requirements=tuple(GameRequirement(game, matched) for game, matched in custom.items()),
                missing_yaml=missing_yaml,
                unknown_game=unknown_game,
                all_core=all_core and known_game_count > 0,
                unpaired_owned_apworlds=tuple(unpaired),
            )
        )

    anonymous_y = tuple(r for r in yamls if record_owner_id(r) is None)
    anonymous_a = tuple(r for r in apworlds if record_owner_id(r) is None)
    return SessionInputStatus(
        people=tuple(statuses),
        anonymous_yamls=anonymous_y,
        anonymous_apworlds=anonymous_a,
        missing_messages=tuple(dict.fromkeys(missing)),
    )

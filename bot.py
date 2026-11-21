from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

_BOOT_STARTED = time.perf_counter()

# Legacy launchers can run this file directly instead of using the panel's
# supervisor. Protect that process before importing any updatable bot modules;
# managed workers already have a lease held by their supervisor. Register the
# release first so later shutdown handlers still run while files are protected.
if __name__ == "__main__" and not os.environ.get("DARWIN_MANAGED_INSTANCE_ID"):
    from update_lock import InstallationLease

    _direct_bot_lease = InstallationLease(Path(__file__).resolve().parent, "bot")
    _direct_bot_lease.__enter__()
    atexit.register(_direct_bot_lease.close)
    # Recovery needs both installation leases, so a direct bot must leave it
    # to the launcher rather than loading files left by an interrupted update.
    try:
        (Path(__file__).resolve().parent / ".updates" / "journal.json").lstat()
    except FileNotFoundError:
        pass
    except OSError:
        raise RuntimeError(
            "No se pudo comprobar una actualización pendiente. "
            "Abre INICIAR.bat para recuperar la instalación antes de encender Farol."
        ) from None
    else:
        raise RuntimeError(
            "Hay una actualización interrumpida. "
            "Abre INICIAR.bat para recuperar la instalación antes de encender Farol."
        )

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from ap_client import APClientError, OneShotClient
from archipelago_webhost import ArchipelagoWebHost, WebHostError
from config import Config
from event_utils import format_duration, parse_duration_minutes, parse_preset_start
from generation import GenerationCancelled, GenerationEngine, GenerationError
from hint_parser import ParsedHint, parse_hint_line
from ingest import (
    IngestError,
    download_file,
    inspect_apworld,
    list_local_imports,
    parse_yaml,
    resolve_local_import,
    safe_yaml_filename,
)
from status_panel import HEARTBEAT_SECONDS, StatusPanel, foreign_instance_alive, is_status_embed, online_embed
from storage import DuplicateInput, SessionStore, StateError
from runtime_common import builtin_game_index, missing_archipelago_runtime_files
from readiness import analyze_inputs, apworld_label
from session_actions import claim_actions, finish_action


ROOT = Path(__file__).resolve().parent
# Keep all relative paths (especially data/) anchored to the Farol folder.
# This prevents a service/terminal restart from accidentally opening a different
# empty data directory just because the process started from another cwd.
os.chdir(ROOT)
load_dotenv(ROOT / ".env")
config = Config.from_env()
config.data_dir.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("farol")
try:
    log.info("Versión de Farol: %s", (ROOT / "VERSION.txt").read_text(encoding="utf-8").splitlines()[0])
except (OSError, UnicodeError, IndexError):
    log.info("Versión de Farol: sin archivo VERSION.txt válido")
log.info("Administrador de Farol: %s", config.discord_admin_user_id or "sin configurar")

# Attachments are Message Content data in Discord. This intent is ALWAYS enabled;
# it is not tied to any text-relay feature (the remake has no persistent text relay).
intents = discord.Intents.none()
intents.guilds = True
intents.messages = True
intents.message_content = True

bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)
store = SessionStore(config)
engine = GenerationEngine(config, store)
webhost = ArchipelagoWebHost(config)
ap_client = OneShotClient(config)

archipelago_group = app_commands.Group(name="archipelago", description="Crear partidas de Archipelago")
seed_group = app_commands.Group(name="seed", description="YAMLs, generación y sala oficial")
apworld_group = app_commands.Group(name="apworld", description="APWorlds personalizados")
rom_group = app_commands.Group(name="rom", description="Requisitos locales/ROM de los worlds")
bot.tree.add_command(archipelago_group)
bot.tree.add_command(seed_group)
bot.tree.add_command(apworld_group)
bot.tree.add_command(rom_group)

SPONSOR = "😎 **Patrocinado por issma**"
_CATEGORY_META = {
    "progression": ("🟢", "Progresión"),
    "useful": ("🔵", "Útil"),
    "trap": ("🔴", "Trampa"),
    "filler": ("⚪", "Filler"),
}
_GOAL_RE = re.compile(r"Notice \(all\): (?P<name>.+?) \(Team #\d+\) has completed their goal\.", re.I)
_RELEASE_RE = re.compile(r"Notice \(all\): (?P<name>.+?) \(Team #\d+\) has released all remaining items from their world\.", re.I)
_ROOM_MODE_ALIASES = {
    "disabled": "disabled", "desactivado": "disabled", "off": "disabled",
    "enabled": "enabled", "activado": "enabled", "on": "enabled",
    "goal": "goal", "meta": "goal", "objetivo": "goal",
    "auto": "auto", "automatico": "auto", "automático": "auto",
    "auto_enabled": "auto_enabled", "auto-enabled": "auto_enabled",
}

room_monitor_tasks: dict[str, asyncio.Task] = {}
hint_catalog_tasks: dict[str, asyncio.Task] = {}
pending_release_actors: dict[tuple[str, str], tuple[int, float]] = {}
recent_goals: dict[tuple[str, str], float] = {}
_cleaning_sessions: set[str] = set()
_pending_session_cleanup: dict[str, str] = {}
_ingesting_messages: dict[tuple[str, int], int] = {}
_message_removal_locks: dict[str, asyncio.Lock] = {}
_ready_once = False


def session_key_from_thread(thread: discord.Thread) -> str:
    return store.key(thread.guild.id, thread.id)


def require_thread(interaction: discord.Interaction) -> tuple[discord.Thread, str]:
    if not isinstance(interaction.channel, discord.Thread):
        raise StateError("Usa este comando dentro del hilo de una partida de Archipelago.")
    key = store.key(interaction.guild_id, interaction.channel.id)
    if key in _cleaning_sessions:
        raise StateError("La sesión se está limpiando.")
    if not store.exists(key):
        raise StateError("Este hilo no está registrado como partida de Farol Archipelago.")
    return interaction.channel, key


def is_organizer(key: str, user_id: int) -> bool:
    # Old buttons and modals may outlive their session. A configured administrator
    # receives organizer authority only for a real, live local session.
    if key in _cleaning_sessions or store.is_deleted(key) or not store.exists(key):
        return False
    event = store.event(key)
    if not isinstance(event, dict) or not event:
        return False
    try:
        uid = int(user_id)
        if uid <= 0:
            return False
        if config.discord_admin_user_id == uid:
            return True
        return int(event.get("creator_user_id", 0)) == uid
    except (TypeError, ValueError):
        return False


def require_organizer(key: str, user_id: int) -> None:
    if not is_organizer(key, user_id):
        detail = (
            "No hay administrador configurado; puedes elegirlo en Configuración del panel."
            if config.discord_admin_user_id is None else f"Tu ID de Discord: `{user_id}`."
        )
        raise StateError(
            "Solo el organizador de esta partida o el administrador de Farol puede hacer eso. " + detail
        )


def participant_has_inputs(key: str, user_id: int) -> bool:
    player_id = store.discord_player_id(int(user_id))
    return any((r.owner_id or (store.discord_player_id(r.uploader_id) if r.uploader_id is not None else None)) == player_id for r in store.yaml_records(key)) or any(
        (r.owner_id or (store.discord_player_id(r.uploader_id) if r.uploader_id is not None else None)) == player_id for r in store.apworld_records(key)
    )


async def remove_user_from_thread(thread: discord.Thread, user: discord.abc.Snowflake) -> bool:
    try:
        await thread.remove_user(user)
        return True
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        return False


def _seed_total_locations(key: str) -> int | None:
    catalog = engine.hint_catalog(key)
    if not isinstance(catalog, dict):
        return None
    try:
        direct = int(catalog.get("total_locations", 0) or 0)
    except (TypeError, ValueError):
        direct = 0
    if direct > 0:
        return direct
    total = 0
    slots = catalog.get("slots", {})
    if isinstance(slots, dict):
        for slot in slots.values():
            if not isinstance(slot, dict):
                continue
            for item in slot.get("items", []) or []:
                if isinstance(item, dict):
                    try:
                        total += max(0, int(item.get("count", 0) or 0))
                    except (TypeError, ValueError):
                        pass
    return total or None


def _normalize_room_mode(value: str, *, allow_auto: bool) -> str:
    normalized = _ROOM_MODE_ALIASES.get(value.strip().casefold())
    allowed = {"disabled", "enabled", "goal"}
    if allow_auto:
        allowed.update({"auto", "auto_enabled"})
    if normalized not in allowed:
        choices = "disabled / enabled / goal" + (" / auto / auto_enabled" if allow_auto else "")
        raise StateError(f"Valor `{value}` inválido. Usa {choices}.")
    return normalized


def room_settings_text(settings: dict[str, Any]) -> str:
    return (
        f"Hint: **{settings['hint_cost']}%** · Puntos/check: **{settings['location_check_points']}**\n"
        f"Release: `{settings['release_mode']}` · Collect: `{settings['collect_mode']}` · "
        f"Remaining: `{settings['remaining_mode']}`"
    )


_index_started = time.perf_counter()
_BUILTIN_GAME_NAMES = set(builtin_game_index(
    config.archipelago_dir, cache_path=config.data_dir / "builtin_games.json",
).keys())
log.info("Catálogo de juegos locales preparado en %.2f s.", time.perf_counter() - _index_started)


def session_input_status(key: str):
    return analyze_inputs(
        event=store.event(key) or {},
        yamls=store.yaml_records(key),
        apworlds=store.apworld_records(key),
        builtin_game_names=_BUILTIN_GAME_NAMES,
        players=store.players(key),
    )


def _player_label(player: dict[str, Any] | None) -> str:
    if not player:
        return "Sin asignar"
    uid = player.get("discord_user_id")
    if uid is not None:
        return f"<@{int(uid)}>"
    return f"👤 **{player.get('name', 'Jugador')}** *(sin Discord)*"


def _record_owner_label(key: str, rec: Any) -> str:
    owner_id = getattr(rec, "owner_id", None)
    if not owner_id and getattr(rec, "uploader_id", None) is not None:
        owner_id = store.discord_player_id(int(rec.uploader_id))
    return _player_label(store.player(key, owner_id)) if owner_id else "Sin asignar"


def _add_person_file_fields(embed: discord.Embed, key: str) -> None:
    status = session_input_status(key)
    yaml_records = store.yaml_records(key)
    apworld_records = store.apworld_records(key)
    yaml_count = sum(max(1, len(r.slots)) for r in yaml_records)
    ap_count = len(apworld_records)

    blocks: list[str] = []
    for person in status.people:
        if person.user_id is not None:
            lines = [f"<@{person.user_id}>"]
        else:
            lines = [f"👤 **{person.name}** *(sin Discord)*"]
        if person.yamls:
            lines.append("YAMLs: " + ", ".join(f"`{r.filename}`" for r in person.yamls))
        elif person.missing_yaml:
            lines.append("YAMLs: ❌ **Falta YAML**")
        else:
            lines.append("YAMLs: —")

        ap_parts: list[str] = []
        for rec in person.owned_apworlds:
            text = f"`{apworld_label(rec)}`"
            if text not in ap_parts:
                ap_parts.append(text)
        for req in person.custom_requirements:
            if req.apworld is None:
                text = f"❌ Falta: **{req.game}**"
            elif (req.apworld.owner_id or (store.discord_player_id(req.apworld.uploader_id) if req.apworld.uploader_id is not None else None)) == person.person_id:
                text = f"`{apworld_label(req.apworld)}`"
            else:
                owner = _record_owner_label(key, req.apworld)
                text = f"`{apworld_label(req.apworld)}` *(de {owner})*"
            if text not in ap_parts:
                ap_parts.append(text)
        if not ap_parts:
            ap_parts.append("— *(core: no requiere APWorld)*" if person.all_core else "—")
        lines.append("APWorld: " + ", ".join(ap_parts))

        if person.unpaired_owned_apworlds and person.yamls:
            lines.append(
                "⚠️ APWorld sin YAML propio asociado: "
                + ", ".join(f"**{name}**" for name in person.unpaired_owned_apworlds)
            )
        if person.unknown_game:
            lines.append("⚠️ No pude determinar el `game` de uno de los YAML; Archipelago hará la validación final.")
        if person.missing_yaml or person.missing_apworlds:
            lines.append("⚠️ **Incompleto**")
        elif person.yamls:
            lines.append("✅ **Listo**")
        blocks.append("\n".join(lines))

    if status.anonymous_yamls or status.anonymous_apworlds:
        lines = ["**📦 Archivos sin asignar**"]
        lines.append(
            "YAMLs: "
            + (", ".join(f"`{r.filename}`" for r in status.anonymous_yamls) if status.anonymous_yamls else "—")
        )
        lines.append(
            "APWorld: "
            + (", ".join(f"`{apworld_label(r)}`" for r in status.anonymous_apworlds) if status.anonymous_apworlds else "—")
        )
        blocks.append("\n".join(lines))

    title = f"👥 Archivos por persona · YAML {yaml_count}/{config.max_players} · APWorld {ap_count}/{config.max_apworlds}"
    if not blocks:
        embed.add_field(name=title, value="*Todavía no hay archivos cargados.*", inline=False)
    else:
        # One person can own hundreds of YAML slots. Split that person's block
        # too: splitting only between people left fields over Discord's 1024.
        # Leave room for the missing-input summary, settings and footer below.
        chunks = _panel_text_chunks('\n\n'.join(blocks), total_limit=3600)
        for i, chunk in enumerate(chunks):
            embed.add_field(name=title if i == 0 else "👥 Continuación", value=chunk, inline=False)

    if status.missing_messages:
        embed.add_field(
            name="🚧 Falta antes de generar",
            value=_truncate([f"• {item}" for item in status.missing_messages], empty="✅ Todo listo."),
            inline=False,
        )


def _text_units(text: str) -> int:
    """Conservative character budget, including astral emoji as two units."""
    return len(text.encode('utf-16-le', errors='surrogatepass')) // 2


def _take_text_units(text: str, limit: int) -> str:
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xffff else 1
        if used > limit:
            return text[:index]
    return text


def _panel_text_chunks(text: str, *, total_limit: int, field_limit: int = 1000) -> list[str]:
    suffix = '\n… Más archivos en Sesiones del panel de Farol.'
    if _text_units(text) > total_limit:
        text = _take_text_units(text, total_limit - _text_units(suffix)).rstrip() + suffix
    chunks = []
    while text:
        prefix = _take_text_units(text, field_limit)
        if len(prefix) < len(text):
            boundary = max(prefix.rfind('\n'), prefix.rfind(', '))
            if boundary > len(prefix) // 2:
                if prefix[boundary] == ',':
                    boundary += 1
                prefix = prefix[:boundary]
        if prefix.strip():
            chunks.append(prefix.strip())
        text = text[len(prefix):].lstrip('\n ')
    return chunks


def _truncate(lines: list[str], limit: int = 950, empty: str = "*Ninguno.*") -> str:
    if not lines:
        return empty
    out: list[str] = []
    size = 0
    for line in lines:
        add = len(line) + (1 if out else 0)
        if size + add > limit:
            out.append("…")
            break
        out.append(line); size += add
    return _take_text_units("\n".join(out), limit)


_event_generation_progress: dict[str, tuple[int, str]] = {}


def _progress_bar(percent: int) -> str:
    filled = round(max(0, min(100, percent)) / 5)
    return "█" * filled + "░" * (20 - filled)


def event_embed(event: dict[str, Any], *, key: str | None = None) -> discord.Embed:
    start = int(event["start_unix"])
    participants = [int(x) for x in event.get("participants", [])]
    capacity = event.get("capacity")
    count = f"{len(participants)} / {capacity}" if capacity is not None else str(len(participants))
    embed = discord.Embed(
        title=f"🎲 {event['name']}",
        description="Partida organizada con **Farol Archipelago**. Pulsa **Participar** para apuntarte y entrar al hilo.",
        color=discord.Color.blurple(),
    )
    # This is the original message that created the thread. Keep progress and
    # the final connection details here, above the conversation, rather than
    # posting another progress message after all the uploaded files.
    if key is not None:
        progress = _event_generation_progress.get(key)
        room = webhost.load_room(key)
        if progress is not None:
            percent, label = progress
            embed.add_field(
                name="⚙️ Generando Archipelago",
                value=f"`{_progress_bar(percent)}` **{percent}%**\n{label}",
                inline=False,
            )
            embed.color = discord.Color.gold()
        elif room is not None:
            title = "✅ Listo para jugar" if room.address else "⏳ La sala está iniciando"
            details = f"[Abrir sala oficial]({room.room_url})"
            if room.address:
                details = f"🖥️ `{room.address}`\n" + details
            tracker = store.ui(key).get("tracker_url")
            if tracker:
                details += f" · [Tracker]({tracker})"
            embed.add_field(name=title, value=details, inline=False)
            embed.color = discord.Color.green() if room.address else discord.Color.gold()
    embed.add_field(name="🕒 Inicio", value=f"<t:{start}:F>\n<t:{start}:R>", inline=False)
    embed.add_field(name="⏱️ Duración", value=format_duration(int(event["duration_minutes"])), inline=True)
    embed.add_field(name="🌍 Zona horaria", value=str(event.get("timezone", "UTC")), inline=True)
    embed.add_field(
        name=f"👥 Participantes · {count}",
        value=_truncate([f"<@{uid}>" for uid in participants], empty="*Todavía no hay participantes.*"),
        inline=False,
    )
    embed.set_footer(text="La fecha/hora se adapta automáticamente a la zona de cada usuario en Discord")
    return embed


def session_embed(key: str) -> discord.Embed:
    event = store.event(key) or {}
    room = webhost.load_room(key)
    ui = store.ui(key)
    if room:
        embed = discord.Embed(
            title=(f"✅ {event.get('name', 'Archipelago')} · sala generada" if room.address
                   else f"⏳ {event.get('name', 'Archipelago')} · sala iniciando"),
            description="La seed fue generada localmente con **Archipelago 0.6.8** y alojada en la sala oficial.\n\n" + SPONSOR,
            color=discord.Color.green() if room.address else discord.Color.gold(),
        )
        embed.add_field(name="🖥️ Servidor", value=f"`{room.address or 'iniciando…'}`", inline=False)
        embed.add_field(name="🌐 Sala oficial", value=f"[Abrir sala]({room.room_url})", inline=True)
        tracker = ui.get("tracker_url")
        embed.add_field(name="📊 Tracker oficial", value=f"[Abrir tracker]({tracker})" if tracker else "*Publicándose…*", inline=True)
        return embed

    embed = discord.Embed(
        title=f"🧬 {event.get('name', 'Archipelago')} · preparación",
        description=(
            "Adjunta o reenvía `.yaml` y `.apworld` en este hilo. Farol los detecta automáticamente. "
            "Los archivos reenviados quedan **sin asignar** para que indiques a qué jugador pertenecen. "
            "Si borras el mensaje de un YAML o APWorld de este hilo, Farol también lo quita de la sesión.\n"
            "Para archivos grandes usa `/seed import-url`, `/apworld import-url` o `data/imports/` con `import-local`."
        ),
        color=discord.Color.orange(),
    )
    _add_person_file_fields(embed, key)
    embed.add_field(name="⚙️ Sala", value=room_settings_text(store.room_settings(key)), inline=False)
    archive = store.generated_archive(key)
    if archive:
        embed.add_field(name="💾 Seed local", value=f"`{archive.name}` generada. Usa `/seed host` si la subida automática falló.", inline=False)
    embed.set_footer(text="Farol no repara APWorlds/YAMLs: Archipelago 0.6.8 valida y genera con los archivos suministrados")
    return embed


def progress_embed(key: str, percent: int, label: str) -> discord.Embed:
    event = store.event(key) or {}
    p = max(0, min(100, int(percent)))
    bar = _progress_bar(p)
    return discord.Embed(
        title=f"⚙️ Generando · {event.get('name', 'Archipelago')}",
        description=f"`{bar}` **{p}%**\n{label}\n\nArchipelago 0.6.8 está generando la seed sin modificar la lógica de tus worlds.",
        color=discord.Color.gold(),
    )


async def fetch_thread_for_key(key: str, *, confirm_exists: bool = False) -> discord.Thread | None:
    try:
        guild_id_s, thread_id_s = key.split("-", 1)
        guild_id, thread_id = int(guild_id_s), int(thread_id_s)
    except Exception:
        return None
    guild = bot.get_guild(guild_id)
    if guild is None:
        return None
    thread = guild.get_thread(thread_id)
    if isinstance(thread, discord.Thread) and not confirm_exists:
        return thread
    cached = bot.get_channel(thread_id)
    if isinstance(cached, discord.Thread) and not confirm_exists:
        return cached
    try:
        fetched = await guild.fetch_channel(thread_id)
    except discord.NotFound as exc:
        # A missing cache entry, archived thread, missing guild, Forbidden or
        # temporary HTTP failure is not evidence that a thread was deleted.
        if exc.code == 10003:  # Discord: Unknown Channel
            await delete_local_session(key, reason="hilo eliminado")
        return None
    except (discord.Forbidden, discord.HTTPException):
        return None
    return fetched if isinstance(fetched, discord.Thread) else None


_message_refresh_locks: dict[tuple[str, str], asyncio.Lock] = {}


def _same_message_payload(message: discord.Message, embed: discord.Embed, view: discord.ui.View | None) -> bool:
    """Compare the actual fetched message, including controls, before PATCHing.

    Component ids assigned by Discord are transport metadata. Custom emoji ids
    are meaningful, so only ignore ids on objects with a component type.
    """
    embeds = getattr(message, "embeds", None)
    components = getattr(message, "components", None)
    if not isinstance(embeds, list) or not isinstance(components, list):
        return False
    if len(embeds) != 1 or embeds[0].to_dict() != embed.to_dict():
        return False

    def normalize(value):
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()
                    if key != "id" or "type" not in value}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    current = [component.to_dict() for component in components]
    desired = view.to_components() if view is not None else []
    return normalize(current) == normalize(desired)


async def refresh_event_card(thread: discord.Thread, key: str) -> None:
    async with _message_refresh_locks.setdefault((key, "event"), asyncio.Lock()):
        await _refresh_event_card(thread, key)


async def _refresh_event_card(thread: discord.Thread, key: str) -> None:
    event = store.event(key)
    if not event:
        return
    try:
        parent = bot.get_channel(int(event["parent_channel_id"])) or await thread.guild.fetch_channel(int(event["parent_channel_id"]))
        if not isinstance(parent, discord.TextChannel):
            return
        message_id = event.get("event_message_id")
        msg = await parent.fetch_message(int(message_id)) if message_id else None
        if msg is None or not store.exists(key) or store.is_deleted(key):
            return
        # Read the latest state after awaiting HTTP; overlapping attachment or
        # participation events can share one update of the resulting card.
        event = store.event(key)
        if not event:
            return
        embed, view = event_embed(event, key=key), EventParticipationView()
        if not _same_message_payload(msg, embed, view):
            await msg.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, TypeError, ValueError):
        log.exception("No pude actualizar la tarjeta de evento %s", key)


def session_panel_payload(key: str) -> tuple[discord.Embed, discord.ui.View | None]:
    """Refreshes and replacement panels must show the same running operation."""
    progress = _event_generation_progress.get(key)
    if progress is not None:
        percent, label = progress
        return progress_embed(key, percent, label), GenerationProgressView(key)
    room = webhost.load_room(key)
    input_status = session_input_status(key)
    ready = (bool(store.yaml_records(key)) and not input_status.missing_messages
             and key not in _generation_starting and not engine.is_generating(key))
    return session_embed(key), None if room else SessionView(can_generate=ready)


async def get_or_create_panel(thread: discord.Thread, key: str) -> discord.Message:
    ui = store.ui(key)
    mid = ui.get("panel_message_id")
    if mid:
        try:
            msg = await thread.fetch_message(int(mid))
            await pin_session_panel(msg)
            return msg
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, TypeError, ValueError):
            pass
    embed, view = session_panel_payload(key)
    msg = await thread.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    store.set_ui(key, panel_message_id=msg.id)
    await pin_session_panel(msg)
    return msg


async def generation_panel(
    thread: discord.Thread, key: str, supplied: discord.Message | None,
) -> discord.Message:
    """An old button may start generation, but progress belongs on the saved panel."""
    async with _message_refresh_locks.setdefault((key, "panel"), asyncio.Lock()):
        mid = store.ui(key).get("panel_message_id")
        try:
            saved_id = int(mid) if mid else None
        except (TypeError, ValueError):
            saved_id = None
        if supplied is not None and (saved_id is None or supplied.id == saved_id):
            if saved_id is None:
                store.set_ui(key, panel_message_id=supplied.id)
            await pin_session_panel(supplied)
            return supplied
        return await get_or_create_panel(thread, key)


_PIN_RETRY_SECONDS = 60.0
_pin_retry_after: dict[tuple[int, int], float] = {}
_pin_warning_channels: set[int] = set()
_pin_permission_states: dict[int, bool] = {}
_pin_locks: dict[tuple[int, int], asyncio.Lock] = {}


async def pin_session_panel(message: discord.Message) -> None:
    if message.pinned is True:
        return
    channel = getattr(message, "channel", None)
    channel_id = getattr(channel, "id", None)
    channel_id = channel_id if type(channel_id) is int else 0
    message_id = getattr(message, "id", None)
    message_id = message_id if type(message_id) is int else id(message)
    key = channel_id, message_id
    async with _pin_locks.setdefault(key, asyncio.Lock()):
        if message.pinned is True:
            return
        permission = None
        guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
        member = getattr(guild, "me", None)
        try:
            if member is not None and callable(getattr(channel, "permissions_for", None)):
                permissions = channel.permissions_for(member)
                if isinstance(permissions, discord.Permissions):
                    permission = permissions.pin_messages
        except (AttributeError, TypeError, discord.ClientException):
            # A thread whose parent is absent from the cache has unknown
            # permissions. Let Discord decide instead of inventing a denial.
            pass
        if permission is False:
            _pin_permission_states[channel_id] = False
            if channel_id not in _pin_warning_channels:
                _pin_warning_channels.add(channel_id)
                log.warning(
                    "No pude fijar el panel: falta el permiso «Fijar mensajes» para Farol "
                    "en el canal del hilo. Actívalo en los permisos del canal padre."
                )
            return
        if permission is True:
            if _pin_permission_states.get(channel_id) is False:
                # A permission repair must take effect on the very next refresh.
                for previous in [item for item in _pin_retry_after if item[0] == channel_id]:
                    _pin_retry_after.pop(previous, None)
            _pin_permission_states[channel_id] = True
            _pin_warning_channels.discard(channel_id)
        if time.monotonic() < _pin_retry_after.get(key, 0.0):
            return
        try:
            await message.pin(reason="Progreso y sala de Farol Archipelago")
        except discord.Forbidden as exc:
            _pin_retry_after[key] = time.monotonic() + _PIN_RETRY_SECONDS
            log.warning(
                "Discord denegó fijar el panel. Comprueba «Fijar mensajes» en el canal padre "
                "del hilo (HTTP %s, código %s).", exc.status, exc.code,
            )
        except discord.NotFound as exc:
            _pin_retry_after[key] = time.monotonic() + _PIN_RETRY_SECONDS
            log.warning(
                "No pude fijar el panel porque el mensaje o su canal ya no existe "
                "(HTTP %s, código %s).", exc.status, exc.code,
            )
        except discord.HTTPException as exc:
            _pin_retry_after[key] = time.monotonic() + _PIN_RETRY_SECONDS
            log.warning(
                "Discord rechazó fijar el panel (HTTP %s, código %s). "
                "Se volverá a intentar en una actualización posterior.", exc.status, exc.code,
            )
        else:
            message.pinned = True
            # Freshly fetched copies can briefly carry an older pinned flag.
            _pin_retry_after[key] = time.monotonic() + _PIN_RETRY_SECONDS


async def announce_room_ready(thread: discord.Thread, key: str) -> bool:
    """Publish one public notification per hosted room, only once it has a port."""
    async with store.lock(key):
        if not store.exists(key) or store.is_deleted(key):
            return False
        room = webhost.load_room(key)
        if room is None or not room.address:
            return False
        if store.ui(key).get("ready_room_url") == room.room_url:
            return False
        event = store.event(key) or {}
        heading = f"🎮 **¡{discord.utils.escape_markdown(str(event.get('name', 'Archipelago')))} está listo para jugar!**"
        store.set_ui(key, pending_ready_room_url=room.room_url)
        try:
            message = await thread.send(
                heading, embed=session_embed(key),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.warning("No pude publicar el aviso de partida lista de %s; se reintentará.", key)
            return False
        current_room = webhost.load_room(key)
        if (store.is_deleted(key) or not store.exists(key) or current_room is None
                or current_room.room_url != room.room_url):
            return False
        store.set_ui(key, ready_room_url=room.room_url, ready_message_id=message.id,
                     pending_ready_room_url=None)
        return True


async def refresh_panel(thread: discord.Thread, key: str) -> None:
    async with _message_refresh_locks.setdefault((key, "panel"), asyncio.Lock()):
        await _refresh_panel(thread, key)
    await refresh_event_card(thread, key)


async def _refresh_panel(thread: discord.Thread, key: str) -> None:
    msg = await get_or_create_panel(thread, key)
    if not store.exists(key) or store.is_deleted(key):
        return
    try:
        embed, view = session_panel_payload(key)
        if not _same_message_payload(msg, embed, view):
            await msg.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        log.exception("No pude refrescar panel %s", key)


async def apply_room_settings(key: str) -> None:
    settings = store.room_settings(key)
    commands_to_send = (
        f"/option hint_cost {int(settings['hint_cost'])}",
        f"/option location_check_points {int(settings['location_check_points'])}",
        f"/option release_mode {settings['release_mode']}",
        f"/option collect_mode {settings['collect_mode']}",
        f"/option remaining_mode {settings['remaining_mode']}",
    )
    for cmd in commands_to_send:
        await webhost.send_room_command(key, cmd)


async def apply_hosted_room_settings(thread: discord.Thread, key: str) -> None:
    """A usable room remains usable if an optional console setting is rejected."""
    try:
        await apply_room_settings(key)
    except WebHostError as exc:
        log.warning("La sala de %s está creada, pero no pude aplicar todas sus opciones: %s", key, exc)
        try:
            await thread.send(
                "⚠️ La sala está lista, pero no pude aplicar todas las opciones de la sala "
                "(hint/release/collect/remaining). Revisa su configuración antes de jugar.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.warning("No pude publicar el aviso sobre las opciones de %s.", key)


async def upload_room_or_wait(key: str, archive: Path):
    """Keep a newly created room when the WebHost times out assigning its port."""
    previous = webhost.load_room(key)
    try:
        return await webhost.upload_and_create_room(key, archive)
    except WebHostError:
        room = webhost.load_room(key)
        if (room is None or room.address or (previous is not None
                and room.room_url == previous.room_url and room.created_at == previous.created_at)):
            raise
        # upload_and_create_room saves the new room before polling its startup.
        # Returning that saved pending room keeps the monitor alive; never upload
        # or create another room as a retry of this startup timeout.
        log.info("Sala creada para %s; esperando a que Archipelago publique el puerto.", key)
        return room


async def prepare_hosted_room(thread: discord.Thread, key: str, room) -> None:
    ensure_room_monitor(thread, key)
    # Build local suggestions without delaying delivery of the hosted room.
    await ensure_hint_catalog(key)
    if room.address:
        await apply_hosted_room_settings(thread, key)
        return
    store.set_ui(key, pending_room_settings_url=room.room_url)
    if store.ui(key).get("starting_room_url") == room.room_url:
        return
    try:
        message = await thread.send(
            "⏳ **La sala fue creada y está esperando un puerto.** "
            "Farol avisará aquí cuando esté lista para jugar.\n"
            f"[Abrir sala oficial]({room.room_url})",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        log.warning("No pude publicar el aviso de inicio de la sala de %s.", key)
        return
    if store.exists(key) and not store.is_deleted(key):
        store.set_ui(key, starting_room_url=room.room_url, starting_message_id=message.id)


async def invalidate_remote_room(key: str) -> None:
    webhost.clear_room(key)
    task = room_monitor_tasks.pop(key, None)
    if task: task.cancel()


class ExistingSessionInput(StateError):
    """A byte-identical input already has a verified session copy."""

    def __init__(self, kind: str, filename: str):
        super().__init__("Ese archivo ya fue agregado a la sesión.")
        self.kind = kind
        self.filename = filename


async def add_yaml_bytes(
    thread: discord.Thread,
    key: str,
    *,
    filename: str,
    content: bytes,
    uploader_id: int | None,
    source_message_id: int | None = None,
    source_attachment_id: int | None = None,
    assign_to_uploader: bool = True,
) -> str:
    if len(content) > config.max_yaml_bytes:
        raise IngestError(f"El YAML supera {config.max_yaml_bytes // (1024*1024)} MB.")
    safe = safe_yaml_filename(filename)
    # yaml.safe_load de hasta MAX_YAML_KB bloqueaba el gateway; se ejecuta en un hilo.
    info = await asyncio.to_thread(parse_yaml, content, safe)
    try:
        stored = await store.add_yaml(
            key,
            filename=safe,
            original_name=filename,
            content=content,
            uploader_id=uploader_id,
            source_message_id=source_message_id,
            source_attachment_id=source_attachment_id,
            slots=list(info.slots),
            games=list(info.games),
            document_count=info.document_count,
            assign_to_uploader=assign_to_uploader,
        )
    except DuplicateInput as exc:
        raise ExistingSessionInput("yaml", exc.filename) from exc
    await invalidate_remote_room(key)
    return stored


async def add_apworld_bytes(
    thread: discord.Thread,
    key: str,
    *,
    filename: str,
    content: bytes,
    uploader_id: int | None,
    source_message_id: int | None = None,
    source_attachment_id: int | None = None,
    imported: bool = False,
    assign_to_uploader: bool = True,
) -> tuple[str, tuple[str, ...]]:
    limit = config.max_apworld_import_bytes if imported else config.max_apworld_discord_bytes
    if len(content) > limit:
        if imported:
            raise IngestError(f"El APWorld supera el límite de importación ({limit // (1024*1024)} MB).")
        raise IngestError(
            f"El APWorld supera el límite de adjuntos directos ({limit // (1024*1024)} MB). "
            "Para archivos grandes usa /apworld import-url o /apworld import-local."
        )
    # Abrir el ZIP, validarlo y calcular sha256 de cientos de MB no debe correr en el event loop.
    info = await asyncio.to_thread(
        inspect_apworld,
        filename, content,
        max_uncompressed=config.max_apworld_uncompressed_bytes,
        max_files=config.max_apworld_files,
    )
    try:
        stored = await store.add_apworld(
            key,
            filename=info.stored_name,
            original_name=info.original_name,
            content=info.content,
            uploader_id=uploader_id,
            source_message_id=source_message_id,
            source_attachment_id=source_attachment_id,
            game=info.game,
            world_version=info.world_version,
            package_root=info.package_root,
            sha256=info.sha256,
            assign_to_uploader=assign_to_uploader,
        )
    except DuplicateInput as exc:
        raise ExistingSessionInput("apworld", exc.filename) from exc
    await invalidate_remote_room(key)
    return stored, info.warnings


async def reconcile_linked_uploads(thread: discord.Thread, key: str) -> tuple[int, int]:
    """Reconcile deletions missed offline, requiring Discord's Unknown Message.

    Only the message posted in this session is authoritative. A disappearing
    forwarded snapshot, missing permissions or a network failure preserves files.
    """
    deleted = set()
    message_ids = {record.source_message_id for record in
                   (*store.yaml_records(key), *store.apworld_records(key))
                   if record.source_message_id is not None}
    for message_id in sorted(message_ids):
        try:
            await thread.fetch_message(message_id)
        except discord.NotFound as exc:
            if exc.code == 10008:
                deleted.add(message_id)
        except discord.Forbidden:
            break
        except discord.HTTPException:
            continue
    return await remove_linked_message_inputs(thread, key, deleted, notify=False)


class EventParticipationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _thread(self, interaction: discord.Interaction) -> discord.Thread | None:
        if interaction.message is None or interaction.guild is None:
            return None
        thread = interaction.guild.get_thread(interaction.message.id)
        if isinstance(thread, discord.Thread): return thread
        try:
            c = await interaction.guild.fetch_channel(interaction.message.id)
            return c if isinstance(c, discord.Thread) else None
        except discord.HTTPException:
            return None

    @discord.ui.button(label="Participar", emoji="✅", style=discord.ButtonStyle.success, custom_id="darwin:event:join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        thread = await self._thread(interaction)
        if not thread:
            await interaction.response.send_message("❌ No pude localizar el hilo.", ephemeral=True); return
        key = session_key_from_thread(thread)
        await interaction.response.defer(ephemeral=True)
        try:
            if not store.exists(key) or store.is_deleted(key) or key in _cleaning_sessions:
                raise StateError("Esta partida ya no se gestiona desde Farol.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; la lista de participantes está cerrada para esta seed.")
            added = await store.add_participant(key, interaction.user.id)
            store.ensure_discord_player(
                key,
                interaction.user.id,
                name=getattr(interaction.user, "display_name", interaction.user.name),
                required_yaml=True,
            )
            joined = True
            try: await thread.add_user(interaction.user)
            except discord.HTTPException: joined = False
            await refresh_panel(thread, key)
            if joined:
                await interaction.followup.send(("✅ Te apuntaste" if added else "ℹ️ Ya estabas apuntado") + f" y te añadí a {thread.mention}.", ephemeral=True)
            else:
                await interaction.followup.send("✅ Registro guardado, pero Discord no me permitió añadirte al hilo. Revisa permisos de hilos.", ephemeral=True)
        except StateError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)

    @discord.ui.button(label="Salirse", emoji="✖️", style=discord.ButtonStyle.danger, custom_id="darwin:event:leave")
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        thread = await self._thread(interaction)
        if not thread:
            await interaction.response.send_message("❌ No pude localizar el hilo.", ephemeral=True); return
        key = session_key_from_thread(thread)
        await interaction.response.defer(ephemeral=True)
        try:
            if not store.exists(key) or store.is_deleted(key) or key in _cleaning_sessions:
                raise StateError("Esta partida ya no se gestiona desde Farol.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada. Un slot no puede quitarse de una seed ya creada.")
            removed = await store.remove_participant(key, interaction.user.id)
            if not removed:
                await interaction.followup.send("ℹ️ No estabas apuntado.", ephemeral=True)
                return
            ry, ra = await store.clear_inputs(key, requester_id=interaction.user.id, organizer=False)
            left_thread = await remove_user_from_thread(thread, interaction.user)
            await refresh_panel(thread, key)
            detail = f" Retiré también {ry} YAML y {ra} APWorld de la sesión." if (ry or ra) else ""
            if left_thread:
                await interaction.followup.send("↩️ Ya no participas y te saqué del hilo." + detail, ephemeral=True)
            else:
                await interaction.followup.send("↩️ Ya no participas." + detail + " Discord no me permitió sacarte del hilo.", ephemeral=True)
        except StateError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)


class RemoveParticipantView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=180)
        self.key = key

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="Selecciona a quien quieres sacar",
        min_values=1,
        max_values=1,
    )
    async def choose(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        try:
            thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este menú pertenece a otra partida.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; no se puede cambiar la lista de participantes de esta seed.")
            target = select.values[0]
            target_id = int(target.id)
            event = store.event(key) or {}
            participants = [int(x) for x in event.get("participants", [])]
            if target_id not in participants:
                raise StateError("Esa persona no está apuntada a la partida.")
            if target_id == int(event.get("creator_user_id", 0) or 0):
                raise StateError("No puedes sacar al organizador de su propia partida.")
            if participant_has_inputs(key, target_id):
                raise StateError("Solo puedes sacar desde aquí a alguien que todavía no haya enviado YAML ni APWorld.")
            removed = await store.remove_participant(key, target_id)
            if not removed:
                raise StateError("Esa persona ya no estaba en la lista.")
            left_thread = await remove_user_from_thread(thread, target)
            await refresh_panel(thread, key)
            note = " y del hilo" if left_thread else "; Discord no me permitió retirarla del hilo"
            await interaction.response.edit_message(
                content=f"✅ <@{target_id}> fue retirado de la partida{note}.",
                view=None,
            )
        except StateError as exc:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=f"❌ {exc}", view=None)
            else:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


def _plain_player_name(player: dict[str, Any] | None, guild: discord.Guild | None = None) -> str:
    if not player:
        return "Sin asignar"
    uid = player.get("discord_user_id")
    if uid is not None and guild is not None:
        member = guild.get_member(int(uid))
        if member is not None:
            return member.display_name
    name = str(player.get("name") or "Jugador")
    return name if uid is not None else f"{name} (sin Discord)"


class AddGuestPlayerModal(discord.ui.Modal, title="Añadir jugador sin Discord"):
    def __init__(self, key: str):
        super().__init__(timeout=300)
        self.key = key
        self.player_name = discord.ui.TextInput(
            label="Nombre del jugador",
            placeholder="Ej.: Pedro",
            max_length=80,
        )
        self.add_item(self.player_name)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este formulario pertenece a otra partida.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; no se pueden añadir jugadores a esta seed.")
            player_id = store.add_player(key, name=str(self.player_name.value), required_yaml=True)
            await refresh_panel(thread, key)
            player = store.player(key, player_id)
            await interaction.response.send_message(
                f"✅ Añadí a {_player_label(player)}. Ya puedes asignarle YAMLs y APWorlds.",
                ephemeral=True,
            )
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class AddPlayerView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=300)
        self.key = key

    @discord.ui.button(label="Sin Discord", emoji="👤", style=discord.ButtonStyle.primary)
    async def guest(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            _thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este menú pertenece a otra partida.")
            await interaction.response.send_modal(AddGuestPlayerModal(key))
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="O selecciona una cuenta de Discord",
        min_values=1,
        max_values=1,
    )
    async def discord_player(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        try:
            thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este menú pertenece a otra partida.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; no se pueden añadir jugadores a esta seed.")
            target = select.values[0]
            display = getattr(target, "display_name", getattr(target, "name", str(target)))
            # A Discord player is also a participant of the event.
            await store.add_participant(key, int(target.id))
            player_id = store.add_player(
                key,
                name=display,
                discord_user_id=int(target.id),
                required_yaml=True,
            )
            try:
                await thread.add_user(target)
            except (discord.Forbidden, discord.HTTPException):
                pass
            await refresh_panel(thread, key)
            await interaction.response.edit_message(
                content=f"✅ Añadí a {_player_label(store.player(key, player_id))} como jugador.",
                view=None,
            )
        except StateError as exc:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=f"❌ {exc}", view=None)
            else:
                await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class FileOwnerSelect(discord.ui.Select):
    def __init__(self, key: str, kind: str, filenames: list[str], guild: discord.Guild | None):
        self.key = key
        self.kind = kind
        self.filenames = list(filenames)
        players = store.players(key)
        options = [
            discord.SelectOption(
                label="Sin asignar",
                value="__unassigned__",
                description="Dejar el archivo pendiente para asignarlo después",
                emoji="📦",
            )
        ]
        for player in players[:24]:
            label = _plain_player_name(player, guild)[:100]
            options.append(
                discord.SelectOption(
                    label=label,
                    value=str(player["id"]),
                    emoji="👤",
                )
            )
        super().__init__(
            placeholder="Selecciona el propietario real del archivo",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        try:
            thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este menú pertenece a otra partida.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; las asignaciones están cerradas.")
            value = self.values[0]
            owner_id = None if value == "__unassigned__" else value
            for filename in self.filenames:
                store.assign_input_owner(key, self.kind, filename, owner_id)
            await invalidate_remote_room(key)
            await refresh_panel(thread, key)
            owner = store.player(key, owner_id) if owner_id else None
            if len(self.filenames) == 1:
                subject = f"`{self.filenames[0]}`"
                verb = "quedó"
            else:
                subject = f"**{len(self.filenames)} archivos**"
                verb = "quedaron"
            await interaction.response.edit_message(
                content=(
                    f"✅ {subject} {verb} asignado{'s' if len(self.filenames) != 1 else ''} a {_player_label(owner)}."
                    if owner is not None
                    else f"📦 {subject} {verb} **sin asignar**."
                ),
                view=None,
            )
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class FileOwnerView(discord.ui.View):
    def __init__(self, key: str, kind: str, filenames: list[str], guild: discord.Guild | None):
        super().__init__(timeout=300)
        self.add_item(FileOwnerSelect(key, kind, filenames, guild))


class AssignFileSelect(discord.ui.Select):
    def __init__(self, key: str, kind: str, records: list[Any]):
        self.key = key
        self.kind = kind
        self.records = records[:25]
        options: list[discord.SelectOption] = []
        for i, rec in enumerate(self.records):
            owner = store.player(key, rec.owner_id) if rec.owner_id else None
            current = _plain_player_name(owner) if owner else "Sin asignar"
            options.append(
                discord.SelectOption(
                    label=rec.filename[:100],
                    value=str(i),
                    description=f"Actual: {current}"[:100],
                    emoji="📄" if kind == "yaml" else "🧩",
                )
            )
        super().__init__(
            placeholder="YAML: elige uno o varios archivos" if kind == "yaml" else "APWorld: elige uno o varios archivos",
            min_values=1,
            max_values=max(1, len(options)),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        try:
            _thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este menú pertenece a otra partida.")
            selected = [self.records[int(value)] for value in self.values]
            players = store.players(key)
            if not players:
                raise StateError("Primero añade al menos un jugador.")
            names = [rec.filename for rec in selected]
            subject = f"`{names[0]}`" if len(names) == 1 else f"**{len(names)} archivos**"
            await interaction.response.edit_message(
                content=f"👤 ¿A quién pertenece {subject}?",
                view=FileOwnerView(key, self.kind, names, interaction.guild),
            )
        except (StateError, ValueError, IndexError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class AssignFilesView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=300)
        yamls = store.yaml_records(key)
        apworlds = store.apworld_records(key)
        if yamls:
            self.add_item(AssignFileSelect(key, "yaml", yamls))
        if apworlds:
            self.add_item(AssignFileSelect(key, "apworld", apworlds))


_UTC_OFFSETS = [
    "UTC-12:00","UTC-11:00","UTC-10:00","UTC-09:30","UTC-09:00","UTC-08:00","UTC-07:00","UTC-06:00",
    "UTC-05:00","UTC-04:00","UTC-03:30","UTC-03:00","UTC-02:00","UTC-01:00","UTC+00:00","UTC+01:00",
    "UTC+02:00","UTC+03:00","UTC+03:30","UTC+04:00","UTC+04:30","UTC+05:00","UTC+05:30","UTC+05:45",
    "UTC+06:00","UTC+06:30","UTC+07:00","UTC+08:00","UTC+08:45","UTC+09:00","UTC+09:30","UTC+10:00",
    "UTC+10:30","UTC+11:00","UTC+12:00","UTC+12:45","UTC+13:00","UTC+13:45","UTC+14:00",
]
_DATE_OPTIONS = [
    discord.SelectOption(label="Hoy", value="today", emoji="📍"),
    discord.SelectOption(label="Mañana", value="tomorrow", emoji="➡️"),
    discord.SelectOption(label="En 2 días", value="two_days", emoji="2️⃣"),
    discord.SelectOption(label="En 1 semana", value="week", emoji="📅"),
    discord.SelectOption(label="En 1 mes", value="month", emoji="🗓️"),
    discord.SelectOption(label="Otra fecha", value="custom", emoji="✏️"),
]


class CreateEventModal(discord.ui.Modal):
    def __init__(self, channel_id: int, user_id: int, utc_offset: str, preset: str):
        super().__init__(title="Crear Archipelago", timeout=300)
        self.channel_id, self.user_id, self.utc_offset, self.preset = channel_id, user_id, utc_offset, preset
        self.event_name = discord.ui.TextInput(label="Nombre del Archipelago", placeholder="Archipelago de chill", max_length=80)
        self.start_time = discord.ui.TextInput(label="Hora local (24 h o AM/PM)", placeholder="14:00 o 2:00pm", max_length=20)
        self.custom_date = discord.ui.TextInput(label="Fecha", placeholder="2026-10-10", max_length=16) if preset == "custom" else None
        self.duration = discord.ui.TextInput(label="Duración estimada", placeholder="5h o 4h30m", max_length=20)
        self.capacity = discord.ui.TextInput(label="Cupos (opcional)", placeholder="8", max_length=3, required=False)
        self.add_item(self.event_name)
        if self.custom_date: self.add_item(self.custom_date)
        self.add_item(self.start_time); self.add_item(self.duration); self.add_item(self.capacity)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id or not isinstance(interaction.channel, discord.TextChannel) or interaction.channel.id != self.channel_id:
            await interaction.response.send_message("❌ Este formulario ya no corresponde a esta acción.", ephemeral=True); return
        try:
            start_unix, zone = parse_preset_start(
                preset=self.preset,
                time_value=str(self.start_time.value),
                utc_offset=self.utc_offset,
                custom_date=str(self.custom_date.value) if self.custom_date else None,
            )
            duration = parse_duration_minutes(str(self.duration.value))
            cap_text = str(self.capacity.value).strip()
            capacity = int(cap_text) if cap_text else None
            if capacity is not None and not 1 <= capacity <= 99:
                raise ValueError("Los cupos deben estar entre 1 y 99.")
            name = str(self.event_name.value).strip()
            if not name: raise ValueError("El nombre no puede estar vacío.")
        except (ValueError, StateError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True); return

        await interaction.response.defer(ephemeral=True, thinking=True)
        starter = await interaction.channel.send(
            embed=discord.Embed(title="🎲 Creando partida…", color=discord.Color.blurple()),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            thread = await starter.create_thread(name=re.sub(r"[^\w ._-]+", "_", name)[:90] or "Archipelago", auto_archive_duration=config.thread_auto_archive_minutes)
            key = store.key(interaction.guild_id, thread.id)
            event = store.create_event(
                key,
                creator_user_id=interaction.user.id,
                name=name,
                start_unix=start_unix,
                timezone=zone,
                duration_minutes=duration,
                capacity=capacity,
                parent_channel_id=interaction.channel.id,
                event_message_id=starter.id,
            )
            store.ensure_discord_player(
                key,
                interaction.user.id,
                name=getattr(interaction.user, "display_name", interaction.user.name),
                required_yaml=True,
            )
            await starter.edit(embed=event_embed(event, key=key), view=EventParticipationView())
            try: await thread.add_user(interaction.user)
            except discord.HTTPException: pass
            await get_or_create_panel(thread, key)
            await interaction.edit_original_response(content=f"✅ Partida creada: {thread.mention}")
        except Exception as exc:
            log.exception("Error creando evento")
            try: await starter.delete()
            except discord.HTTPException: pass
            await interaction.edit_original_response(content=f"❌ No pude crear la partida: {exc}")


class DateSelect(discord.ui.Select):
    def __init__(self, channel_id: int, user_id: int, utc_offset: str):
        super().__init__(placeholder="¿Qué día será?", options=_DATE_OPTIONS)
        self.channel_id, self.user_id, self.utc_offset = channel_id, user_id, utc_offset
    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ Este selector pertenece a otra persona.", ephemeral=True); return
        await interaction.response.send_modal(CreateEventModal(self.channel_id, self.user_id, self.utc_offset, self.values[0]))
        try: await interaction.delete_original_response()
        except discord.HTTPException: pass


class DateView(discord.ui.View):
    def __init__(self, channel_id: int, user_id: int, utc_offset: str):
        super().__init__(timeout=300); self.add_item(DateSelect(channel_id, user_id, utc_offset))


class UTCSelect(discord.ui.Select):
    def __init__(self, channel_id: int, user_id: int, page: int):
        self.channel_id, self.user_id, self.page = channel_id, user_id, page
        start = page * 25; options = _UTC_OFFSETS[start:start+25]
        super().__init__(placeholder=f"Selecciona tu UTC · {page+1}/2", options=[discord.SelectOption(label=x, value=x) for x in options], row=0)
    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ Este selector pertenece a otra persona.", ephemeral=True); return
        await interaction.response.edit_message(content=f"🕒 Zona seleccionada: **{self.values[0]}**. Ahora elige el día.", view=DateView(self.channel_id, self.user_id, self.values[0]))


class UTCPageButton(discord.ui.Button):
    def __init__(self, channel_id: int, user_id: int, page: int, label: str):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, row=1)
        self.channel_id, self.user_id, self.page = channel_id, user_id, page
    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ Este selector pertenece a otra persona.", ephemeral=True); return
        await interaction.response.edit_message(view=UTCView(self.channel_id, self.user_id, self.page))


class UTCView(discord.ui.View):
    def __init__(self, channel_id: int, user_id: int, page: int = 0):
        super().__init__(timeout=300)
        page = 0 if page <= 0 else 1
        self.add_item(UTCSelect(channel_id, user_id, page))
        if page == 0: self.add_item(UTCPageButton(channel_id, user_id, 1, "Más UTC"))
        else: self.add_item(UTCPageButton(channel_id, user_id, 0, "UTC anteriores"))


class CreateArchipelagoView(discord.ui.View):
    def __init__(self): super().__init__(timeout=None)
    @discord.ui.button(label="Crear Archipelago", emoji="🎲", style=discord.ButtonStyle.primary, custom_id="darwin:lobby:create")
    async def create(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ Usa esto en un canal de texto.", ephemeral=True); return
        await interaction.response.send_message("🕒 Selecciona tu zona UTC.", view=UTCView(interaction.channel.id, interaction.user.id), ephemeral=True)


@archipelago_group.command(name="create", description="Crea una nueva partida y su hilo")
async def archipelago_create(interaction: discord.Interaction):
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("❌ Usa `/archipelago create` en un canal de texto normal.", ephemeral=True); return
    await interaction.response.send_message("🕒 **Selecciona tu zona UTC.** Después elegirás el día y completarás el formulario.", view=UTCView(interaction.channel.id, interaction.user.id), ephemeral=True)


class RoomConfigModal(discord.ui.Modal, title="Configuración de la sala"):
    def __init__(self, key: str):
        super().__init__(timeout=300); self.key = key
        s = store.room_settings(key)
        self.hint_cost = discord.ui.TextInput(label="Coste de hint (%)", default=str(s["hint_cost"]), max_length=3)
        self.points = discord.ui.TextInput(label="Puntos por check", default=str(s["location_check_points"]), max_length=4)
        self.release = discord.ui.TextInput(label="Release", default=str(s["release_mode"]), placeholder="disabled / enabled / goal / auto", max_length=20)
        self.collect = discord.ui.TextInput(label="Collect", default=str(s["collect_mode"]), placeholder="disabled / enabled / goal / auto", max_length=20)
        self.remaining = discord.ui.TextInput(label="Remaining", default=str(s["remaining_mode"]), placeholder="disabled / enabled / goal", max_length=20)
        for x in (self.hint_cost,self.points,self.release,self.collect,self.remaining): self.add_item(x)
    async def on_submit(self, interaction: discord.Interaction):
        try:
            require_organizer(self.key, interaction.user.id)
            if webhost.load_room(self.key):
                raise StateError("La sala ya fue generada; su configuración quedó cerrada para esta seed.")
            hc, pts = int(str(self.hint_cost.value)), int(str(self.points.value))
            if not 0 <= hc <= 100: raise StateError("Coste de hint debe estar entre 0 y 100.")
            if not 0 <= pts <= 1000: raise StateError("Puntos/check debe estar entre 0 y 1000.")
            saved = store.set_room_settings(self.key, {
                "hint_cost": hc, "location_check_points": pts,
                "release_mode": _normalize_room_mode(str(self.release.value), allow_auto=True),
                "collect_mode": _normalize_room_mode(str(self.collect.value), allow_auto=True),
                "remaining_mode": _normalize_room_mode(str(self.remaining.value), allow_auto=False),
            })
            await interaction.response.defer(ephemeral=True, thinking=True)
            thread, _ = require_thread(interaction)
            await refresh_panel(thread, self.key)
            await interaction.edit_original_response(content=f"✅ Configuración guardada.\n{room_settings_text(saved)}")
        except (StateError, WebHostError, ValueError) as exc:
            if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
            else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class RoomConfigView(discord.ui.View):
    """Ephemeral organizer menu opened from the single Configurar sala button."""

    def __init__(self, key: str):
        super().__init__(timeout=300)
        self.key = key

    @discord.ui.button(label="Editar valores", emoji="⚙️", style=discord.ButtonStyle.primary)
    async def edit_values(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            _thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if key != self.key:
                raise StateError("Este menú pertenece a otra partida.")
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; la configuración está cerrada.")
            await interaction.response.send_modal(RoomConfigModal(key))
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


async def _open_room_config(interaction: discord.Interaction) -> None:
    try:
        _thread, key = require_thread(interaction)
        require_organizer(key, interaction.user.id)
        if webhost.load_room(key):
            raise StateError("La sala ya fue generada; la configuración está cerrada para esta seed.")
        await interaction.response.send_message(
            "⚙️ **Configuración de sala**\n"
            + room_settings_text(store.room_settings(key))
            + "\n\nUsa **Editar valores** para cambiar las opciones de Archipelago.",
            view=RoomConfigView(key),
            ephemeral=True,
        )
    except StateError as exc:
        await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class SessionView(discord.ui.View):
    def __init__(self, can_generate: bool = True):
        super().__init__(timeout=None)
        self.generate.disabled = not can_generate

    @discord.ui.button(label="Generar Archipelago", emoji="🎲", style=discord.ButtonStyle.success, row=0, custom_id="darwin:session:generate")
    async def generate(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await run_generation(thread, key, panel=interaction.message, interaction=interaction, spoiler=False)
        except StateError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)

    @discord.ui.button(label="Revisar archivos", emoji="🔄", style=discord.ButtonStyle.secondary, row=0, custom_id="darwin:session:sync")
    async def sync_files(self, interaction: discord.Interaction, button: discord.ui.Button):
        await review_session_uploads(interaction)

    @discord.ui.button(label="Configurar sala", emoji="⚙️", style=discord.ButtonStyle.secondary, row=0, custom_id="darwin:session:config")
    async def config_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _open_room_config(interaction)

    @discord.ui.button(label="Añadir jugador", emoji="➕", style=discord.ButtonStyle.secondary, row=1, custom_id="darwin:session:add-player")
    async def add_player_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            _thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; no se pueden añadir jugadores a esta seed.")
            await interaction.response.send_message(
                "➕ **Añadir jugador**\nPuedes crear una persona sin Discord o seleccionar una cuenta de Discord.",
                view=AddPlayerView(key),
                ephemeral=True,
            )
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)

    @discord.ui.button(label="Quitar jugador", emoji="👤", style=discord.ButtonStyle.secondary, row=1, custom_id="darwin:session:kick")
    async def kick_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            _thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; la lista está cerrada para esta seed.")
            await interaction.response.send_message(
                "👤 Selecciona a un participante que todavía **no haya enviado YAML ni APWorld**.",
                view=RemoveParticipantView(key),
                ephemeral=True,
            )
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)

    @discord.ui.button(label="Asignar archivos", emoji="📂", style=discord.ButtonStyle.secondary, row=1, custom_id="darwin:session:assign")
    async def assign_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            _thread, key = require_thread(interaction)
            require_organizer(key, interaction.user.id)
            if webhost.load_room(key):
                raise StateError("La sala ya fue generada; las asignaciones están cerradas para esta seed.")
            if not store.yaml_records(key) and not store.apworld_records(key):
                raise StateError("Todavía no hay YAMLs ni APWorlds para asignar.")
            note = ""
            if len(store.yaml_records(key)) > 25 or len(store.apworld_records(key)) > 25:
                note = "\nℹ️ Este menú muestra hasta 25 archivos de cada tipo."
            await interaction.response.send_message(
                "📂 **Asignar / reasignar archivos**\nElige un archivo y después su propietario real." + note,
                view=AssignFilesView(key),
                ephemeral=True,
            )
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class StopGenerationConfirmView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=30)
        self.key = key

    @discord.ui.button(label="Sí, detener", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def confirm_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            require_organizer(self.key, interaction.user.id)
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        stopped = await engine.cancel(self.key)
        if stopped:
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(
                content="⏹️ **Cancelando la generación…** Farol está cerrando el proceso de Archipelago.",
                view=self,
            )
        else:
            await interaction.response.edit_message(
                content="ℹ️ Esa generación ya terminó o ya fue detenida.",
                view=None,
            )
        self.stop()

    @discord.ui.button(label="Seguir generando", emoji="↩️", style=discord.ButtonStyle.secondary)
    async def keep_running(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            require_organizer(self.key, interaction.user.id)
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.edit_message(content="✅ La generación seguirá ejecutándose.", view=None)
        self.stop()


class GenerationProgressView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=None)
        self.key = key

    @discord.ui.button(label="Detener generación", emoji="⏹️", style=discord.ButtonStyle.danger, custom_id="darwin:generation:stop")
    async def stop_generation(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            require_organizer(self.key, interaction.user.id)
        except StateError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        if not engine.is_generating(self.key):
            await interaction.response.send_message("ℹ️ No hay una generación activa para detener.", ephemeral=True)
            return
        await interaction.response.send_message(
            "⚠️ ¿Seguro que quieres detener esta generación? Los YAML y APWorld guardados **no se borrarán**.",
            view=StopGenerationConfirmView(self.key),
            ephemeral=True,
        )


class ProgressController:
    def __init__(self, message: discord.Message, key: str, thread: discord.Thread | None = None):
        self.message, self.key = message, key
        self.thread = thread
        self.percent = 3
        self.label = "Iniciando"
        self.done = False
        self.last_sent_percent = -1
        self.last_sent_label = None
        self.view = GenerationProgressView(key)
        _event_generation_progress[key] = (self.percent, self.label)
        self.task = asyncio.create_task(self._worker())

    async def set(self, percent: int, label: str):
        # El porcentaje representa fases reales de Farol/Archipelago. No lo
        # infles de forma artificial: en multis grandes una fase puede durar
        # horas y mostrar 92% cuando Generate.py sigue en la fase principal es
        # engañoso.
        # Generation's own 100% is followed by upload and room startup. Keep
        # those stages visibly pending until connection details are available.
        self.percent = max(self.percent, min(99, percent))
        self.label = label
        _event_generation_progress[self.key] = (self.percent, self.label)

    async def _worker(self):
        while not self.done:
            displayed = self.percent
            # Actualiza también cuando cambia solo el texto. Antes, al llegar al
            # 92% artificial, el mensaje dejaba de editarse y podía quedarse
            # mostrando "5 min" aunque hubieran pasado horas.
            if displayed != self.last_sent_percent or self.label != self.last_sent_label:
                try:
                    await self.message.edit(embed=progress_embed(self.key, displayed, self.label), view=self.view)
                except discord.HTTPException:
                    pass
                if self.thread is not None:
                    await refresh_event_card(self.thread, self.key)
                self.last_sent_percent = displayed
                self.last_sent_label = self.label
            await asyncio.sleep(4.5)

    async def finish(self):
        if self.done:
            return
        self.done = True
        _event_generation_progress.pop(self.key, None)
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        if self.thread is not None and store.exists(self.key) and not store.is_deleted(self.key):
            await refresh_event_card(self.thread, self.key)


_generation_starting: set[str] = set()
_generation_tasks: dict[str, asyncio.Task] = {}


async def run_generation(thread: discord.Thread, key: str, *, panel: discord.Message | None, interaction: discord.Interaction | None, race: bool=False, spoiler: bool=True, seed: int | None=None):
    # engine.is_generating() solo es True cuando engine.generate() ya arrancó; esta marca cubre la
    # ventana previa (reconciliar, crear panel...) en la que un doble clic pasaba la guarda.
    if key in _cleaning_sessions or store.is_deleted(key) or not store.exists(key):
        if interaction: await interaction.followup.send("❌ La sesión se está eliminando o ya no existe.", ephemeral=True)
        return
    if key in _generation_starting or engine.is_generating(key):
        if interaction: await interaction.followup.send("⏳ Ya hay una generación en curso en este Archi.", ephemeral=True)
        return
    _generation_starting.add(key)
    log.info("Solicitud de generación para %s; comprobando los archivos de la partida.", key)
    _hint_catalog_failures.pop(key, None)
    old_catalog_task = hint_catalog_tasks.pop(key, None)
    task = asyncio.current_task()
    if task is not None:
        _generation_tasks[key] = task
    try:
        if old_catalog_task is not None and not old_catalog_task.done():
            old_catalog_task.cancel()
            await asyncio.gather(old_catalog_task, return_exceptions=True)
        await _run_generation(thread, key, panel=panel, interaction=interaction, race=race, spoiler=spoiler, seed=seed)
    finally:
        _generation_starting.discard(key)
        store.unfreeze_inputs(key)
        if _generation_tasks.get(key) is task:
            _generation_tasks.pop(key, None)


async def _run_generation(thread: discord.Thread, key: str, *, panel: discord.Message | None, interaction: discord.Interaction | None, race: bool=False, spoiler: bool=True, seed: int | None=None):
    require_organizer(key, interaction.user.id if interaction else (store.event(key) or {}).get("creator_user_id", 0))
    if webhost.load_room(key) is None:
        # A later upload can advance the live cursor past a missed earlier one.
        # Re-read message metadata before deciding that a participant is missing.
        await recover_session_history(thread, key, full_scan=True, strict=True)
    removed_y, removed_a = await reconcile_linked_uploads(thread, key)
    if removed_y or removed_a:
        await thread.send(f"🧹 Detecté archivos cuyo mensaje original fue borrado: {removed_y} YAML / {removed_a} APWorld. No se usarán.")
    if not store.yaml_records(key):
        if interaction: await interaction.followup.send("❌ No hay YAMLs cargados.", ephemeral=True)
        return
    input_status = session_input_status(key)
    if input_status.missing_messages:
        await refresh_panel(thread, key)
        detail = "\n".join(f"• {item}" for item in input_status.missing_messages[:12])
        if interaction:
            await interaction.followup.send(
                "❌ Todavía faltan archivos antes de generar:\n" + detail,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return
    panel = await generation_panel(thread, key, panel)
    pc = ProgressController(panel, key, thread)
    async def progress(p: int, label: str): await pc.set(p, label)
    try:
        result = await engine.generate(key, race=race, spoiler=spoiler, seed=seed, progress=progress)
        # Keep inputs stable through upload/room creation after the engine's
        # own generation lock has been released.
        store.freeze_inputs(key)
        await pc.set(98, "Subiendo a archipelago.gg")
        room = None
        tracker = None
        if config.archipelago_auto_host:
            room = await upload_room_or_wait(key, result.archive)
            await prepare_hosted_room(thread, key, room)
            try: tracker = await webhost.get_tracker_url(key)
            except WebHostError as exc: log.warning("Tracker aún no disponible para %s: %s", key, exc)
        if tracker: store.set_ui(key, tracker_url=tracker)
        await pc.finish()
        if room:
            store.set_ui(key, room_controls_version=2)
            total_locations = _seed_total_locations(key)
            store.set_completion_state(
                key,
                total_locations=total_locations or 0,
                sent_count=0,
                announced=False,
            )
        try:
            await panel.edit(embed=session_embed(key), view=None if room else SessionView(can_generate=True), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            # Deleting the old panel or denying its edit does not undo a seed or
            # a hosted room. The starter card and public ready notice still work.
            log.warning("La generación de %s terminó, pero no pude actualizar su panel.", key)
        if not result.hint_catalog_ready and result.hint_catalog_error:
            log.warning("Hint catalog unavailable for %s: %s", key, result.hint_catalog_error)
            try:
                await thread.send(
                    "⚠️ La seed es válida, pero Farol no pudo preparar el catálogo de `/hint`. "
                    "La generación no se descartó; `/hint` volverá a intentar construirlo cuando se use."
                )
            except discord.HTTPException:
                pass
        if room:
            await announce_room_ready(thread, key)
            if interaction:
                text = (f"✅ Generación completa en {result.elapsed_seconds:.1f}s · {result.attempts} intento(s)."
                        if room.address else "⏳ Seed generada y sala creada; esperando un puerto. Farol avisará cuando esté lista.")
                try:
                    await interaction.followup.send(text, ephemeral=True)
                except discord.HTTPException:
                    log.warning("La generación de %s terminó, pero su interacción ya no está disponible.", key)
        else:
            if interaction:
                try:
                    await interaction.followup.send(f"✅ Seed local generada: `{result.archive.name}`. Usa `/seed host`.", ephemeral=True)
                except discord.HTTPException:
                    log.warning("La seed local de %s está generada, pero su interacción ya no está disponible.", key)
    except GenerationCancelled as exc:
        await pc.finish()
        log.info("Generation cancelled by organizer for %s", key)
        stopped_embed = discord.Embed(
            title="⏹️ Generación detenida",
            description=(
                "El proceso de Archipelago fue detenido por el organizador. "
                "Los YAML y APWorld de esta sesión siguen guardados; puedes corregir algo o volver a generar cuando quieras."
            ),
            color=discord.Color.orange(),
        )
        try:
            await panel.edit(embed=stopped_embed, view=SessionView(can_generate=True))
        except discord.HTTPException:
            pass
        if interaction:
            try:
                await interaction.followup.send("⏹️ Generación detenida.", ephemeral=True)
            except discord.HTTPException:
                pass
    except (GenerationError, WebHostError, StateError) as exc:
        await pc.finish()
        log.warning("Generation/host failed for %s: %s", key, exc)
        err = discord.Embed(title="❌ No se pudo completar la generación", description=str(exc)[:4000], color=discord.Color.red())
        try: await panel.edit(embed=err, view=SessionView(can_generate=True))
        except discord.HTTPException: pass
        if isinstance(exc, GenerationError) and exc.log_path and exc.log_path.is_file():
            try: await thread.send("📎 **generation_error.log** — diagnóstico completo de Archipelago.", file=discord.File(exc.log_path, filename="generation_error.log"))
            except discord.HTTPException: pass
        if interaction:
            try: await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            except discord.HTTPException: pass
    except Exception as exc:
        await pc.finish()
        log.exception("Unexpected generation error")
        path = store.generation_log_path(key)
        path.write_text(traceback.format_exc(), encoding="utf-8")
        try: await panel.edit(embed=discord.Embed(title="❌ Error inesperado", description=str(exc)[:3000], color=discord.Color.red()), view=SessionView(can_generate=True))
        except discord.HTTPException: pass
        try: await thread.send("📎 Error inesperado completo:", file=discord.File(path, filename="generation_error.log"))
        except discord.HTTPException: pass
    finally:
        # Also clear the starter-card progress if session/file removal cancels
        # the task while uploading or waiting for the room to acquire a port.
        await pc.finish()


async def _autocomplete_local(interaction: discord.Interaction, current: str, kind: str) -> list[app_commands.Choice[str]]:
    names = await asyncio.to_thread(list_local_imports, config.data_dir / "imports", kind=kind)
    folded = current.casefold()
    selected = [n for n in names if folded in n.casefold()][:25]
    return [app_commands.Choice(name=n[:100], value=n) for n in selected]


@seed_group.command(name="import-url", description="Importa un YAML grande desde una URL pública/directa")
@app_commands.describe(url="Enlace directo/raw al YAML")
async def seed_import_url(interaction: discord.Interaction, url: str):
    try:
        thread, key = require_thread(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        dl = await download_file(url, max_bytes=config.max_yaml_bytes, kind="yaml")
        name = await add_yaml_bytes(thread, key, filename=dl.filename, content=dl.content, uploader_id=interaction.user.id)
        await refresh_panel(thread, key)
        await interaction.edit_original_response(content=f"✅ YAML importado: `{name}`")
    except (StateError, IngestError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@seed_group.command(name="import-local", description="Importa un YAML desde data/imports (incluye subcarpetas)")
async def seed_import_local(interaction: discord.Interaction, archivo: str):
    try:
        thread, key = require_thread(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        p = resolve_local_import(config.data_dir / "imports", archivo)
        if p.stat().st_size > config.max_yaml_bytes: raise IngestError(f"El YAML supera {config.max_yaml_bytes // (1024*1024)} MB.")
        content = await asyncio.to_thread(p.read_bytes)
        name = await add_yaml_bytes(thread, key, filename=p.name, content=content, uploader_id=interaction.user.id)
        await refresh_panel(thread, key)
        await interaction.edit_original_response(content=f"✅ YAML local importado: `{name}`")
    except (StateError, IngestError, OSError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@seed_import_local.autocomplete("archivo")
async def seed_local_ac(interaction: discord.Interaction, current: str): return await _autocomplete_local(interaction, current, "yaml")


@apworld_group.command(name="import-url", description="Importa un APWorld grande desde GitHub/Release o una URL pública")
@app_commands.describe(url="URL del .apworld, blob/raw o página de Release", selector="Opcional si el Release tiene varios assets")
async def apworld_import_url(interaction: discord.Interaction, url: str, selector: str | None = None):
    try:
        thread, key = require_thread(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        dl = await download_file(url, max_bytes=config.max_apworld_import_bytes, kind="apworld", selector=selector)
        name, warnings = await add_apworld_bytes(thread, key, filename=dl.filename, content=dl.content, uploader_id=interaction.user.id, imported=True)
        await refresh_panel(thread, key)
        note = "\n" + "\n".join(f"⚠️ {w}" for w in warnings[:4]) if warnings else ""
        await interaction.edit_original_response(content=f"✅ APWorld importado: `{name}`{note}")
    except (StateError, IngestError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@apworld_group.command(name="import-local", description="Importa .apworld/.zip desde data/imports y subcarpetas")
async def apworld_import_local(interaction: discord.Interaction, archivo: str):
    try:
        thread, key = require_thread(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        p = resolve_local_import(config.data_dir / "imports", archivo)
        if p.stat().st_size > config.max_apworld_import_bytes: raise IngestError("El archivo supera MAX_APWORLD_IMPORT_MB.")
        content = await asyncio.to_thread(p.read_bytes)
        name, warnings = await add_apworld_bytes(thread, key, filename=p.name, content=content, uploader_id=interaction.user.id, imported=True)
        await refresh_panel(thread, key)
        note = "\n" + "\n".join(f"⚠️ {w}" for w in warnings[:4]) if warnings else ""
        await interaction.edit_original_response(content=f"✅ APWorld local importado: `{name}`{note}")
    except (StateError, IngestError, OSError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@apworld_import_local.autocomplete("archivo")
async def apworld_local_ac(interaction: discord.Interaction, current: str): return await _autocomplete_local(interaction, current, "apworld")


async def _add_seed_attachments(interaction: discord.Interaction, attachments: list[discord.Attachment]):
    try:
        thread, key = require_thread(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        added: list[str] = []; errors: list[str] = []
        for att in attachments:
            if att is None: continue
            try:
                data = await att.read()
                added.append(await add_yaml_bytes(thread, key, filename=att.filename, content=data, uploader_id=interaction.user.id))
            except Exception as exc: errors.append(f"`{att.filename}`: {exc}")
        await refresh_panel(thread, key)
        text = ("✅ " + ", ".join(f"`{x}`" for x in added)) if added else ""
        if errors: text += ("\n" if text else "") + "⚠️ " + "\n⚠️ ".join(errors[:8])
        await interaction.edit_original_response(content=text or "No se agregó ningún archivo.")
    except StateError as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@seed_group.command(name="add", description="Agrega hasta 10 YAMLs a esta sesión")
async def seed_add(interaction: discord.Interaction, archivo1: discord.Attachment, archivo2: discord.Attachment | None=None, archivo3: discord.Attachment | None=None, archivo4: discord.Attachment | None=None, archivo5: discord.Attachment | None=None, archivo6: discord.Attachment | None=None, archivo7: discord.Attachment | None=None, archivo8: discord.Attachment | None=None, archivo9: discord.Attachment | None=None, archivo10: discord.Attachment | None=None):
    await _add_seed_attachments(interaction, [x for x in (archivo1,archivo2,archivo3,archivo4,archivo5,archivo6,archivo7,archivo8,archivo9,archivo10) if x])


@apworld_group.command(name="add", description="Agrega hasta 10 .apworld a esta sesión")
async def apworld_add(interaction: discord.Interaction, archivo1: discord.Attachment, archivo2: discord.Attachment | None=None, archivo3: discord.Attachment | None=None, archivo4: discord.Attachment | None=None, archivo5: discord.Attachment | None=None, archivo6: discord.Attachment | None=None, archivo7: discord.Attachment | None=None, archivo8: discord.Attachment | None=None, archivo9: discord.Attachment | None=None, archivo10: discord.Attachment | None=None):
    try:
        thread, key = require_thread(interaction)
        await interaction.response.defer(ephemeral=True, thinking=True)
        added=[]; errors=[]; warnings=[]
        for att in (archivo1,archivo2,archivo3,archivo4,archivo5,archivo6,archivo7,archivo8,archivo9,archivo10):
            if not att: continue
            try:
                data = await att.read()
                name, warns = await add_apworld_bytes(thread, key, filename=att.filename, content=data, uploader_id=interaction.user.id)
                added.append(name); warnings.extend(warns)
            except Exception as exc: errors.append(f"`{att.filename}`: {exc}")
        await refresh_panel(thread, key)
        text=("✅ "+", ".join(f"`{x}`" for x in added)) if added else ""
        if warnings: text += "\n" + "\n".join(f"⚠️ {w}" for w in warnings[:4])
        if errors: text += ("\n" if text else "") + "⚠️ " + "\n⚠️ ".join(errors[:8])
        await interaction.edit_original_response(content=text or "No se agregó ningún archivo.")
    except StateError as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@seed_group.command(name="list", description="Muestra los YAMLs de esta sesión")
async def seed_list(interaction: discord.Interaction):
    try:
        _thread,key=require_thread(interaction)
        lines=[]
        for rec in store.yaml_records(key):
            slots=", ".join(rec.slots) or "sin nombre"
            lines.append(f"• `{rec.filename}` → {slots}" + (f" · <@{rec.uploader_id}>" if rec.uploader_id else ""))
        await interaction.response.send_message(_truncate(lines, 1800, "No hay YAMLs."), ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@apworld_group.command(name="list", description="Muestra los APWorlds de esta sesión")
async def apworld_list(interaction: discord.Interaction):
    try:
        _thread,key=require_thread(interaction)
        lines=[]
        for rec in store.apworld_records(key):
            detail=rec.game or rec.package_root or "sin metadata"
            if rec.world_version: detail += f" v{rec.world_version}"
            lines.append(f"• `{rec.filename}` → {detail}" + (f" · <@{rec.uploader_id}>" if rec.uploader_id else ""))
        await interaction.response.send_message(_truncate(lines, 1800, "No hay APWorlds."), ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


async def _file_choices(interaction: discord.Interaction, current: str, kind: str):
    try: _t,key=require_thread(interaction)
    except StateError: return []
    records=store.yaml_records(key) if kind=="yaml" else store.apworld_records(key)
    f=current.casefold(); return [app_commands.Choice(name=r.filename[:100], value=r.filename) for r in records if f in r.filename.casefold()][:25]


@seed_group.command(name="remove", description="Quita un YAML de la sesión")
async def seed_remove(interaction: discord.Interaction, archivo: str):
    try:
        thread,key=require_thread(interaction)
        ok=await store.remove_input(key,"yaml",archivo,requester_id=interaction.user.id,organizer=is_organizer(key,interaction.user.id))
        if ok: await invalidate_remote_room(key); await refresh_panel(thread,key)
        await interaction.response.send_message("✅ YAML eliminado." if ok else "ℹ️ No encuentro ese YAML.",ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)
@seed_remove.autocomplete("archivo")
async def seed_remove_ac(interaction: discord.Interaction,current:str): return await _file_choices(interaction,current,"yaml")


@apworld_group.command(name="remove", description="Quita un APWorld de la sesión")
async def apworld_remove(interaction: discord.Interaction, archivo: str):
    try:
        thread,key=require_thread(interaction)
        ok=await store.remove_input(key,"apworld",archivo,requester_id=interaction.user.id,organizer=is_organizer(key,interaction.user.id))
        if ok: await invalidate_remote_room(key); await refresh_panel(thread,key)
        await interaction.response.send_message("✅ APWorld eliminado." if ok else "ℹ️ No encuentro ese APWorld.",ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)
@apworld_remove.autocomplete("archivo")
async def apworld_remove_ac(interaction: discord.Interaction,current:str): return await _file_choices(interaction,current,"apworld")


@seed_group.command(name="clear", description="Borra tus archivos; el organizador borra todos los de la sesión")
async def seed_clear(interaction: discord.Interaction):
    try:
        thread,key=require_thread(interaction)
        y,a=await store.clear_inputs(key,requester_id=interaction.user.id,organizer=is_organizer(key,interaction.user.id))
        if y or a: await invalidate_remote_room(key); await refresh_panel(thread,key)
        await interaction.response.send_message(f"🧹 Eliminados: **{y} YAML / {a} APWorld**.",ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


@seed_group.command(name="link", description="Enlaza un slot YAML con un usuario de Discord")
async def seed_link(interaction: discord.Interaction, slot: str, usuario: discord.Member):
    try:
        _thread,key=require_thread(interaction); require_organizer(key,interaction.user.id)
        real=store.link_slot(key,slot,usuario.id)
        await interaction.response.send_message(f"✅ `{real}` → {usuario.mention}",ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


async def _slot_choices(interaction: discord.Interaction,current:str, *, all_for_organizer: bool=False):
    try: _t,key=require_thread(interaction)
    except StateError: return []
    slots=store.slot_names(key) if (all_for_organizer and is_organizer(key,interaction.user.id)) else store.slots_for_owner(key,interaction.user.id)
    f=current.casefold(); return [app_commands.Choice(name=s,value=s) for s in slots if f in s.casefold()][:25]
@seed_link.autocomplete("slot")
async def link_slot_ac(interaction:discord.Interaction,current:str):
    try:_t,key=require_thread(interaction)
    except StateError:return []
    f=current.casefold(); return [app_commands.Choice(name=s,value=s) for s in store.slot_names(key) if f in s.casefold()][:25]


@seed_group.command(name="generate", description="Genera la seed; modo rápido sin spoiler por defecto")
async def seed_generate(interaction: discord.Interaction, race: bool=False, spoiler: bool=False, seed: int | None=None):
    try:
        thread,key=require_thread(interaction); require_organizer(key,interaction.user.id)
        await interaction.response.defer(ephemeral=True)
        panel=await get_or_create_panel(thread,key)
        await run_generation(thread,key,panel=panel,interaction=interaction,race=race,spoiler=spoiler,seed=seed)
    except StateError as exc:
        if interaction.response.is_done(): await interaction.followup.send(f"❌ {exc}",ephemeral=True)
        else: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


@seed_group.command(name="stop", description="Detiene la generación actual de este Archi")
async def seed_stop(interaction: discord.Interaction):
    try:
        _thread, key = require_thread(interaction)
        require_organizer(key, interaction.user.id)
        await interaction.response.defer(ephemeral=True)
        stopped = await engine.cancel(key)
        if stopped:
            await interaction.followup.send(
                "⏹️ Cancelación solicitada. Farol está cerrando el proceso de Archipelago; tus YAML/APWorld no se borrarán.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send("ℹ️ No hay una generación activa en este Archi.", ephemeral=True)
    except StateError as exc:
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


async def host_existing(thread: discord.Thread,key:str)->tuple[Any,str|None]:
    if key in _cleaning_sessions or store.is_deleted(key) or not store.exists(key):
        raise StateError("La sesión se está eliminando o ya no existe.")
    if key in _generation_starting or engine.is_generating(key):
        raise StateError("Ya hay una generación o subida en curso en este Archi.")
    archive=store.generated_archive(key)
    if not archive: raise StateError("No hay un ZIP generado. Usa `/seed generate` primero.")
    _generation_starting.add(key)
    store.freeze_inputs(key)
    task = asyncio.current_task()
    if task is not None:
        _generation_tasks[key] = task
    _event_generation_progress[key] = (98, "Subiendo a archipelago.gg e iniciando la sala")
    try:
        await refresh_event_card(thread, key)
        room=await upload_room_or_wait(key,archive)
        await prepare_hosted_room(thread,key,room)
        tracker=None
        try: tracker=await webhost.get_tracker_url(key)
        except WebHostError: pass
        if tracker: store.set_ui(key,tracker_url=tracker)
        try:
            await refresh_panel(thread,key)
        except discord.HTTPException:
            log.warning("La sala de %s está creada, pero no pude actualizar su panel.", key)
        await announce_room_ready(thread,key)
        return room,tracker
    finally:
        _event_generation_progress.pop(key, None)
        _generation_starting.discard(key)
        store.unfreeze_inputs(key)
        if _generation_tasks.get(key) is task:
            _generation_tasks.pop(key, None)
        if store.exists(key) and not store.is_deleted(key):
            await refresh_event_card(thread, key)


@seed_group.command(name="host", description="Sube el último ZIP generado y crea una sala oficial")
async def seed_host(interaction:discord.Interaction):
    try:
        thread,key=require_thread(interaction); require_organizer(key,interaction.user.id)
        await interaction.response.defer(ephemeral=True,thinking=True)
        room,tracker=await host_existing(thread,key)
        text = f"✅ Sala: {room.room_url}" if room.address else f"⏳ Sala creada; esperando un puerto: {room.room_url}\nDarwin avisará cuando esté lista."
        try:
            await interaction.edit_original_response(content=text+(f"\nTracker: {tracker}" if tracker else ""))
        except discord.HTTPException:
            log.warning("La sala de %s está creada, pero su interacción ya no está disponible.", key)
    except (StateError,WebHostError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


@seed_group.command(name="room",description="Muestra la sala y tracker oficiales de este hilo")
async def seed_room(interaction:discord.Interaction):
    try:
        _t,key=require_thread(interaction); room=webhost.load_room(key)
        if not room: raise StateError("No hay una sala oficial asociada a este hilo.")
        tracker=store.ui(key).get("tracker_url")
        if not tracker:
            try: tracker=await webhost.get_tracker_url(key)
            except WebHostError: pass
        current = webhost.load_room(key)
        if key in _cleaning_sessions or current is None or current.room_url != room.room_url:
            raise StateError("La sala cambió o la sesión volvió a preparación. Vuelve a consultar su panel.")
        if tracker:
            store.set_ui(key, tracker_url=tracker)
        await interaction.response.send_message(f"🌐 {room.room_url}\n🖥️ `{room.address}`"+(f"\n📊 {tracker}" if tracker else ""),ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


@seed_group.command(name="close",description="Archiva este hilo de partida")
async def seed_close(interaction:discord.Interaction):
    try:
        thread,key=require_thread(interaction); require_organizer(key,interaction.user.id)
        await interaction.response.send_message("📦 Cerrando y archivando la partida…",ephemeral=True)
        store.close(key)
        _recent_hints.pop(key, None)
        _hint_catalog_failures.pop(key, None)
        for mapping in (room_monitor_tasks, hint_catalog_tasks):
            task=mapping.pop(key,None)
            if task: task.cancel()
        await thread.edit(archived=True,locked=False,reason="Partida cerrada por el organizador")
    except (StateError,discord.HTTPException) as exc:
        if not interaction.response.is_done(): await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


@app_commands.command(name="console",description="Ejecuta un comando de administrador en la consola oficial de esta sala")
async def console_command(interaction:discord.Interaction,comando:str):
    try:
        _t,key=require_thread(interaction); require_organizer(key,interaction.user.id)
        command=comando.strip()
        if not command or "\n" in command or "\r" in command: raise StateError("Comando inválido.")
        if command.startswith("!"): raise StateError("La consola usa comandos de servidor `/...`, no comandos de cliente `!...`.")
        if not command.startswith("/"): command="/"+command
        await interaction.response.defer(ephemeral=True,thinking=True)
        await webhost.send_room_command(key,command)
        await interaction.edit_original_response(content=f"✅ Comando enviado: `{command[:300]}`")
    except (StateError,WebHostError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)
bot.tree.add_command(console_command)


HINT_AUTOCOMPLETE_WAIT_SECONDS = 1.5
HINT_CATALOG_RETRY_SECONDS = 30.0
_hint_catalog_failures: dict[str, tuple[float, str]] = {}


async def ensure_hint_catalog(key: str, *, force: bool = False) -> asyncio.Task | None:
    if not force and engine.hint_catalog(key) is not None:
        return None
    if key in _cleaning_sessions or engine.is_generating(key) or not store.exists(key) or store.is_deleted(key):
        return None
    task = hint_catalog_tasks.get(key)
    if task is not None and not task.done():
        return task
    failure = _hint_catalog_failures.get(key)
    if not force and failure is not None and time.monotonic() < failure[0]:
        return None
    archive = store.generated_archive(key)
    if archive is None:
        return None
    source_generation = store.load(key).get("generation")

    async def worker():
        try:
            catalog = (await engine.build_hint_catalog(key, archive, force=True) if force
                       else await engine.build_hint_catalog(key, archive))
            _hint_catalog_failures.pop(key, None)
            return catalog
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if (store.exists(key) and not store.is_deleted(key)
                    and store.load(key).get("generation") == source_generation):
                _hint_catalog_failures[key] = (time.monotonic() + HINT_CATALOG_RETRY_SECONDS, str(exc))
            log.exception("Hint catalog rebuild failed for %s", key)
            return None

    task = asyncio.create_task(worker(), name=f"hint-catalog-{key}")
    hint_catalog_tasks[key] = task
    return task


async def hint_slot_ac(interaction:discord.Interaction,current:str): return await _slot_choices(interaction,current)
async def hint_item_ac(interaction:discord.Interaction,current:str):
    try:_t,key=require_thread(interaction)
    except StateError:return []
    slot=None
    try:
        # discord.py exposes namespace for already selected autocomplete args.
        slot=getattr(interaction.namespace,"slot",None)
    except Exception: pass
    owned=store.slots_for_owner(key,interaction.user.id)
    if not isinstance(slot, str): return []
    slot=next((name for name in owned if name.casefold()==slot.strip().casefold()),None)
    if not slot:return []
    catalog=engine.hint_catalog(key)
    if catalog is None:
        task=await ensure_hint_catalog(key)
        if task is not None:
            try:
                # Autocomplete has a short Discord deadline. A slow build keeps
                # running and serves the next request instead of being cancelled.
                await asyncio.wait_for(asyncio.shield(task),timeout=HINT_AUTOCOMPLETE_WAIT_SECONDS)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                return []
        catalog=engine.hint_catalog(key)
        if catalog is None:return []
    entry=(catalog.get("slots") or {}).get(slot)
    if not isinstance(entry,dict):
        for name,value in (catalog.get("slots") or {}).items():
            if str(name).casefold()==str(slot).casefold(): entry=value; break
    if not isinstance(entry,dict):return []
    items=entry.get("items") or entry.get("fallback_items") or []
    if not items: items=(catalog.get("games") or {}).get(entry.get("game"),[])
    f=current.casefold(); choices=[]; seen=set()
    for item in items:
        if not isinstance(item,dict):continue
        name=str(item.get("name") or "").strip()
        if not name or name.casefold() in seen or (f and f not in name.casefold()):continue
        seen.add(name.casefold()); cat=str(item.get("category") or "filler"); emoji,label=_CATEGORY_META.get(cat,("⚪","Filler"))
        choices.append(app_commands.Choice(name=f"{emoji} {name}"[:100],value=name[:100]))
        if len(choices)>=25:break
    return choices


@app_commands.command(name="hint",description="Pide un hint con una conexión temporal; no deja un bot conectado")
@app_commands.autocomplete(slot=hint_slot_ac,item=hint_item_ac)
@app_commands.describe(slot="Jugador al que pertenece el hint (obligatorio)", item="Objeto que quieres localizar")
async def hint_command(interaction:discord.Interaction,slot:str,item:str):
    try:
        _thread,key=require_thread(interaction); owned=store.slots_for_owner(key,interaction.user.id)
        if not owned: raise StateError("No tienes ningún slot enlazado. El organizador puede usar `/seed link`.")
        match=next((s for s in owned if s.casefold()==slot.casefold()),None)
        if not match: raise StateError("Solo puedes pedir hints desde tus propios slots.")
        room=webhost.load_room(key)
        if not room or not room.address: raise StateError("La sala oficial todavía no está lista.")
        await interaction.response.defer(ephemeral=True,thinking=True)
        result=await ap_client.run(address=room.address,slot=match,command=f"!hint {item}",timeout=16,response_wait=3.5)
        if result.hints:
            h=result.hints[-1]
            status=f" · {h.status}" if h.status else ""
            text=(f"🔎 **{h.item}**\n📍 **{h.location}**\n🌍 Mundo de **{h.finding_slot}**{status}")
            if result.hint_points is not None and result.hint_cost is not None:
                text+=f"\n💠 Puntos: **{result.hint_points}** · coste: **{result.hint_cost}**"
        else:
            useful=[re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]","",x) for x in result.lines]
            text="\n".join(useful[-6:]) or "Archipelago no devolvió un hint para ese item."
        await interaction.edit_original_response(content=text[:1900])
    except (StateError,APClientError) as exc:
        if interaction.response.is_done(): await interaction.edit_original_response(content=f"❌ {exc}")
        else: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)
bot.tree.add_command(hint_command)


@seed_group.command(name="hints", description="Reconstruye la lista de objetos de /hint para esta partida")
async def seed_hints(interaction: discord.Interaction):
    try:
        _thread, key = require_thread(interaction)
        require_organizer(key, interaction.user.id)
        if engine.is_generating(key) or key in _generation_starting:
            raise StateError("Espera a que termine la generación para preparar los objetos de /hint.")
        if store.generated_archive(key) is None:
            raise StateError("No encuentro el ZIP generado de esta partida. Revisa que conservas su carpeta data original; no crees otra sala para repararlo.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        task = await ensure_hint_catalog(key, force=True)
        rebuilt = await asyncio.shield(task) if task is not None else None
        catalog = engine.hint_catalog(key)
        if rebuilt is None or catalog is None:
            raise StateError("No pude preparar los objetos de /hint. El diagnóstico está en CMD / Consola; la sala sigue guardada.")
        slots = catalog.get("slots", {})
        await interaction.followup.send(
            f"✅ Lista de objetos preparada para **{len(slots)} slot(s)**. Usa `/hint slot:tu_jugador item:objeto`.",
            ephemeral=True,
        )
    except StateError as exc:
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


class ReleaseConfirmView(discord.ui.View):
    def __init__(self,requester_id:int,key:str,slot:str):
        super().__init__(timeout=60); self.requester_id=requester_id; self.key=key; self.slot=slot
    @discord.ui.button(label="Confirmar release",emoji="🏖️",style=discord.ButtonStyle.danger)
    async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
        if interaction.user.id!=self.requester_id:
            await interaction.response.send_message("❌ Esta confirmación pertenece a otra persona.",ephemeral=True);return
        try:
            room=webhost.load_room(self.key)
            if not room or not room.room_url: raise StateError("La sala no está lista.")
            await interaction.response.defer(ephemeral=True,thinking=True)
            # Release must be executed from the server console.  Connecting as the
            # target slot and sending !release obeys release_mode and therefore
            # fails for non-goal players when the room uses goal/auto permissions.
            # Farol owns the WebHost room, so use the owner-only console instead.
            if any(ch in self.slot for ch in ("\n", "\r", "\x00")):
                raise StateError("El nombre del slot no es válido para release.")
            pending_key=(self.key,self.slot.casefold())
            pending_release_actors[pending_key]=(
                interaction.user.id,
                asyncio.get_running_loop().time()+45,
            )
            try:
                await webhost.send_room_command(self.key,f"/release {self.slot}")
            except Exception:
                pending_release_actors.pop(pending_key,None)
                raise
            await interaction.edit_original_response(
                content=f"✅ Release enviado desde la consola del host para **{self.slot}**.",
                view=None,
            )
        except (StateError,APClientError,WebHostError) as exc: await interaction.edit_original_response(content=f"❌ {exc}",view=None)
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.secondary)
    async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
        if interaction.user.id==self.requester_id: await interaction.response.edit_message(content="↩️ Release cancelado.",view=None)


async def release_slot_ac(interaction:discord.Interaction,current:str):return await _slot_choices(interaction,current,all_for_organizer=True)
@app_commands.command(name="release",description="Hace release de un slot; el organizador puede elegir cualquier slot")
@app_commands.autocomplete(slot=release_slot_ac)
async def release_command(interaction:discord.Interaction,slot:str):
    try:
        _t,key=require_thread(interaction)
        allowed=store.slot_names(key) if is_organizer(key,interaction.user.id) else store.slots_for_owner(key,interaction.user.id)
        match=next((s for s in allowed if s.casefold()==slot.casefold()),None)
        if not match: raise StateError("No tienes permiso para hacer release de ese slot.")
        await interaction.response.send_message(f"🏖️ ¿Confirmas el release de **{match}**?\nEsto puede enviar los objetos restantes aunque no haya completado goal.",view=ReleaseConfirmView(interaction.user.id,key,match),ephemeral=True)
    except StateError as exc: await interaction.response.send_message(f"❌ {exc}",ephemeral=True)
bot.tree.add_command(release_command)


@rom_group.command(name="status",description="Detecta ROM/BIOS/archivos locales requeridos por los worlds de esta sesión")
async def rom_status(interaction:discord.Interaction):
    try:
        _thread,key=require_thread(interaction)
        await interaction.response.defer(ephemeral=True,thinking=True)
        # Isolated auxiliary user/world directory; never touches generated outputs.
        base=store.session_dir(key)/"romscan"
        import shutil
        shutil.rmtree(base,ignore_errors=True); world_dir=base/"worlds"; world_dir.mkdir(parents=True)
        stems=[]
        for rec in store.apworld_records(key):
            name=f"{rec.package_root}.apworld" if rec.package_root else rec.filename
            shutil.copy2(store.apworld_path(key,rec.filename),world_dir/name); stems.append(Path(name).stem)
        games=[]
        for game in store.player_games(key).values():
            for part in game.split(" / "):
                if part and part!="…" and part not in games:games.append(part)
        cmd=[sys.executable,str(ROOT/"rom_requirements_runner.py"),"--archipelago-dir",str(config.archipelago_dir),"--user-dir",str(base)]
        for g in games:cmd += ["--game",g]
        for s in stems:cmd += ["--override-world",s]
        env=os.environ.copy();env.update({"PYTHONUTF8":"1","PYTHONIOENCODING":"utf-8","PYTHONUNBUFFERED":"1"})
        proc=await asyncio.create_subprocess_exec(*cmd,cwd=str(ROOT),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,env=env,limit=8*1024*1024)
        out,err=await asyncio.wait_for(proc.communicate(),timeout=60)
        if proc.returncode!=0:raise StateError("No pude inspeccionar los requisitos: "+err.decode("utf-8",errors="replace")[-1200:])
        payload=json.loads(out.decode("utf-8"));lines=[]
        for game,reqs in payload.items():
            if reqs:
                lines.append(f"**{game}**")
                for r in reqs:lines.append(f"• {r['kind']}: `{r['field']}`"+(f" — {r['description'][:180]}" if r.get('description') else ""))
        await interaction.edit_original_response(content=_truncate(lines,1900,"✅ Ninguno de los worlds seleccionados declara una ROM/archivo local requerido mediante settings.Path."))
    except (StateError,asyncio.TimeoutError,json.JSONDecodeError) as exc:
        if interaction.response.is_done():await interaction.edit_original_response(content=f"❌ {exc}")
        else:await interaction.response.send_message(f"❌ {exc}",ephemeral=True)


def _logged_slot(key:str,value:str)->str:
    v=value.strip();f=v.casefold()
    for s in store.slot_names(key):
        if s.casefold()==f or f.endswith(f"({s.casefold()})"):return s
    return v


async def _stop_generation_pipeline(key: str) -> bool:
    """Stop generation cooperatively before cancelling a pending room upload.

    In particular, don't cancel an asyncio.to_thread workspace copy and delete
    the folder while that copy is still writing in its thread.
    """
    await engine.cancel(key)
    for _ in range(100):
        if not engine.is_generating(key):
            break
        await asyncio.sleep(0.1)
    else:
        return False
    task = _generation_tasks.get(key)
    if task is not None and task is not asyncio.current_task() and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return True


async def _refresh_after_input_removal(thread: discord.Thread | None, key: str) -> None:
    if thread is None or not store.exists(key) or store.is_deleted(key):
        return
    try:
        await refresh_panel(thread, key)
    except Exception:
        log.warning("Archivos retirados de %s; no pude actualizar sus mensajes", key)


async def _clear_removed_input_checks(thread: discord.Thread | None, key: str, message_ids: set[int]) -> None:
    if thread is None:
        return
    for message_id in sorted(message_ids):
        try:
            message = await thread.fetch_message(message_id)
            await _sync_attachment_check(message, key, accepted=False)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.warning("Archivo eliminado de %s; no pude quitar su marca ✅", key)


async def remove_linked_message_inputs(
    thread: discord.Thread | None, key: str, message_ids: set[int], *, notify: bool = True,
) -> tuple[int, int]:
    """A deletion inside the session thread removes that message's own inputs."""
    async with _message_removal_locks.setdefault(key, asyncio.Lock()):
        return await _remove_linked_message_inputs(thread, key, message_ids, notify=notify)


async def _remove_linked_message_inputs(
    thread: discord.Thread | None, key: str, message_ids: set[int], *, notify: bool,
) -> tuple[int, int]:
    if not message_ids or not store.exists(key) or store.is_deleted(key):
        return 0, 0
    for _ in range(100):
        if key not in _cleaning_sessions:
            break
        await asyncio.sleep(0.1)
    else:
        raise StateError("La sesión sigue ocupada; la retirada de archivos se reintentará al recuperarla.")
    if not store.exists(key) or store.is_deleted(key):
        return 0, 0
    linked = [r for r in (*store.yaml_records(key), *store.apworld_records(key))
              if r.source_message_id in message_ids]
    inflight = {message_id for message_id in message_ids if (key, message_id) in _ingesting_messages}
    if not linked and not inflight:
        return 0, 0
    removed_files = {(record.kind, record.filename) for record in linked}
    alias_messages = {alias["message_id"] for alias in _attachment_check_aliases(key).values()
                      if (alias["kind"], alias["filename"]) in removed_files}
    _cleaning_sessions.add(key)
    try:
        # Save even when the first download has not yet produced an input record.
        # add_yaml/add_apworld check this again while holding the session lock.
        await store.remember_deleted_messages(key, message_ids)
        if not await _stop_generation_pipeline(key):
            raise StateError("La generación aún se está deteniendo. Vuelve a intentar la eliminación.")
        removed_y = removed_a = 0
        for message_id in sorted(message_ids):
            ry, ra = await store.remove_by_message(key, message_id)
            removed_y += ry
            removed_a += ra
        if removed_y or removed_a:
            await invalidate_remote_room(key)
    finally:
        _cleaning_sessions.discard(key)
    if removed_y or removed_a:
        await _clear_removed_input_checks(thread, key, alias_messages - message_ids)
        await _refresh_after_input_removal(thread, key)
        if notify and thread is not None:
            try:
                await thread.send(
                    f"🗑️ Mensaje eliminado: retiré **{removed_y} YAML / {removed_a} APWorld** de esta sesión. "
                    "Si ya había una sala, esa partida sigue disponible en Archipelago; estos cambios se aplican a una nueva generación.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                log.warning("No pude avisar de los archivos retirados de %s", key)
    return removed_y, removed_a


async def _panel_action_thread(key: str) -> discord.Thread | None:
    try:
        guild_id, channel_id = map(int, key.split("-", 1))
        cached = bot.get_channel(channel_id)
        if isinstance(cached, discord.Thread):
            return cached
        guild = bot.get_guild(guild_id)
        if guild is None:
            return None
        thread = await guild.fetch_channel(channel_id)
        return thread if isinstance(thread, discord.Thread) else None
    except (discord.HTTPException, OSError, TypeError, ValueError):
        return None


async def _remove_previous_room_notices(thread: discord.Thread, key: str, room, ui: dict) -> bool:
    """Remove Farol's room messages, keeping uploads and the reusable panel.

    History also finds notices sent by old versions before message IDs were
    recorded. Matching is restricted to this bot and this session's old URLs.
    """
    protected = {r.source_message_id for r in (*store.yaml_records(key), *store.apworld_records(key))}
    protected.update(a["message_id"] for a in _attachment_check_aliases(key).values())
    protected.update((ui.get("panel_message_id"), (store.event(key) or {}).get("event_message_id")))
    protected = {int(value) for value in protected if value and str(value).isdigit()}
    known = {int(value) for name in ("ready_message_id", "starting_message_id", "final_message_id")
             if (value := ui.get(name)) and str(value).isdigit()} - protected
    urls = [ui.get("tracker_url")]
    if room is not None:
        urls.extend((room.room_url, room.seed_url))
    patterns = [re.compile(re.escape(url.rstrip("/")) + r"(?![A-Za-z0-9_-])")
                for url in urls if isinstance(url, str) and url]
    bot_id = getattr(bot.user, "id", None)
    if bot_id is None:
        return False
    removed: set[int] = set()
    complete = True

    async def remove(message) -> None:
        nonlocal complete
        if message.id in protected or getattr(message.author, "id", None) != bot_id:
            return
        try:
            await message.delete()
            removed.add(message.id)
        except discord.NotFound:
            removed.add(message.id)
        except discord.HTTPException:
            complete = False

    try:
        async for message in thread.history(limit=None, oldest_first=True):
            if message.id in protected or getattr(message.author, "id", None) != bot_id:
                continue
            payload = str(message.content or "") + json.dumps(
                [embed.to_dict() for embed in message.embeds], ensure_ascii=False,
            )
            diagnostic = any(attachment.filename == "generation_error.log" for attachment in message.attachments)
            activity = (room is not None and discord.utils.snowflake_time(message.id).timestamp() >= room.created_at
                        and str(message.content or "").startswith((
                            "🎯 ", "🏖️ ", "💡 ", "🔁 **La sala cambió de dirección.",
                            "⚠️ La seed es válida, pero Darwin no pudo preparar",
                            "⚠️ La seed es válida, pero Farol no pudo preparar", "⚠️ La sala está lista, pero",
                        )))
            if message.id in known or diagnostic or activity or any(pattern.search(payload) for pattern in patterns):
                await remove(message)
    except discord.HTTPException:
        complete = False
        log.warning("No pude revisar todos los avisos de la sala anterior de %s.", key)
    for message_id in known - removed:
        try:
            await remove(await thread.fetch_message(message_id))
        except discord.NotFound:
            pass
        except discord.HTTPException:
            complete = False
    return complete


async def reset_session_to_preparation(key: str) -> str:
    async with _message_removal_locks.setdefault(key, asyncio.Lock()):
        if key in _cleaning_sessions or not store.exists(key) or store.is_deleted(key):
            raise StateError("La sesión se está modificando o ya no existe.")
        if (engine.is_generating(key) or key in _generation_starting
                or (key in _generation_tasks and not _generation_tasks[key].done())):
            raise StateError("Detén la generación o espera a que termine la subida antes de volver a preparación.")
        if key in _pending_session_cleanup or _cleanup_marker_path(key).exists():
            raise StateError("Esta sesión tiene una eliminación pendiente; no se puede volver a preparar.")
        room, ui = webhost.load_room(key), store.ui(key)
        _cleaning_sessions.add(key)
        thread = None
        reset = False
        try:
            tasks = []
            for mapping in (room_monitor_tasks, hint_catalog_tasks):
                task = mapping.pop(key, None)
                if task is not None and task is not asyncio.current_task():
                    task.cancel()
                    tasks.append(task)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            thread = await _panel_action_thread(key)
            await store.reset_to_preparation(key)
            reset = True
            _event_generation_progress.pop(key, None)
            _recent_hints.pop(key, None)
            _hint_catalog_failures.pop(key, None)
            for mapping in (pending_release_actors, recent_goals):
                for entry in [entry for entry in mapping if entry[0] == key]:
                    mapping.pop(entry, None)
            notices_clean = thread is not None
            panel_updated = thread is not None
            if thread is not None:
                try:
                    notices_clean = await _remove_previous_room_notices(thread, key, room, ui)
                except Exception:
                    notices_clean = False
                    log.exception("La sesión %s está preparada; no pude retirar todos sus avisos anteriores.", key)
                try:
                    # Older panels can have connection details or a seed ZIP in
                    # their content/attachments as well as their old embed.
                    if thread.archived is True:
                        await thread.edit(archived=False, locked=False, reason="Partida devuelta a preparación desde Farol Panel")
                    message_id = ui.get("panel_message_id")
                    if message_id:
                        try:
                            await thread.get_partial_message(int(message_id)).edit(content=None, attachments=[])
                        except discord.NotFound:
                            pass  # refresh_panel creates a replacement.
                    await refresh_panel(thread, key)
                except Exception:
                    panel_updated = False
                    log.exception("La sesión %s está preparada; no pude actualizar su panel de Discord.", key)
            message = "Sesión en preparación. Se conservan los mismos YAML, APWorld, jugadores y ajustes."
            if not notices_clean or not panel_updated:
                message += " No pude limpiar o actualizar todos los mensajes de Discord; revisa los permisos y CMD / Consola."
            if room is not None:
                message += " La sala anterior sigue existiendo en archipelago.gg."
            return message
        finally:
            _cleaning_sessions.discard(key)
            # A locked file must not leave a still-saved room without monitoring.
            if not reset and thread is not None and webhost.load_room(key) is not None:
                ensure_room_monitor(thread, key)


async def apply_panel_action(request: dict) -> str:
    """The bot, rather than a second store in Tk, owns all session mutations."""
    key = request["key"]
    if not store.exists(key) or store.is_deleted(key):
        raise StateError("Esta sesión ya no existe. Actualiza la lista.")
    if key in _cleaning_sessions:
        raise StateError("La sesión ya se está modificando. Espera y vuelve a intentarlo.")
    if request["action"] == "reset_session":
        return await reset_session_to_preparation(key)
    if request["action"] == "delete_session":
        # Read identifiers first. Never refresh a removed session from default state.
        ui, event = store.ui(key), store.event(key) or {}
        thread = await _panel_action_thread(key)
        deleted = await delete_local_session(key, reason="eliminada desde el panel")
        if not deleted:
            raise StateError("No se pudo eliminar la sesión; puede estar terminando una tarea. Actualiza y vuelve a intentarlo.")
        if thread is not None:
            for message_id in (ui.get("panel_message_id"),):
                if message_id:
                    try:
                        await thread.get_partial_message(int(message_id)).edit(
                            embed=discord.Embed(title="🗑️ Sesión eliminada de Farol", description=
                                "El hilo y la sala alojada se conservan. Farol ya no gestiona esta partida."),
                            view=None, allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except (discord.HTTPException, TypeError, ValueError):
                        log.warning("No pude retirar los controles de la sesión %s", key)
            try:
                parent_id, message_id = event.get("parent_channel_id"), event.get("event_message_id")
                if parent_id and message_id:
                    parent = bot.get_channel(int(parent_id))
                    if isinstance(parent, discord.TextChannel):
                        await parent.get_partial_message(int(message_id)).edit(view=None)
            except (discord.HTTPException, TypeError, ValueError):
                log.warning("No pude retirar los botones de participación de %s", key)
        return "Sesión eliminada de Farol. El hilo de Discord y la sala de Archipelago se conservan."
    if request["action"] != "remove_input":
        raise StateError("La acción no está disponible.")
    if engine.is_generating(key) or key in _generation_starting:
        raise StateError("Detén la generación o espera a que termine antes de eliminar un archivo.")
    records = store.yaml_records(key) if request["kind"] == "yaml" else store.apworld_records(key)
    record = next((r for r in records if r.filename == request["filename"]), None)
    if record is None:
        raise StateError("Este archivo ya no está en la sesión. Actualiza la lista.")
    expected = request.get("expected_sha256")
    if expected is not None and record.sha256 != expected:
        raise StateError("El archivo cambió desde que lo seleccionaste. Actualiza la lista.")
    # Preserve message ids before storage removes aliases, so their old checks
    # can also be cleared. The Discord message itself stays available to readers.
    message_ids = {record.source_message_id} if record.source_message_id else set()
    message_ids.update(a["message_id"] for a in _attachment_check_aliases(key).values()
                       if a["kind"] == record.kind and a["filename"] == record.filename)
    _cleaning_sessions.add(key)
    try:
        removed = await store.remove_input(key, record.kind, record.filename, organizer=True,
                                           expected_sha256=expected)
        if not removed:
            raise StateError("No se pudo encontrar el archivo seleccionado.")
        await invalidate_remote_room(key)
    finally:
        _cleaning_sessions.discard(key)
    thread = await _panel_action_thread(key)
    await _refresh_after_input_removal(thread, key)
    await _clear_removed_input_checks(thread, key, message_ids)
    return f"Archivo eliminado: {record.original_name}. Puedes subir una nueva versión."


async def process_panel_actions_once() -> None:
    requests = await asyncio.to_thread(claim_actions, config.data_dir)
    for request in requests:
        try:
            message = await apply_panel_action(request)
            ok = True
        except asyncio.CancelledError:
            await asyncio.to_thread(finish_action, config.data_dir, request["id"], ok=False,
                                    message="La acción fue interrumpida. Actualiza la lista y revisa su estado.")
            raise
        except Exception as exc:
            log.warning("Acción del panel rechazada para %s: %s", request["key"], exc)
            ok, message = False, str(exc)
        await asyncio.to_thread(finish_action, config.data_dir, request["id"], ok=ok, message=message)


async def panel_action_watcher() -> None:
    while not bot.is_closed():
        try:
            await process_panel_actions_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("No pude procesar las acciones del panel")
        await asyncio.sleep(1)


def _cleanup_marker_path(key: str) -> Path:
    if not isinstance(key, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key) is None:
        raise StateError("La clave de la sesión no es válida para limpiarla.")
    return store.config.data_dir / ".session-cleanup" / f"{key}.json"


def _remember_session_cleanup(key: str, reason: str) -> None:
    marker = _cleanup_marker_path(key)
    marker.parent.mkdir(parents=True, exist_ok=True)
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps({"key": key, "reason": reason}), encoding="utf-8")
    temporary.replace(marker)
    _pending_session_cleanup[key] = reason


def _load_pending_session_cleanup() -> None:
    directory = store.config.data_dir / ".session-cleanup"
    if not directory.is_dir():
        return
    for marker in directory.glob("*.json"):
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            key, reason = data["key"], data["reason"]
            if (marker != _cleanup_marker_path(key) or not isinstance(reason, str)
                    or not reason):
                continue
            _pending_session_cleanup[key] = reason
        except (OSError, ValueError, TypeError, KeyError, StateError):
            log.warning("No pude leer un marcador de limpieza: %s", marker.name)


async def delete_local_session(
    key: str, *, reason: str, expected_room_url: str | None = None,
    completed_thread: discord.Thread | None = None,
) -> bool:
    """Stop session work before releasing its local files; never close its hosted room."""
    if key in _cleaning_sessions:
        return False
    _cleaning_sessions.add(key)
    try:
        # A new generation/room must not be deleted because the previous room
        # reached 100% while a tracker request or completion notice was in flight.
        if expected_room_url is not None:
            room = webhost.load_room(key)
            if room is None or room.room_url != expected_room_url:
                return False
            if engine.is_generating(key):
                return False
        if not await _stop_generation_pipeline(key):
            log.warning("Limpieza aplazada: la generación de %s aún se está deteniendo", key)
            return False
        if expected_room_url is not None:
            room = webhost.load_room(key)
            if room is None or room.room_url != expected_room_url:
                return False
        # Persist before removing any files: Windows may lock a file after
        # state.json was already removed. A restart must still retry that job.
        _remember_session_cleanup(key, reason)
        store.retire_session(key)
        webhost.retire_session(key)
        tasks = []
        current = asyncio.current_task()
        for mapping in (room_monitor_tasks, hint_catalog_tasks):
            task = mapping.pop(key, None)
            if task is not None and task is not current:
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if completed_thread is not None and not store.completion_state(key).get("announced"):
            try:
                await completed_thread.send(
                    "🏁 **¡Archipelago al 100%!** Todos los jugadores han completado "
                    "sus checks. 🧹 Limpiando los archivos locales de esta sesión; "
                    "la sala y este hilo se conservan.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                log.warning("No pude anunciar la limpieza de %s", key)
        deleted = await store.delete_session(key)
        _cleanup_marker_path(key).unlink(missing_ok=True)
        _pending_session_cleanup.pop(key, None)
        _recent_hints.pop(key, None)
        _hint_catalog_failures.pop(key, None)
        for warning in [warning for warning in _attachment_feedback_warnings if warning[0] == key]:
            _attachment_feedback_warnings.discard(warning)
        for mapping in (pending_release_actors, recent_goals):
            for entry in [entry for entry in mapping if entry[0] == key]:
                mapping.pop(entry, None)
        if deleted:
            log.info("Sesión local eliminada (%s): %s", reason, key)
        return deleted
    finally:
        _cleaning_sessions.discard(key)


SESSION_CLEANUP_SECONDS = 60.0
SESSION_COMPLETION_TIMEOUT_SECONDS = 15.0


async def cleanup_sessions_once() -> None:
    """Require an authoritative deleted thread or complete official tracker."""
    _load_pending_session_cleanup()
    keys = set(store.list_keys()) | set(_pending_session_cleanup)
    for key in sorted(keys):
        try:
            if key in _pending_session_cleanup:
                await delete_local_session(key, reason=_pending_session_cleanup[key])
                continue
            thread = await fetch_thread_for_key(key, confirm_exists=True)
            if thread is None or not store.exists(key) or engine.is_generating(key):
                continue
            room = webhost.load_room(key)
            if room is None:
                continue
            complete = await asyncio.wait_for(
                webhost.is_room_complete(key), timeout=SESSION_COMPLETION_TIMEOUT_SECONDS,
            )
            if not complete:
                continue
            current_room = webhost.load_room(key)
            if current_room is None or current_room.room_url != room.room_url:
                continue
            await delete_local_session(
                key, reason="partida al 100%", expected_room_url=room.room_url,
                completed_thread=thread,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Disk errors, unavailable Discord/trackers and malformed metadata
            # are retried later; they are never interpreted as completion.
            log.exception("No pude comprobar/limpiar la sesión %s", key)


async def session_maintenance() -> None:
    try:
        _load_pending_session_cleanup()
        await restore_active_sessions()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("No pude restaurar todas las sesiones; se reintentará el mantenimiento")
    while not bot.is_closed():
        try:
            await cleanup_sessions_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("No pude completar el barrido de sesiones")
        await asyncio.sleep(SESSION_CLEANUP_SECONDS)


async def handle_room_log_line(thread:discord.Thread,key:str,line:str):
    m=_GOAL_RE.search(line)
    if m:
        slot=_logged_slot(key,m.group("name"));owner=store.owner_for_slot(key,slot);player=store.player_for_slot(key,slot);game=store.player_games(key).get(slot,"juego desconocido")
        recent_goals[(key, slot.casefold())] = asyncio.get_running_loop().time()
        who=f"<@{owner}> (**{slot}**)" if owner else (f"**{player.get('name')}** (**{slot}**)" if player else f"**{slot}**")
        await thread.send(f"🎯 {who} ha realizado goal a **{game}**.",allowed_mentions=discord.AllowedMentions(users=True,roles=False,everyone=False));return
    m=_RELEASE_RE.search(line)
    if m:
        slot=_logged_slot(key,m.group("name"));target=store.owner_for_slot(key,slot);target_player=store.player_for_slot(key,slot);pending=pending_release_actors.pop((key,slot.casefold()),None);actor=None
        now=asyncio.get_running_loop().time()
        if pending and now<=pending[1]:
            actor=pending[0]
        else:
            goal_at=recent_goals.get((key,slot.casefold()))
            release_mode=str(store.room_settings(key).get("release_mode", ""))
            if goal_at is not None and "auto" in release_mode and now-goal_at<=60:
                recent_goals.pop((key,slot.casefold()),None)
                return
        actor=actor or target
        text=f"🏖️ <@{actor}> **ha hecho un Sandy** — release de **{slot}**." if actor else (f"🏖️ **{target_player.get('name')}** ha hecho un Sandy — release de **{slot}**." if target_player else f"🏖️ **{slot}** ha hecho un Sandy.")
        if actor and target and actor!=target:text+=f" Slot de <@{target}>."
        await thread.send(text,allowed_mentions=discord.AllowedMentions(users=True,roles=False,everyone=False))


ANNOUNCE_ROOM_HINTS = True          # ponlo en False para desactivar el aviso de hints de la sala
HINT_DEDUPE_SECONDS = 600.0         # el mismo hint repetido en este lapso no se vuelve a publicar
HINT_MAX_PER_POLL = 12              # tope por lectura del log (anti-spam con !hint masivos)
_recent_hints: dict[str, dict[tuple, float]] = {}
_HINT_STATUS_TEXT = {"priority": "⭐ prioridad", "avoid": "⚠️ evitar", "no priority": "sin prioridad"}


def _hint_finder_label(key: str, hint: ParsedHint) -> str:
    """Quien tiene el item en su mundo (el que debe revisarlo/enviarlo): se etiqueta si está enlazado."""
    slot = _logged_slot(key, hint.finder)
    owner = store.owner_for_slot(key, slot)
    player = store.player_for_slot(key, slot)
    same_slot = hint.finder.casefold() == hint.receiver.casefold()
    if owner and not same_slot:  # no etiquetar a alguien por un hint de su propio mundo
        return f"<@{owner}> (**{slot}**)"
    if player and player.get("name"):
        return f"**{player.get('name')}** (**{slot}**)"
    return f"**{slot}**"


def format_room_hint(key: str, hint: ParsedHint) -> str:
    receiver = _logged_slot(key, hint.receiver)
    where = f" (vía {hint.entrance})" if hint.entrance else ""
    status = _HINT_STATUS_TEXT.get(hint.status)
    tail = f" · {status}" if status else ""
    return (
        f"💡 **Hint** · **{hint.item}** de **{receiver}** está en **{hint.location}**{where}, "
        f"en el mundo de {_hint_finder_label(key, hint)}{tail}"
    )


async def announce_room_hints(thread: discord.Thread, key: str, lines: list[str]) -> None:
    """Publica en el hilo los hints hechos en la sala y etiqueta a quien tiene el item."""
    if not ANNOUNCE_ROOM_HINTS or not lines:
        return
    try:
        now = time.monotonic()
        seen = _recent_hints.setdefault(key, {})
        for k in [k for k, t in seen.items() if now - t > HINT_DEDUPE_SECONDS]:
            seen.pop(k, None)
        slots = store.slot_names(key)
        fresh: list[ParsedHint] = []
        for line in lines:
            hint = parse_hint_line(line, slots)
            # "(found)" es solo la actualización de un hint que ya se resolvió: no es un hint nuevo.
            if hint is None or hint.status == "found" or hint.dedupe_key in seen:
                continue
            seen[hint.dedupe_key] = now
            fresh.append(hint)
        if not fresh:
            return
        extra = max(0, len(fresh) - HINT_MAX_PER_POLL)
        texts = [format_room_hint(key, h) for h in fresh[:HINT_MAX_PER_POLL]]
        if extra:
            texts.append(f"… y **{extra}** hints más (míralos en la sala oficial).")
        mentions = discord.AllowedMentions(users=True, roles=False, everyone=False)
        chunk: list[str] = []
        size = 0
        for text in texts:
            if chunk and size + len(text) + 1 > 1800:
                await thread.send("\n".join(chunk), allowed_mentions=mentions)
                chunk, size = [], 0
            chunk.append(text)
            size += len(text) + 1
        if chunk:
            await thread.send("\n".join(chunk), allowed_mentions=mentions)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Un fallo al avisar un hint no debe impedir avanzar el offset del log (evita duplicados).
        log.exception("No pude anunciar hints de %s", key)


ROOM_ADDRESS_CHECK_SECONDS = 45.0


async def _check_room_address(thread: discord.Thread, key: str) -> None:
    """Detecta cambios de host:port de la sala (reinicio en archipelago.gg) y avisa en el hilo."""
    try:
        room, changed, previous = await webhost.refresh_room_address(key)
        if room is None:
            return
        if changed:
            log.info("Room address changed for %s: %s -> %s", key, previous or "(vacía)", room.address)
            if previous:
                await thread.send(
                    f"🔁 **La sala cambió de dirección.** Conéctate ahora a `{room.address}` (antes `{previous}`).",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            try:
                await refresh_panel(thread, key)
            except discord.HTTPException:
                log.warning("La sala de %s tiene puerto, pero no pude actualizar su panel.", key)
        if room.address and store.ui(key).get("pending_room_settings_url") == room.room_url:
            await apply_hosted_room_settings(thread, key)
            store.set_ui(key, pending_room_settings_url=None)
        # A room can acquire its first port after generation's startup timeout,
        # or a Discord failure can leave its ready notification pending.
        if ((changed and not previous)
                or store.ui(key).get("pending_ready_room_url") == room.room_url):
            await announce_room_ready(thread, key)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("No pude comprobar la dirección de la sala de %s", key)


async def room_monitor(thread:discord.Thread,key:str):
    failures=0
    next_address_check=time.monotonic()+ROOM_ADDRESS_CHECK_SECONDS
    while webhost.load_room(key) and not store.load(key).get("closed"):
        if time.monotonic()>=next_address_check:
            next_address_check=time.monotonic()+ROOM_ADDRESS_CHECK_SECONDS
            await _check_room_address(thread,key)
        try:
            offset=webhost.load_room_log_offset(key);requested=offset or 0;body,base=await webhost.read_room_log(key,requested)
            if body:
                last=body.rfind(b"\n")
                if last>=0:
                    complete=body[:last+1];text=complete.decode("utf-8",errors="replace")
                    reset_progress = offset is None or (offset>0 and base==0)
                    if not reset_progress:
                        hint_lines=[]
                        for line in text.splitlines():
                            if "has completed their goal." in line or "has released all remaining items" in line:
                                await handle_room_log_line(thread,key,line)
                            elif "[Hint]:" in line:
                                hint_lines.append(line)
                        if hint_lines:
                            await announce_room_hints(thread,key,hint_lines)
                    webhost.save_room_log_offset(key,base+len(complete))
            failures=0
        except asyncio.CancelledError:raise
        except Exception as exc:
            failures+=1
            if failures in {1,5,20}:log.warning("Room monitor %s: %s",key,exc)
        await asyncio.sleep(2 if failures<5 else 8)


def ensure_room_monitor(thread:discord.Thread,key:str):
    task=room_monitor_tasks.get(key)
    if task and not task.done():return
    room_monitor_tasks[key]=asyncio.create_task(room_monitor(thread,key),name=f"room-monitor-{key}")


_attachment_feedback_warnings: set[tuple[str, str, str]] = set()


def _supported_message_files(message: discord.Message) -> list[tuple[Any, bool]]:
    entries: list[tuple[Any, bool]] = []
    seen: set[int] = set()
    sources = [(message.attachments, False)]
    sources.extend((getattr(s, "attachments", []), True)
                   for s in (getattr(message, "message_snapshots", []) or []))
    for attachments, forwarded in sources:
        for attachment in attachments:
            try:
                attachment_id = int(attachment.id)
            except (TypeError, ValueError, AttributeError):
                attachment_id = id(attachment)
            if attachment_id in seen:
                continue
            seen.add(attachment_id)
            if attachment.filename.casefold().endswith((".yaml", ".yml", ".apworld", ".zip")):
                entries.append((attachment, forwarded))
    return entries


def _saved_input_records(key: str) -> list[tuple[Any, bool]]:
    """Read metadata/existence only: repairing a check never reads large APWorlds."""
    result = []
    for record in (*store.yaml_records(key), *store.apworld_records(key)):
        directory = "Players" if record.kind == "yaml" else "APWorlds"
        path = store.session_dir(key) / directory / record.filename
        exists = (Path(record.filename).name == record.filename
                  and path.is_file() and not path.is_symlink())
        result.append((record, exists))
    return result


def _attachment_check_aliases(key: str) -> dict[str, dict]:
    raw = store.ui(key).get("attachment_check_aliases", {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): v for k, v in raw.items()
        if str(k).isdigit() and isinstance(v, dict)
        and type(v.get("message_id")) is int
        and v.get("kind") in {"yaml", "apworld"}
        and isinstance(v.get("filename"), str)
    }


def _saved_message_attachment(
    records: list[tuple[Any, bool]], message_id: int, attachment: Any,
    aliases: dict[str, dict] | None = None,
):
    try:
        attachment_id = int(attachment.id)
    except (TypeError, ValueError, AttributeError):
        attachment_id = None
    alias = (aliases or {}).get(str(attachment_id), {})
    for record, exists in records:
        if attachment_id is not None and record.source_attachment_id == attachment_id:
            return record, exists
        if (alias.get("message_id") == message_id and alias.get("kind") == record.kind
                and alias.get("filename") == record.filename):
            return record, exists
    return None


def _attachment_feedback_warning(key: str, action: str, exc: Exception) -> None:
    category = "permisos" if isinstance(exc, discord.Forbidden) else type(exc).__name__
    warning = key, action, category
    if warning not in _attachment_feedback_warnings:
        _attachment_feedback_warnings.add(warning)
        log.warning(
            "No pude %s en la sesión %s: %s. Comprueba los permisos de "
            "Añadir reacciones y Leer el historial de mensajes.", action, key, category,
        )


def _save_attachment_ui(key: str, **updates) -> None:
    """A failed cursor/feedback save must not undo a committed input or its check."""
    warning = key, 'guardar seguimiento de archivos', 'disco'
    try:
        store.set_ui(key, **updates)
    except (OSError, StateError):
        if warning not in _attachment_feedback_warnings:
            _attachment_feedback_warnings.add(warning)
            log.warning('No pude guardar el seguimiento de archivos de %s. Las copias ya registradas se conservan; el historial se podrá revisar de nuevo.', key)
    else:
        _attachment_feedback_warnings.discard(warning)


async def _sync_attachment_check(message: discord.Message, key: str, *, accepted: bool) -> None:
    own_check = any(str(r.emoji) == "✅" and r.me for r in (getattr(message, "reactions", []) or []))
    success = True
    try:
        if accepted and not own_check:
            await message.add_reaction("✅")
        elif not accepted and own_check and bot.user is not None:
            await message.remove_reaction("✅", bot.user)
    except (discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
        success = False
        _attachment_feedback_warning(key, "actualizar la marca ✅", exc)
    # Remember failures separately from the history cursor, including identical
    # duplicate messages which do not have their own input-record metadata.
    if not store.exists(key) or key in _cleaning_sessions:
        return
    if int(message.id) in store.suppressed_message_ids(key):
        return
    values = store.ui(key).get("attachment_check_retry_message_ids", [])
    pending = set()
    if isinstance(values, list):
        for value in values:
            try:
                pending.add(int(value))
            except (TypeError, ValueError):
                continue
    before = set(pending)
    if success:
        pending.discard(int(message.id))
    else:
        pending.add(int(message.id))
    if pending != before:
        _save_attachment_ui(key, attachment_check_retry_message_ids=sorted(pending)[-256:])


async def repair_saved_attachment_checks(
    thread: discord.Thread, key: str, *, skip_message_ids: set[int] | None = None,
) -> None:
    """Repair saved source messages directly, independently of the history cursor."""
    records = _saved_input_records(key)
    aliases = _attachment_check_aliases(key)
    message_ids = {record.source_message_id for record, _exists in records
                   if record.source_message_id is not None}
    for alias in aliases.values():
        if type(alias.get("message_id")) is int:
            message_ids.add(alias["message_id"])
    retry_ids = store.ui(key).get("attachment_check_retry_message_ids", [])
    if isinstance(retry_ids, list):
        for value in retry_ids:
            try:
                message_ids.add(int(value))
            except (TypeError, ValueError):
                continue
    for message_id in sorted(message_ids - (skip_message_ids or set())):
        try:
            message = await thread.fetch_message(message_id)
            if not store.exists(key) or store.is_deleted(key):
                return
            # A preceding Unknown Message (or a concurrent desktop removal) may
            # have removed the file and its duplicate aliases during this scan.
            records = _saved_input_records(key)
            aliases = _attachment_check_aliases(key)
            relevant = _supported_message_files(message)
            linked = [(record, exists) for record, exists in records
                      if record.source_message_id == message_id]
            has_alias = any(a.get("message_id") == message_id for a in aliases.values())
            needs_legacy_validation = (not has_alias and any(
                record.source_attachment_id is None for record, _exists in linked
            ))
            if (not linked and not has_alias) or needs_legacy_validation:
                # Only an earlier failed check of an unlinked legacy duplicate
                # needs normal validation. Ordinary saved messages need no read().
                await process_message_attachments(message, silent=True, refresh=False, remember_scan=False)
                continue
            accepted = bool(linked or relevant) and all(exists for _record, exists in linked)
            for attachment, _forwarded in relevant:
                match = _saved_message_attachment(records, message_id, attachment, aliases)
                if match is None or not match[1]:
                    accepted = False
                    break
            await _sync_attachment_check(message, key, accepted=accepted)
        except discord.NotFound as exc:
            if exc.code == 10008:
                await remove_linked_message_inputs(thread, key, {message_id}, notify=False)
            continue
        except (discord.Forbidden, discord.HTTPException) as exc:
            _attachment_feedback_warning(key, "recuperar las marcas de archivos del historial", exc)
            if isinstance(exc, discord.Forbidden):
                break


async def process_message_attachments(
    message: discord.Message, *, silent: bool = False, refresh: bool = True,
    remember_scan: bool = True,
) -> int:
    if message.author.bot or not isinstance(message.channel, discord.Thread):
        return 0
    key = store.key(message.guild.id if message.guild else None, message.channel.id)
    tracked = (key, int(message.id))
    _ingesting_messages[tracked] = _ingesting_messages.get(tracked, 0) + 1
    try:
        return await _process_message_attachments(
            message, silent=silent, refresh=refresh, remember_scan=remember_scan,
        )
    finally:
        remaining = _ingesting_messages[tracked] - 1
        if remaining:
            _ingesting_messages[tracked] = remaining
        else:
            _ingesting_messages.pop(tracked, None)


async def _process_message_attachments(
    message: discord.Message,
    *,
    silent: bool = False,
    refresh: bool = True,
    remember_scan: bool = True,
) -> int:
    """Copy supported attachments into Farol's own persistent session storage.

    This function is also used during startup history recovery. Silent mode only
    suppresses text notices; accepted inputs still receive their missing ✅.
    Returns the number of newly accepted files.
    """
    if message.author.bot or not isinstance(message.channel, discord.Thread):
        return 0
    key = store.key(message.guild.id if message.guild else None, message.channel.id)
    if key in _cleaning_sessions or not store.exists(key):
        return 0
    if int(message.id) in store.suppressed_message_ids(key):
        return 0

    relevant = _supported_message_files(message)
    if not relevant:
        return 0

    # History is rescanned on restart. Never import the same Discord attachment twice.
    saved_records = _saved_input_records(key)
    aliases = _attachment_check_aliases(key)
    suppressed = store.suppressed_attachment_ids(key)
    aliases_changed = False
    added_count = 0
    accepted_count = 0
    errors: list[str] = []
    warnings: list[str] = []
    forwarded_added = 0
    for att, is_forwarded in relevant:
        try:
            aid = int(att.id)
        except Exception:
            aid = None
        if aid in suppressed:
            # A new upload has a new id; repairing history cannot undo removal.
            continue
        match = _saved_message_attachment(saved_records, int(message.id), att, aliases)
        if match is not None:
            if match[1]:
                accepted_count += 1
            else:
                errors.append(f"• `{att.filename}`: el archivo registrado no tiene una copia local disponible.")
            continue
        lower = att.filename.casefold()
        try:
            data = await att.read()
            if lower.endswith((".yaml", ".yml")):
                stored = await add_yaml_bytes(
                    message.channel, key, filename=att.filename, content=data,
                    uploader_id=message.author.id, source_message_id=message.id,
                    source_attachment_id=att.id,
                    assign_to_uploader=not is_forwarded,
                )
                if is_forwarded:
                    forwarded_added += 1
            else:
                name, warns = await add_apworld_bytes(
                    message.channel, key, filename=att.filename, content=data,
                    uploader_id=message.author.id, source_message_id=message.id,
                    source_attachment_id=att.id,
                    assign_to_uploader=not is_forwarded,
                )
                warnings.extend(warns)
                if is_forwarded:
                    forwarded_added += 1
            added_count += 1
            accepted_count += 1
        except ExistingSessionInput as exc:
            stored = next(((r, exists) for r, exists in _saved_input_records(key)
                           if r.kind == exc.kind and r.filename == exc.filename), None)
            if stored is None or not stored[1]:
                errors.append(f"• `{att.filename}`: el archivo registrado no tiene una copia local disponible.")
                continue
            accepted_count += 1
            if aid is not None:
                aliases[str(aid)] = {
                    "message_id": int(message.id), "kind": exc.kind, "filename": exc.filename,
                }
                aliases_changed = True
        except StateError as exc:
            errors.append(f"• `{att.filename}`: {exc}")
        except OSError:
            log.warning('No pude leer o guardar el adjunto %s de %s por un error de disco o acceso.', att.filename, key)
            errors.append(f"• `{att.filename}`: el sistema no permitió completar la lectura o el guardado. Los archivos ya aceptados se conservan; vuelve a pulsar Revisar archivos.")
        except Exception as exc:
            errors.append(f"• `{att.filename}`: {exc}")

    if aliases_changed:
        # A bounded metadata-only map allows repairing duplicate uploads without
        # downloading/reimporting their potentially large APWorlds on restart.
        bounded = sorted(aliases.items(), key=lambda entry: entry[1].get("message_id", 0))[-512:]
        _save_attachment_ui(key, attachment_check_aliases=dict(bounded))
    if remember_scan:
        try:
            previous = int(store.ui(key).get("history_scan_message_id") or 0)
        except (TypeError, ValueError):
            previous = 0
        if int(message.id) > previous:
            _save_attachment_ui(key, history_scan_message_id=int(message.id))

    await _sync_attachment_check(
        message, key, accepted=accepted_count == len(relevant) and not errors,
    )
    if added_count and refresh:
        try:
            await refresh_panel(message.channel, key)
        except Exception:
            log.warning("Archivos guardados en %s, pero no pude actualizar el panel", key, exc_info=True)
    if (errors or warnings) and not silent:
        text = []
        if errors:
            text.append(f"⚠️ {message.author.mention} algunos archivos no se pudieron cargar:\n" + "\n".join(errors[:8]))
        if warnings:
            text.extend("⚠️ " + w for w in warnings[:4])
        notice = '\n'.join(text)
        if _text_units(notice) > 1900:
            notice = _take_text_units(notice, 1850).rstrip() + '\n… Hay más archivos afectados. Usa Revisar archivos para reintentar.'
        await message.channel.send(notice, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
    if forwarded_added and not silent:
        await message.channel.send(
            f"📦 Detecté **{forwarded_added} archivo(s) reenviado(s)**. Los dejé **sin asignar** para que el organizador use **Asignar archivos** y elija a su propietario real.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    return added_count


@bot.event
async def on_message(message:discord.Message):
    await process_message_attachments(message)
    await bot.process_commands(message)


@bot.event
async def on_raw_thread_delete(payload: discord.RawThreadDeleteEvent):
    key = store.key(payload.guild_id, payload.thread_id)
    if store.exists(key):
        try:
            await delete_local_session(key, reason="hilo eliminado")
        except Exception:
            log.exception("No pude limpiar el hilo eliminado %s", key)


@bot.event
async def on_raw_message_delete(payload:discord.RawMessageDeleteEvent):
    key = store.key(payload.guild_id, payload.channel_id)
    if not store.exists(key):
        return
    try:
        thread = await _panel_action_thread(key)
        await remove_linked_message_inputs(thread, key, {payload.message_id})
    except Exception:
        log.exception("No pude retirar los archivos del mensaje eliminado en %s", key)


@bot.event
async def on_raw_bulk_message_delete(payload:discord.RawBulkMessageDeleteEvent):
    key = store.key(payload.guild_id, payload.channel_id)
    if not store.exists(key):
        return
    try:
        thread = await _panel_action_thread(key)
        await remove_linked_message_inputs(thread, key, set(payload.message_ids))
    except Exception:
        log.exception("No pude retirar los archivos de mensajes eliminados en %s", key)


@bot.event
async def on_raw_message_edit(payload:discord.RawMessageUpdateEvent):
    # Discord can drop forwarded snapshots when the original message disappears.
    # Do not interpret that as a request to remove Farol's stored YAML/APWorld.
    return


_history_scan_locks: dict[str, asyncio.Lock] = {}


async def recover_session_history(
    thread: discord.Thread, key: str, *, full_scan: bool = False, strict: bool = False,
) -> int:
    async with _history_scan_locks.setdefault(key, asyncio.Lock()):
        if not store.exists(key) or store.is_deleted(key):
            return 0
        generating = engine.is_generating(key) or key in _generation_starting
        if generating and _generation_tasks.get(key) is not asyncio.current_task():
            if strict:
                raise StateError("Espera a que termine la generación antes de revisar los archivos.")
            return 0
        # A hosted seed is already fixed. Recovering an old unseen upload must
        # not clear its saved room or quietly replace its ongoing management.
        if webhost.load_room(key) is not None:
            return 0
        identified = await store.refresh_apworld_metadata(key)
        if identified:
            log.info('Identifiqué el juego de %s APWorld ya guardado(s) en %s.', identified, key)
        return await _recover_session_history(thread, key, full_scan=full_scan, strict=strict)


async def _recover_session_history(
    thread: discord.Thread, key: str, *, full_scan: bool, strict: bool,
) -> int:
    """Recover attachment messages that Farol may have missed while it was offline.

    Full scans also recover holes before the live cursor. Known attachments are
    verified from local metadata, without downloading their APWorld bytes again.
    """
    ui = store.ui(key)
    try:
        after_id = int(ui.get("history_scan_message_id") or 0)
    except (TypeError, ValueError):
        after_id = 0

    kwargs: dict[str, Any] = {"limit": None, "oldest_first": True}
    if after_id and not full_scan:
        kwargs["after"] = discord.Object(id=after_id)

    added = 0
    last_seen_id = after_id
    visited_message_ids: set[int] = set()
    try:
        async for message in thread.history(**kwargs):
            last_seen_id = max(last_seen_id, int(message.id))
            # Only attachment-bearing messages matter. This still includes forwarded
            # message snapshots when Discord makes them available in history.
            has_possible_files = bool(message.attachments) or bool(getattr(message, "message_snapshots", []) or [])
            if not has_possible_files:
                continue
            visited_message_ids.add(int(message.id))
            added += await process_message_attachments(
                message, silent=True, refresh=False, remember_scan=False
            )
    except (discord.Forbidden, discord.HTTPException) as exc:
        _attachment_feedback_warning(key, "revisar el historial de archivos", exc)
        if strict:
            if isinstance(exc, discord.Forbidden):
                raise StateError("Discord no permite leer el historial del hilo. Activa «Ver canal» y «Leer el historial de mensajes» para Farol y vuelve a revisar los archivos.") from exc
            raise StateError("Discord no pudo completar la revisión del historial. Los archivos guardados se conservan; vuelve a intentarlo en unos segundos.") from exc

    if last_seen_id > after_id:
        _save_attachment_ui(key, history_scan_message_id=last_seen_id)
    await repair_saved_attachment_checks(thread, key, skip_message_ids=visited_message_ids)
    return added


async def review_session_uploads(interaction: discord.Interaction) -> None:
    try:
        thread, key = require_thread(interaction)
        require_organizer(key, interaction.user.id)
        if engine.is_generating(key) or key in _generation_starting:
            raise StateError("Espera a que termine la generación antes de revisar los archivos.")
        if webhost.load_room(key) is not None:
            raise StateError("Esta partida ya tiene una sala alojada. Sus archivos y su sala se conservan.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        added = await recover_session_history(thread, key, full_scan=True, strict=True)
        await refresh_panel(thread, key)
        status = session_input_status(key)
        detail = ("\n" + "\n".join(f"• {item}" for item in status.missing_messages[:10])) if status.missing_messages else "\nLos archivos requeridos están detectados."
        if status.missing_messages:
            detail += "\nSi un archivo ya aparece bajo otra persona o sin asignar, usa **Asignar archivos** para elegir su propietario real."
        await interaction.followup.send(
            f"🔄 Revisión terminada: recuperé **{added} archivo(s)** del historial." + detail,
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
    except StateError as exc:
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)


@seed_group.command(name="sync", description="Revisa el historial y recupera YAML/APWorld que no aparezcan en el panel")
async def seed_sync(interaction: discord.Interaction):
    await review_session_uploads(interaction)


async def restore_active_sessions():
    # Restore every open Archi, including sessions that have NOT generated a room yet.
    # Previously those sessions were skipped on restart, so attachments posted while
    # Farol was offline were never ingested.
    await bot.wait_until_ready()
    for key in store.list_keys():
        try:
            if key in _pending_session_cleanup:
                continue
            data = store.load(key)
            if data.get("closed"):
                continue
            thread = await fetch_thread_for_key(key)
            if not thread:
                continue

            recovered = await recover_session_history(thread, key, full_scan=True)
            yaml_count = len(store.yaml_records(key))
            apworld_count = len(store.apworld_records(key))
            log.info(
                "Restored %s: %s YAML / %s APWorld (%s recovered from history)",
                key, yaml_count, apworld_count, recovered,
            )

            # Refresh setup panels too, so the counts/buttons immediately reflect the
            # persisted files after a restart.
            room = webhost.load_room(key)
            if room is None:
                try:
                    await refresh_panel(thread, key)
                except discord.HTTPException:
                    log.warning("No pude refrescar panel al restaurar %s", key)
                continue

            if store.ui(key).get("room_controls_version") != 2:
                try:
                    panel = await get_or_create_panel(thread, key)
                    await panel.edit(embed=session_embed(key), view=None, allowed_mentions=discord.AllowedMentions.none())
                    store.set_ui(key, room_controls_version=2)
                except discord.HTTPException:
                    log.warning("No pude migrar el panel final de %s", key)
            ensure_room_monitor(thread, key)
            await ensure_hint_catalog(key)
        except Exception:
            log.exception("Restore failed for %s", key)
        await asyncio.sleep(1.0)


async def ensure_lobby_panel():
    if not config.lobby_channel_id:return
    channel=bot.get_channel(config.lobby_channel_id)
    if not isinstance(channel,discord.TextChannel):return
    state_path=config.data_dir/"lobby_panel.json";mid=None
    try:mid=int(json.loads(state_path.read_text(encoding="utf-8")).get("message_id"))
    except Exception:pass
    if mid:
        try:await channel.fetch_message(mid);return
        except discord.HTTPException:pass
    # Otro PC (un amigo que enciende el bot) no tiene lobby_panel.json: reutiliza el panel que ya
    # está en el canal en vez de publicar un segundo botón "Crear Archipelago".
    try:
        async for old in channel.history(limit=50):
            if bot.user and old.author.id==bot.user.id and old.embeds and (old.embeds[0].title or "").startswith("🎲 Crear una partida"):
                state_path.write_text(json.dumps({"message_id":old.id}),encoding="utf-8");return
    except discord.HTTPException:pass
    embed=discord.Embed(title="🎲 Crear una partida de Archipelago",description="Pulsa el botón para elegir fecha, hora, duración y cupos. Farol creará la tarjeta pública y el hilo.",color=discord.Color.blurple())
    msg=await channel.send(embed=embed,view=CreateArchipelagoView())
    state_path.write_text(json.dumps({"message_id":msg.id}),encoding="utf-8")


status_panel=StatusPanel(token=config.discord_token,channel_id=config.lobby_channel_id,state_path=config.data_dir/"status_panel.json",operator=config.operator_name,
                         instance_id=os.getenv("DARWIN_MANAGED_INSTANCE_ID") or None)
_status_conflict=False


async def _status_channel() -> discord.TextChannel | None:
    if not config.lobby_channel_id: return None
    channel=bot.get_channel(config.lobby_channel_id)
    if channel is None:
        try: channel=await bot.fetch_channel(config.lobby_channel_id)
        except discord.HTTPException: return None
    return channel if isinstance(channel,discord.TextChannel) else None


async def _find_status_message(channel: discord.TextChannel) -> discord.Message | None:
    """Reutiliza el panel de estado: primero por el id guardado y, si este PC no lo conoce (otro amigo
    encendiendo el bot), buscándolo entre los últimos mensajes del canal."""
    mid=status_panel.load_message_id()
    if mid:
        try: return await channel.fetch_message(mid)
        except discord.NotFound: pass
    async for msg in channel.history(limit=50):
        if bot.user and msg.author.id==bot.user.id and msg.embeds and is_status_embed(msg.embeds[0].footer.text):
            return msg
    return None


async def claim_status_panel() -> bool:
    """Marca el bot como encendido. Devuelve False si OTRA copia ya está viva (no hay que arrancar)."""
    global _status_conflict
    channel=await _status_channel()
    if channel is None:
        log.info("Sin canal de lobby (ARCHIPELAGO_LOBBY_CHANNEL_ID): panel de estado y protección de doble instancia desactivados.")
        return True
    try:
        msg=await _find_status_message(channel)
        if msg is not None and not os.getenv("DARWIN_FORCE_START"):
            emb=msg.embeds[0] if msg.embeds else None
            last=(msg.edited_at or msg.created_at).timestamp()
            if foreign_instance_alive(emb.title if emb else None,emb.footer.text if emb else None,last,time.time(),status_panel.instance_id):
                _status_conflict=True
                log.error("Ya hay otra copia de Farol encendida (última señal hace %ss). No se inicia esta.",int(time.time()-last))
                return False
        embed=discord.Embed.from_dict(online_embed(status_panel.operator,status_panel.instance_id,time.time()))
        if msg is None: msg=await channel.send(embed=embed)
        else: await msg.edit(embed=embed)
        status_panel.save_message_id(msg.id)
        status_panel.arm()
    except discord.HTTPException:
        log.exception("No pude preparar el panel de estado (¿faltan permisos de ver historial/enviar/editar mensajes en el canal del lobby?)")
    return True


async def stop_watcher():
    """Farol Panel pide apagar creando data/stop.request: el bot se cierra con calma (y avisa 'apagado')."""
    flag=config.data_dir/"stop.request"
    while True:
        await asyncio.sleep(2)
        try:
            if flag.exists():
                flag.unlink(missing_ok=True)
                log.info("Apagado solicitado desde Farol Panel.")
                await bot.close();return
        except OSError:pass


async def status_heartbeat():
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            channel=await _status_channel()
            if channel is None or not status_panel.message_id: continue
            embed=discord.Embed.from_dict(online_embed(status_panel.operator,status_panel.instance_id,time.time()))
            try:
                await channel.get_partial_message(status_panel.message_id).edit(embed=embed)
            except discord.NotFound:
                msg=await channel.send(embed=embed); status_panel.save_message_id(msg.id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("No pude actualizar el panel de estado", exc_info=True)


async def remove_lobby_panel():
    """Borra el panel viejo "Crear Archipelago" del lobby (solo mensajes del propio bot)."""
    channel=await _status_channel()
    if channel is None:return
    state_path=config.data_dir/"lobby_panel.json";ids=set()
    try:ids.add(int(json.loads(state_path.read_text(encoding="utf-8")).get("message_id")))
    except Exception:pass
    try:
        async for m in channel.history(limit=50):
            if bot.user and m.author.id==bot.user.id and m.embeds and (m.embeds[0].title or "").startswith("🎲 Crear una partida"):ids.add(m.id)
    except discord.HTTPException:log.warning("No pude revisar el historial del lobby para quitar el panel viejo.")
    for mid in ids:
        try:await channel.get_partial_message(mid).delete()
        except discord.HTTPException:pass
    try:state_path.unlink(missing_ok=True)
    except OSError:pass


@bot.event
async def on_ready():
    global _ready_once
    log.info("Logged in as %s (%s)",bot.user,bot.user.id if bot.user else "?")
    if not _ready_once:
        _ready_once=True
        if not await claim_status_panel():
            await bot.close(); return
        log.info("Farol listo (panel de estado %s). Arranque: %.1f s.",
                 "activo" if status_panel.armed else "desactivado", time.perf_counter() - _BOOT_STARTED)
        asyncio.create_task(session_maintenance(), name="session-maintenance")
        asyncio.create_task(panel_action_watcher(), name="panel-actions")
        asyncio.create_task(ensure_lobby_panel() if config.lobby_create_panel else remove_lobby_panel())
        asyncio.create_task(status_heartbeat())


async def sync_registered_commands(guild: discord.Object | None) -> None:
    """Reuse successful registrations only for this app, scope and command schema."""
    commands = bot.tree.get_commands(guild=guild)
    payload = [command.to_dict(bot.tree) for command in commands]
    fingerprint = hashlib.sha256(json.dumps(
        {'discord_version': discord.__version__, 'commands': payload},
        sort_keys=True, ensure_ascii=False, separators=(',', ':'),
    ).encode('utf-8')).hexdigest()
    expected = {'schema': 1, 'application_id': bot.application_id,
                'guild_id': guild.id if guild else None, 'fingerprint': fingerprint}
    path = config.data_dir / 'discord_commands.json'
    now = time.time()
    # Translated payloads are dynamic. The current bot has no translator;
    # retain Discord's full sync behavior if one is configured in the future.
    cacheable = bot.application_id is not None and bot.tree.translator is None
    if cacheable:
        try:
            if not path.is_symlink() and not path.is_junction() and path.stat().st_size <= 16384:
                cached = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(cached, dict) and all(cached.get(key) == value for key, value in expected.items()):
                    age = now - float(cached.get('synced_at', 0))
                    if 0 <= age < 7 * 24 * 60 * 60:
                        log.info("Comandos de Discord ya registrados (%s); se reutiliza el registro guardado.", len(commands))
                        return
        except (OSError, ValueError, TypeError, UnicodeError):
            pass  # missing/stale/corrupt cache always performs a real sync
    started = time.perf_counter()
    synced = await bot.tree.sync(guild=guild)
    log.info("Synced %s commands to %s in %.2f s.", len(synced),
             f"test guild {guild.id}" if guild else "global scope", time.perf_counter() - started)
    if not cacheable:
        return
    temporary = None
    try:
        if path.is_symlink() or path.is_junction():
            return
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.discord-commands-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(dict(expected, synced_at=now), stream)
        temporary.chmod(0o600)
        temporary.replace(path)
    except OSError:
        log.warning("No pude guardar el registro local de comandos; se comprobará en el próximo arranque.")
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


async def setup_hook():
    # Watch shutdown while commands sync/connect too, before on_ready fires.
    asyncio.create_task(stop_watcher(), name="desktop-stop")
    bot.add_view(EventParticipationView())
    bot.add_view(SessionView())
    bot.add_view(CreateArchipelagoView())
    if config.test_guild_id:
        guild=discord.Object(id=config.test_guild_id)
        bot.tree.copy_global_to(guild=guild)
    else:
        guild=None
    await sync_registered_commands(guild)


bot.setup_hook = setup_hook


if __name__=="__main__":
    missing_runtime = missing_archipelago_runtime_files(config.archipelago_dir)
    if missing_runtime:
        shown = "\n".join(f"- {rel}" for rel in missing_runtime[:12])
        raise SystemExit(
            "La copia de Archipelago 0.6.8 está incompleta y Farol no va a intentar generar con ella.\n"
            + shown
            + "\nVuelve a extraer el REMAKE completo y ejecuta setup.bat."
        )
    bot.run(config.discord_token,log_handler=None)
    if _status_conflict:
        print("\n" + "=" * 60 + "\n  FAROL YA ESTÁ ENCENDIDO EN OTRO PC (o se apagó hace <3 min).\n"
              "  Cierra la otra copia y espera unos segundos, o espera 3 minutos si se cayó.\n"
              "  Si estás seguro de que no hay otra, arranca con la variable DARWIN_FORCE_START=1.\n" + "=" * 60)
        raise SystemExit(3)

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass, replace
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from yarl import URL

from config import Config
from durable_json import InvalidJSON, backup_path, ensure_backup, read_object, write_object


class WebHostError(RuntimeError):
    pass


@dataclass(frozen=True)
class HostedRoom:
    seed_url: str
    room_url: str
    address: str
    created_at: float


class ArchipelagoWebHost:
    """Small client for Archipelago WebHost's normal upload/create-room flow.

    Uploads use the same HTML routes as the website; completion checks use the
    official public tracker JSON API. The upload routes in Archipelago 0.6.8 are:
      POST /uploads -> /seed/<id>
      GET  /new_room/<seed> -> /room/<id>
    """

    _CONNECT_RE = re.compile(r"/connect\s+([^'\"<\s]+)", re.IGNORECASE)
    _TRACKER_RE = re.compile(r'href=["\'][^"\']*/tracker/([A-Za-z0-9_-]+)["\']', re.IGNORECASE)
    _TAG_RE = re.compile(r"<[^>]+>")

    def __init__(self, config: Config):
        self.config = config
        self.base_url = config.archipelago_webhost_url.rstrip("/") + "/"
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise RuntimeError("ARCHIPELAGO_WEBHOST_URL must be an http(s) URL")

        self._cookie_path = self.config.data_dir / ".archipelago-webhost-session.json"
        self._lock = asyncio.Lock()
        self._last_upload_started = 0.0
        self._retired_keys: set[str] = set()
        # aiohttp 3.14+ requires CookieJar to be created while an asyncio loop
        # is running. bot.py constructs this client at import time, so defer the
        # actual CookieJar creation until the first async WebHost operation.
        self._jar: aiohttp.CookieJar | None = None
        self._persisted_cookies = self._read_cookies()

    def _read_cookies(self) -> dict[str, str]:
        if not self._cookie_path.exists():
            return {}
        try:
            payload = read_object(self._cookie_path)
            cookies = payload.get("cookies", {})
            if not isinstance(cookies, dict):
                return {}
            ensure_backup(self._cookie_path)
            return {
                str(name): str(value)
                for name, value in cookies.items()
                if isinstance(name, str) and isinstance(value, (str, int, float))
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            # A broken ownership cookie should never prevent generation/hosting.
            return {}

    def _ensure_cookie_jar(self) -> aiohttp.CookieJar:
        # This method is called from async code, so aiohttp can safely bind the
        # CookieJar to the currently running event loop.
        if self._jar is None:
            jar = aiohttp.CookieJar()
            if self._persisted_cookies:
                jar.update_cookies(self._persisted_cookies, response_url=URL(self.base_url))
            self._jar = jar
        return self._jar

    def _save_cookies(self) -> None:
        if self._jar is None:
            return
        cookies = self._jar.filter_cookies(URL(self.base_url))
        payload = {"cookies": {name: morsel.value for name, morsel in cookies.items()}}
        try:
            self._cookie_path.parent.mkdir(parents=True, exist_ok=True)
            write_object(self._cookie_path, payload)
            try:
                os.chmod(self._cookie_path, 0o600)
            except OSError:
                pass
        except (OSError, InvalidJSON):
            # Losing room-console ownership is undesirable but should not invalidate
            # an otherwise successfully created room.
            pass

    def _room_metadata_path(self, key: str) -> Path:
        return self.config.data_dir / "sessions" / key / "hosted-room.json"

    def _room_log_offset_path(self, key: str) -> Path:
        return self.config.data_dir / "sessions" / key / "room-log-offset.json"

    def retire_session(self, key: str) -> None:
        """Prevent in-flight operations from recreating a deleted local session."""
        self._retired_keys.add(key)

    def _require_active_session(self, key: str) -> None:
        if key in self._retired_keys:
            raise WebHostError("La sesión ya fue eliminada.")

    def load_room_log_offset(self, key: str) -> int | None:
        if key in self._retired_keys:
            return None
        path = self._room_log_offset_path(key)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            offset = int(payload.get("offset", 0))
            return max(0, offset)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def save_room_log_offset(self, key: str, offset: int) -> None:
        self._require_active_session(key)
        path = self._room_log_offset_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"offset": max(0, int(offset))}), encoding="utf-8")
        tmp.replace(path)

    def save_room(self, key: str, room: HostedRoom) -> None:
        self._require_active_session(key)
        path = self._room_metadata_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            write_object(path, asdict(room))
        except InvalidJSON as exc:
            raise WebHostError("Los datos de la sala no se pueden reemplazar. Revisa Protección en el panel; la sala y el respaldo se conservan.") from exc

    def clear_room(self, key: str) -> None:
        """Forget the room currently associated with a mutable Discord session.

        This does not delete the already-hosted room from archipelago.gg; it only
        ensures a changed YAML/APWorld set can be generated and hosted again.
        """
        metadata = self._room_metadata_path(key)
        for path in (metadata, backup_path(metadata), self._room_log_offset_path(key)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def load_room(self, key: str) -> HostedRoom | None:
        if key in self._retired_keys:
            return None
        path = self._room_metadata_path(key)
        if not path.exists():
            if backup_path(path).exists():
                raise WebHostError('Faltan los datos guardados de la sala, pero existe un respaldo. Revisa Protección en el panel; no se creará otra sala para sustituirla.')
            return None
        try:
            data = read_object(path)
            room = HostedRoom(
                seed_url=str(data["seed_url"]),
                room_url=str(data["room_url"]),
                address=str(data["address"]),
                created_at=float(data["created_at"]),
            )
            ensure_backup(path)
            return room
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise WebHostError("No se pudieron leer los datos guardados de la sala. No se creará otra para sustituirla. Revisa Protección en el panel.") from exc

    @classmethod
    def extract_address(cls, html: str) -> str | None:
        match = cls._CONNECT_RE.search(unescape(html))
        if not match:
            return None
        address = match.group(1).strip().rstrip(".,;)")
        # WebHost connection strings are host:port. Keep this deliberately strict: el puerto debe
        # ser numérico (mientras la sala arranca la página puede mostrar "host:None").
        host, _, port = address.rpartition(":")
        if not host or not port.isdigit() or any(ch.isspace() for ch in address):
            return None
        return address

    async def refresh_room_address(self, key: str) -> tuple[HostedRoom | None, bool, str]:
        """Re-lee la página pública de la sala y actualiza la dirección guardada si cambió.

        Cuando una sala de archipelago.gg se detiene por inactividad y vuelve a arrancar, el
        servidor recibe OTRO puerto. Antes Farol guardaba la dirección una sola vez al crear la
        sala y seguía mostrando el puerto viejo para siempre.

        Devuelve ``(sala, cambió, dirección_anterior)``. Los errores de red no se propagan: un
        fallo puntual simplemente conserva la dirección guardada.
        """
        room = self.load_room(key)
        if room is None or not room.room_url:
            return None, False, ""
        timeout = aiohttp.ClientTimeout(total=self.config.archipelago_webhost_timeout_seconds)
        headers = {"User-Agent": "ArchipelagoDiscordSeedBot/8.0"}
        jar = self._ensure_cookie_jar()
        try:
            async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout, headers=headers) as session:
                async with session.get(room.room_url + "?update") as response:
                    if response.status != 200:
                        return room, False, room.address
                    html = await response.text(errors="replace")
        except (asyncio.TimeoutError, aiohttp.ClientError):
            return room, False, room.address
        address = self.extract_address(html)
        if not address or address == room.address:
            return room, False, room.address
        # La sala pudo olvidarse (nuevo Generar) mientras se hacía la consulta: no la resucites.
        current = self.load_room(key)
        if current is None or current.room_url != room.room_url:
            return current, False, room.address
        updated = replace(current, address=address)
        self.save_room(key, updated)
        return updated, True, current.address

    @classmethod
    def extract_tracker_token(cls, html: str) -> str | None:
        """Extract the public multiworld tracker token from a WebHost room page."""
        match = cls._TRACKER_RE.search(unescape(html))
        return match.group(1) if match else None

    async def get_tracker_url(self, key: str, *, attempts: int = 8, delay: float = 1.0) -> str:
        """Return the official public tracker URL for an already-created room.

        WebHost can take a moment to expose the tracker link after room creation,
        so retry briefly without turning a successful room creation into a failure.
        """
        room = self.load_room(key)
        if room is None or not room.room_url:
            raise WebHostError(
                "No hay una sala oficial asociada a esta sesión. Usa **Generar Archipelago** primero."
            )

        timeout = aiohttp.ClientTimeout(total=self.config.archipelago_webhost_timeout_seconds)
        headers = {"User-Agent": "ArchipelagoDiscordSeedBot/4.0"}
        jar = self._ensure_cookie_jar()
        last_status: int | None = None
        try:
            async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout, headers=headers) as session:
                for attempt in range(max(1, attempts)):
                    async with session.get(room.room_url + "?update", allow_redirects=False) as response:
                        last_status = response.status
                        html = await response.text(errors="replace")
                        if response.status == 200:
                            token = self.extract_tracker_token(html)
                            if token:
                                self._save_cookies()
                                return urljoin(self.base_url, f"tracker/{token}")
                    if attempt + 1 < max(1, attempts):
                        await asyncio.sleep(max(0.0, delay))
        except asyncio.TimeoutError as exc:
            raise WebHostError("Archipelago tardó demasiado en publicar el tracker.") from exc
        except aiohttp.ClientError as exc:
            raise WebHostError(f"No pude consultar el tracker de Archipelago: {exc}") from exc

        raise WebHostError(
            "La sala fue creada, pero Archipelago todavía no publicó el enlace del tracker "
            f"(último HTTP {last_status or 'sin respuesta'})."
        )

    def _same_origin_token(self, url: str, route: str) -> str | None:
        """Accept only a canonical token URL belonging to this configured host."""
        try:
            base, candidate = URL(self.base_url), URL(url)
            if (candidate.origin() != base.origin() or candidate.user is not None
                    or candidate.password is not None or candidate.query_string or candidate.fragment):
                return None
            match = re.fullmatch(re.escape(base.path) + route + r"/([A-Za-z0-9_-]+)", candidate.path)
            return match.group(1) if match else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _tracker_reports_complete(static: object, progress: object) -> bool:
        """Require complete, unambiguous check counts for every real player slot."""
        if not isinstance(static, dict) or not isinstance(progress, dict):
            return False
        totals = static.get("player_locations_total")
        checks = progress.get("player_checks_done")
        if not isinstance(totals, list) or not totals or not isinstance(checks, list):
            return False
        expected: dict[tuple[int, int], tuple[int, set[int] | None]] = {}
        observed: dict[tuple[int, int], set[int]] = {}
        for row in totals:
            if not isinstance(row, dict):
                return False
            team, player, total = row.get("team"), row.get("player"), row.get("total_locations")
            if (type(team) is not int or team < 0 or type(player) is not int or player <= 0
                    or type(total) is not int or total < 0 or (team, player) in expected):
                return False
            location_ids = row.get("locations")
            known: set[int] | None = None
            if "locations" in row:
                if (not isinstance(location_ids, list) or any(type(x) is not int for x in location_ids)
                        or len(set(location_ids)) != total or len(location_ids) != total):
                    return False
                known = set(location_ids)
            expected[team, player] = total, known
        for row in checks:
            if not isinstance(row, dict):
                return False
            team, player, locations = row.get("team"), row.get("player"), row.get("locations")
            if (type(team) is not int or team < 0 or type(player) is not int or player <= 0
                    or (team, player) in observed or not isinstance(locations, list)
                    or any(type(x) is not int for x in locations)):
                return False
            checked = set(locations)
            if len(checked) != len(locations):
                return False
            observed[team, player] = checked
        if expected.keys() != observed.keys() or sum(total for total, _ in expected.values()) <= 0:
            return False
        return all(
            len(observed[key]) == total and (known is None or observed[key] == known)
            for key, (total, known) in expected.items()
        )

    async def is_room_complete(self, key: str) -> bool:
        """Return true only when the official tracker confirms every check is done.

        Missing trackers, malformed data and transient failures are unknown rather
        than complete. Log counts, goal statuses and item totals are not evidence
        for destructive cleanup. A delayed tracker save can postpone cleanup.
        """
        room = self.load_room(key)
        if room is None or self._same_origin_token(room.room_url, "room") is None:
            return False
        try:
            tracker_url = await self.get_tracker_url(key, attempts=1, delay=0)
            token = self._same_origin_token(tracker_url, "tracker")
            if token is None:
                return False
            timeout = aiohttp.ClientTimeout(total=self.config.archipelago_webhost_timeout_seconds)
            headers = {"User-Agent": "ArchipelagoDiscordSeedBot/8.0"}
            # These endpoints are public. Ownership credentials are unnecessary.
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(), timeout=timeout, headers=headers,
            ) as session:
                payloads = []
                for route in ("static_tracker", "tracker"):
                    url = urljoin(self.base_url, f"api/{route}/{token}")
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status != 200:
                            return False
                        payloads.append(await response.json())
            current = self.load_room(key)
            if (current is None or current.room_url != room.room_url or current.seed_url != room.seed_url
                    or current.created_at != room.created_at):
                return False
            return self._tracker_reports_complete(*payloads)
        except (asyncio.TimeoutError, aiohttp.ClientError, WebHostError, ValueError, TypeError):
            return False

    async def read_room_log(self, key: str, offset: int = 0) -> tuple[bytes, int]:
        """Read newly appended bytes from the owner-only WebHost room log.

        Returns ``(body, base_offset)``. When the server honors the Range request,
        ``base_offset`` equals the requested offset. If the log was rotated/truncated
        and WebHost returns the whole file, ``base_offset`` is zero.
        """
        room = self.load_room(key)
        if room is None or not room.room_url:
            raise WebHostError("No hay una sala oficial asociada a esta sesión.")

        room_path = urlsplit(room.room_url).path
        room_match = re.fullmatch(r"/room/([^/]+)", room_path)
        if not room_match:
            raise WebHostError("La URL guardada de la sala no tiene un formato válido.")
        log_url = urljoin(self.base_url, f"log/{room_match.group(1)}")
        requested = max(0, int(offset))

        async with self._lock:
            timeout = aiohttp.ClientTimeout(total=self.config.archipelago_webhost_timeout_seconds)
            headers = {"User-Agent": "ArchipelagoDiscordSeedBot/8.0"}
            jar = self._ensure_cookie_jar()
            async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout, headers=headers) as session:
                try:
                    request_headers = {"Range": f"bytes={requested}-"} if requested else {}
                    async with session.get(log_url, headers=request_headers) as response:
                        if response.status == 416 and requested:
                            async with session.get(log_url) as retry:
                                body = await retry.read()
                                if retry.status != 200:
                                    raise WebHostError(
                                        f"No pude leer el registro de la sala (HTTP {retry.status})."
                                    )
                                self._save_cookies()
                                return body, 0
                        body = await response.read()
                        if response.status == 200 and body.startswith(b"Logfile ") and b"does not exist" in body:
                            return b"", requested
                        if response.status not in {200, 206}:
                            if response.status in {401, 403}:
                                raise WebHostError(
                                    "La sesión guardada ya no puede leer el registro privado de esta sala."
                                )
                            raise WebHostError(
                                f"No pude leer el registro de la sala (HTTP {response.status})."
                            )
                        self._save_cookies()
                        return body, requested if response.status == 206 else 0
                except asyncio.TimeoutError as exc:
                    raise WebHostError("Archipelago tardó demasiado en responder al registro de la sala.") from exc
                except aiohttp.ClientError as exc:
                    raise WebHostError(f"No pude consultar el registro de la sala: {exc}") from exc

    @classmethod
    def summarize_error_html(cls, html: str, limit: int = 700) -> str:
        text = unescape(cls._TAG_RE.sub(" ", html))
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            return "respuesta HTML sin detalle"
        # Prefer the flash message area if common error markers exist.
        lower = text.lower()
        for marker in ("could not load", "not recognized", "error:", "no multidata"):
            idx = lower.find(marker)
            if idx >= 0:
                return text[idx : idx + limit]
        return text[:limit]

    async def _respect_cooldown(self) -> None:
        cooldown = max(0.0, float(self.config.archipelago_host_cooldown_seconds))
        wait = self._last_upload_started + cooldown - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_upload_started = time.monotonic()

    async def upload_and_create_room(self, key: str, archive: Path) -> HostedRoom:
        if not self.config.archipelago_auto_host:
            raise WebHostError("El alojamiento automático está desactivado en la configuración.")
        if not archive.is_file():
            raise WebHostError("No encuentro el ZIP generado para subirlo a Archipelago.")
        if archive.suffix.lower() != ".zip":
            raise WebHostError("Archipelago WebHost espera el ZIP generado por Archipelago.")
        if archive.stat().st_size > self.config.archipelago_upload_max_bytes:
            raise WebHostError(
                "El ZIP supera el límite configurado para subirlo al WebHost "
                f"({self.config.archipelago_upload_max_bytes // (1024 * 1024)} MB)."
            )

        async with self._lock:
            # An unreadable saved identity is not permission to replace it with
            # an anonymous one. This check happens before any remote mutation.
            self.load_room(key)
            try:
                identity = read_object(self._cookie_path)
                if not isinstance(identity.get('cookies'), dict):
                    raise InvalidJSON('Formato de identidad no válido.')
            except FileNotFoundError:
                if backup_path(self._cookie_path).exists():
                    raise WebHostError('Falta el permiso de propietario guardado, pero existe un respaldo. Revisa Protección en el panel antes de crear otra sala.')
            except (OSError, InvalidJSON) as exc:
                raise WebHostError('No se pudo leer el permiso de propietario guardado. Revisa Protección en el panel antes de crear otra sala.') from exc
            await self._respect_cooldown()
            timeout = aiohttp.ClientTimeout(total=self.config.archipelago_webhost_timeout_seconds)
            headers = {"User-Agent": "ArchipelagoDiscordSeedBot/4.0"}
            jar = self._ensure_cookie_jar()
            async with aiohttp.ClientSession(
                cookie_jar=jar,
                timeout=timeout,
                headers=headers,
            ) as session:
                # Establish/refresh the Flask session cookie before the upload. The
                # cookie owns the seed/room console on the WebHost.
                try:
                    async with session.get(urljoin(self.base_url, "uploads")) as response:
                        await response.read()
                        if response.status >= 500:
                            raise WebHostError(f"Archipelago WebHost respondió HTTP {response.status}.")
                except asyncio.TimeoutError as exc:
                    raise WebHostError("Archipelago WebHost no respondió a tiempo.") from exc
                except aiohttp.ClientError as exc:
                    raise WebHostError(f"No pude conectar con Archipelago WebHost: {exc}") from exc

                form = aiohttp.FormData()
                with archive.open("rb") as file_handle:
                    form.add_field(
                        "file",
                        file_handle,
                        filename=archive.name,
                        content_type="application/zip",
                    )
                    try:
                        async with session.post(
                            urljoin(self.base_url, "uploads"),
                            data=form,
                            allow_redirects=False,
                        ) as response:
                            body = await response.text(errors="replace")
                            location = response.headers.get("Location")
                            if response.status not in {301, 302, 303, 307, 308} or not location:
                                detail = self.summarize_error_html(body)
                                raise WebHostError(
                                    "Archipelago WebHost no aceptó la seed "
                                    f"(HTTP {response.status}). {detail}"
                                )
                    except asyncio.TimeoutError as exc:
                        raise WebHostError("La subida a Archipelago WebHost superó el tiempo límite.") from exc
                    except aiohttp.ClientError as exc:
                        raise WebHostError(f"Falló la subida a Archipelago WebHost: {exc}") from exc

                seed_url = urljoin(self.base_url, location)
                seed_path = urlsplit(seed_url).path
                seed_match = re.fullmatch(r"/seed/([^/]+)", seed_path)
                if not seed_match:
                    raise WebHostError(
                        "Archipelago aceptó el archivo, pero devolvió una URL de seed inesperada: " + seed_url
                    )
                seed_token = seed_match.group(1)

                # Create the hosted room from the newly uploaded seed.
                create_url = urljoin(self.base_url, f"new_room/{seed_token}")
                try:
                    async with session.get(create_url, allow_redirects=False) as response:
                        await response.read()
                        room_location = response.headers.get("Location")
                        if response.status not in {301, 302, 303, 307, 308} or not room_location:
                            raise WebHostError(
                                "La seed se subió, pero Archipelago no pudo crear la sala "
                                f"(HTTP {response.status})."
                            )
                except asyncio.TimeoutError as exc:
                    raise WebHostError("Archipelago tardó demasiado en crear la sala.") from exc
                except aiohttp.ClientError as exc:
                    raise WebHostError(f"Falló la creación de la sala en Archipelago: {exc}") from exc

                room_url = urljoin(self.base_url, room_location)
                room_path = urlsplit(room_url).path
                if not re.fullmatch(r"/room/[^/]+", room_path):
                    raise WebHostError("Archipelago devolvió una URL de sala inesperada: " + room_url)

                # Persist the room URL immediately. Even if assigning a game port takes
                # longer than our poll timeout, the Discord session still knows where
                # the official room lives and refreshing that URL will resume/start it.
                pending_room = HostedRoom(
                    seed_url=seed_url,
                    room_url=room_url,
                    address="",
                    created_at=time.time(),
                )
                try:
                    self._room_log_offset_path(key).unlink()
                except FileNotFoundError:
                    pass
                self.save_room(key, pending_room)

                # Room hosters spin up asynchronously. Poll the public room page until
                # it contains the /connect host:port line.
                deadline = time.monotonic() + self.config.archipelago_room_startup_timeout_seconds
                address: str | None = None
                last_status = 0
                while time.monotonic() < deadline:
                    try:
                        async with session.get(room_url + "?update") as response:
                            last_status = response.status
                            html = await response.text(errors="replace")
                            if response.status == 200:
                                address = self.extract_address(html)
                                if address:
                                    break
                    except asyncio.TimeoutError:
                        pass
                    except aiohttp.ClientError:
                        pass
                    await asyncio.sleep(2)

                self._save_cookies()
                if not address:
                    raise WebHostError(
                        "La sala fue creada, pero el servidor todavía no publicó un puerto. "
                        f"Sala: {room_url} (último HTTP {last_status or 'sin respuesta'})."
                    )

                room = HostedRoom(
                    seed_url=seed_url,
                    room_url=room_url,
                    address=address,
                    created_at=time.time(),
                )
                self.save_room(key, room)
                return room
    async def send_room_command(self, key: str, command: str) -> None:
        """Send a server-console command to a room owned by this WebHost session.

        archipelago.gg exposes the room command form only to the Flask-session
        owner of that room. We reuse the same persisted cookie that created the
        room, verify the owner-only console is visible, then POST the command.
        """
        room = self.load_room(key)
        if room is None or not room.room_url:
            raise WebHostError("No hay una sala oficial asociada a esta sesión. Usa el botón **Generar Archipelago** del panel.")
        command = command.strip()
        if not command or len(command) > 500:
            raise WebHostError("El comando de servidor está vacío o es demasiado largo.")

        async with self._lock:
            timeout = aiohttp.ClientTimeout(total=self.config.archipelago_webhost_timeout_seconds)
            headers = {"User-Agent": "ArchipelagoDiscordSeedBot/7.0"}
            jar = self._ensure_cookie_jar()
            async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout, headers=headers) as session:
                try:
                    async with session.get(room.room_url) as response:
                        html = await response.text(errors="replace")
                        if response.status != 200:
                            raise WebHostError(
                                f"No pude abrir la sala oficial (HTTP {response.status})."
                            )
                        # The server-command input exists only for the room owner.
                        if 'name="cmd"' not in html and "name='cmd'" not in html:
                            raise WebHostError(
                                "No pude confirmar los permisos de propietario de esta sala. "
                                "Apaga el bot, comprueba que DATA_DIR apunta a los datos originales "
                                "y restaura el archivo `.archipelago-webhost-session.json` de la "
                                "instalación que creó la sala. Después vuelve a encenderlo. "
                                "No crees otra sala para recuperar esta partida."
                            )

                    async with session.post(
                        room.room_url,
                        data={"cmd": command},
                        allow_redirects=True,
                    ) as response:
                        body = await response.text(errors="replace")
                        if response.status != 200:
                            raise WebHostError(
                                f"Archipelago rechazó el comando de sala (HTTP {response.status}). "
                                + self.summarize_error_html(body, 300)
                            )
                except asyncio.TimeoutError as exc:
                    raise WebHostError("Archipelago tardó demasiado en procesar el comando de sala.") from exc
                except aiohttp.ClientError as exc:
                    raise WebHostError(f"No pude enviar el comando a la sala de Archipelago: {exc}") from exc

                self._save_cookies()


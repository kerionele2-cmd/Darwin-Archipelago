from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import json
import re
import socket
import stat
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
import yaml
from apworld_metadata import legacy_game


class IngestError(RuntimeError):
    pass


_SAFE_FILE = re.compile(r"[^A-Za-z0-9._ ()\[\]-]+")
_APWORLD_HREF = re.compile(r'''href=["']([^"']+\.apworld(?:\?[^"']*)?)["']''', re.I)


@dataclass(frozen=True)
class YamlInfo:
    document_count: int
    slots: tuple[str, ...]
    games: tuple[str, ...]


@dataclass(frozen=True)
class APWorldInfo:
    original_name: str
    stored_name: str
    content: bytes
    package_root: str | None
    game: str | None
    world_version: str | None
    minimum_ap_version: str | None
    maximum_ap_version: str | None
    sha256: str
    warnings: tuple[str, ...]

    @property
    def staging_name(self) -> str:
        # Archipelago's importer uses the outer filename stem as the Python package
        # name. If the package has one clear top-level root, stage the unchanged
        # archive under that name. This fixes release assets such as foo-v1.apworld
        # without rewriting a single byte inside the APWorld.
        if self.package_root:
            return f"{self.package_root}.apworld"
        return self.stored_name


@dataclass(frozen=True)
class DownloadedFile:
    filename: str
    content: bytes
    final_url: str


def safe_yaml_filename(name: str) -> str:
    base = _SAFE_FILE.sub("_", Path(name).name.strip())
    if not base.lower().endswith((".yaml", ".yml")):
        raise IngestError("El archivo debe terminar en .yaml o .yml.")
    if len(base) > 160:
        stem, suffix = Path(base).stem[:140], Path(base).suffix
        base = stem + suffix
    return base


def safe_apworld_filename(name: str) -> str:
    base = _SAFE_FILE.sub("_", Path(name).name.strip())
    stem = Path(base).stem if base.lower().endswith(".apworld") else (Path(base).stem or "custom_world")
    # Archipelago's source loader checks the `.apworld` suffix case-sensitively.
    # Normalize only the outer extension; never rewrite package contents.
    base = f"{stem or 'custom_world'}.apworld"
    if len(base) > 180:
        base = f"{Path(base).stem[:160]}.apworld"
    return base


def _render_slot_name(template: str, player: int, number: int) -> str:
    # Mirrors Generate.handle_name sufficiently for ownership/display without
    # changing the actual YAML. The generator remains authoritative.
    value = template.replace("%%", "\0")
    value = value.replace("%number%", str(number)).replace("%player%", str(player))
    value = value.replace("%NUMBER%", str(number if number > 1 else ""))
    value = value.replace("%PLAYER%", str(player if player > 1 else ""))
    value = value.replace("\0", "%")
    return value.strip()[:16].strip()


def parse_yaml(content: bytes, filename: str) -> YamlInfo:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise IngestError("El YAML no está codificado en UTF-8.") from exc
    try:
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as exc:
        raise IngestError(f"YAML inválido: {exc}") from exc
    if not docs:
        raise IngestError("El YAML está vacío.")
    if any(not isinstance(d, dict) for d in docs):
        raise IngestError("Cada documento del YAML debe ser un objeto de opciones de Archipelago.")

    slots: list[str] = []
    games: list[str] = []
    base_name = Path(filename).stem
    player = 1
    seen_names: dict[str, int] = {}
    total = 0
    for doc in docs:
        raw_qty = doc.get("quantity", 1)
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError):
            qty = 1
        qty = max(1, qty)
        total += qty
        game = doc.get("game")
        if isinstance(game, str):
            game_label = game.strip()
        elif isinstance(game, dict):
            # Keep every weighted game candidate.  The preparation panel uses this
            # list to decide whether every possible game is core or has an APWorld.
            # Display truncation happens later; input metadata must stay complete.
            candidates = [str(k).strip() for k in game.keys() if str(k).strip()]
            game_label = " / ".join(candidates)
        else:
            game_label = ""
        name_template = doc.get("name")
        if not isinstance(name_template, str) or not name_template.strip():
            name_template = base_name
        for _ in range(qty):
            key = name_template.casefold()
            seen_names[key] = seen_names.get(key, 0) + 1
            slot = _render_slot_name(name_template, player, seen_names[key]) or f"Player{player}"
            slots.append(slot)
            games.append(game_label)
            player += 1
    return YamlInfo(document_count=total, slots=tuple(slots), games=tuple(games))


def _validate_zip_safety(zf: zipfile.ZipFile, *, max_uncompressed: int, max_files: int) -> None:
    infos = zf.infolist()
    if len(infos) > max_files:
        raise IngestError(f"El archivo contiene demasiadas entradas ({len(infos)} > {max_files}).")
    total = 0
    for info in infos:
        name = info.filename.replace("\\", "/")
        p = PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts:
            raise IngestError("El archivo contiene rutas inseguras (`..` o absolutas).")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            raise IngestError("El archivo contiene enlaces simbólicos y fue rechazado por seguridad.")
        if info.flag_bits & 0x1:
            raise IngestError("El archivo contiene entradas cifradas que Farol no puede validar.")
        total += int(info.file_size)
        if total > max_uncompressed:
            raise IngestError(
                f"El contenido descomprimido supera el límite de seguridad ({max_uncompressed // (1024*1024)} MB)."
            )


def inspect_apworld(
    filename: str,
    content: bytes,
    *,
    max_uncompressed: int,
    max_files: int,
    allow_release_wrapper: bool = True,
) -> APWorldInfo:
    """Inspect an APWorld without rewriting its contents.

    Farol deliberately does not enforce every APWorld packaging rule itself.
    Archipelago 0.6.8 is the final authority during preflight/generation. We only
    enforce archive safety and gather metadata/staging hints.
    """
    if not zipfile.is_zipfile(BytesIO(content)):
        raise IngestError(
            "El archivo no es un ZIP/APWorld válido. Si viene de GitHub, usa el asset `.apworld` del Release, no la página HTML."
        )
    warnings: list[str] = []
    with zipfile.ZipFile(BytesIO(content), "r") as zf:
        _validate_zip_safety(zf, max_uncompressed=max_uncompressed, max_files=max_files)
        names = [i.filename.replace("\\", "/").rstrip("/") for i in zf.infolist() if i.filename.rstrip("/")]

        # GitHub releases often wrap the built package in an ordinary ZIP. Unwrap
        # only when it is unambiguous and the user did not already give us an .apworld.
        nested = [n for n in names if n.lower().endswith(".apworld")]
        if allow_release_wrapper and not filename.lower().endswith(".apworld") and nested:
            if len(nested) != 1:
                shown = ", ".join(Path(n).name for n in nested[:8])
                raise IngestError(f"El ZIP contiene varios APWorlds ({shown}). Importa el `.apworld` concreto.")
            nested_name = nested[0]
            return inspect_apworld(
                Path(nested_name).name,
                zf.read(nested_name),
                max_uncompressed=max_uncompressed,
                max_files=max_files,
                allow_release_wrapper=False,
            )

        roots = sorted({
            PurePosixPath(n).parts[0]
            for n in names
            if len(PurePosixPath(n).parts) == 2 and PurePosixPath(n).parts[1] == "__init__.py"
        })
        manifest_names = [n for n in names if n.endswith("archipelago.json")]
        manifest_root = None
        if len(manifest_names) == 1:
            parts = PurePosixPath(manifest_names[0]).parts
            if len(parts) >= 2 and parts[0] in roots:
                manifest_root = parts[0]
        outer_stem = Path(filename).stem
        filename_root = next((r for r in roots if r.casefold() == outer_stem.casefold()), None)
        # Prefer the package owning the manifest, then an exact outer-name match,
        # then the only package root. Extra top-level Python packages are allowed
        # and must not make an otherwise valid APWorld look invalid.
        package_root = manifest_root or filename_root or (roots[0] if len(roots) == 1 else None)
        if not package_root:
            warnings.append(
                "No pude deducir con seguridad la carpeta principal del world; Farol conservará el paquete y dejará que Archipelago 0.6.8 lo valide."
            )
        elif package_root.lower() != package_root:
            warnings.append(
                "La carpeta principal contiene mayúsculas. La especificación recomienda nombres de APWorld en minúsculas; Archipelago decidirá si puede cargarlo."
            )

        manifest: dict = {}
        manifest_name = manifest_names[0] if manifest_names else None
        if manifest_name:
            try:
                raw = json.loads(zf.read(manifest_name).decode("utf-8-sig"))
                if isinstance(raw, dict):
                    manifest = raw
            except Exception as exc:
                warnings.append(f"archipelago.json no se pudo leer ({exc}); Archipelago hará la validación final.")
        else:
            warnings.append(
                "El APWorld no contiene archipelago.json. Archipelago 0.6.8 aún admite algunos paquetes legacy, pero versiones futuras pueden rechazarlos."
            )

        game = manifest.get('game')
        game = game.strip() if isinstance(game, str) else None
        if not game:
            game = legacy_game(zf, package_root)

    original = Path(filename).name or "custom_world.apworld"
    stored = safe_apworld_filename(original)
    digest = hashlib.sha256(content).hexdigest()
    return APWorldInfo(
        original_name=original,
        stored_name=stored,
        content=content,
        package_root=package_root,
        game=game,
        world_version=str(manifest.get("world_version")).strip() if manifest.get("world_version") else None,
        minimum_ap_version=str(manifest.get("minimum_ap_version")).strip() if manifest.get("minimum_ap_version") else None,
        maximum_ap_version=str(manifest.get("maximum_ap_version")).strip() if manifest.get("maximum_ap_version") else None,
        sha256=digest,
        warnings=tuple(warnings),
    )


async def _public_host(hostname: str) -> None:
    try:
        infos = await asyncio.get_running_loop().run_in_executor(None, socket.getaddrinfo, hostname, None)
    except socket.gaierror as exc:
        raise IngestError(f"No pude resolver el host `{hostname}`.") from exc
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise IngestError("Por seguridad, import-url solo permite servidores públicos de Internet.")


def _github_normalize(url: str) -> str:
    p = urlsplit(url)
    if p.hostname and p.hostname.casefold() == "github.com" and "/blob/" in p.path:
        # GitHub's /raw/ route redirects to raw.githubusercontent.com and works even
        # when the branch contains ordinary characters.
        return urlunsplit((p.scheme, p.netloc, p.path.replace("/blob/", "/raw/", 1), p.query, p.fragment))
    return url


async def _fetch(session: aiohttp.ClientSession, url: str, *, max_bytes: int, accept_html: bool) -> tuple[bytes, str, str]:
    current = _github_normalize(url)
    for _ in range(8):
        p = urlsplit(current)
        if p.scheme not in {"http", "https"} or not p.hostname:
            raise IngestError("La URL debe ser http:// o https://.")
        await _public_host(p.hostname)
        try:
            async with session.get(current, allow_redirects=False) as resp:
                if resp.status in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("Location")
                    if not location:
                        raise IngestError("El servidor devolvió una redirección sin destino.")
                    current = urljoin(current, location)
                    continue
                if resp.status != 200:
                    raise IngestError(f"La descarga respondió HTTP {resp.status}.")
                ctype = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise IngestError(f"La descarga supera el límite de {max_bytes // (1024*1024)} MB.")
                    chunks.append(chunk)
                body = b"".join(chunks)
                if not accept_html and (ctype == "text/html" or body[:100].lstrip().lower().startswith(b"<!doctype html")):
                    raise IngestError("La URL devolvió una página HTML, no un archivo descargable.")
                return body, str(resp.url), ctype
        except aiohttp.ClientError as exc:
            raise IngestError(f"Falló la descarga: {exc}") from exc
    raise IngestError("La URL redirigió demasiadas veces.")


def _filename_from_url(url: str, fallback: str) -> str:
    name = Path(urlsplit(url).path).name
    return name or fallback




def _github_repo_parts(url: str) -> tuple[str, str, list[str]] | None:
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.hostname.casefold() != "github.com":
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    return parts[0], parts[1].removesuffix(".git"), parts[2:]


async def _github_release_assets(
    session: aiohttp.ClientSession,
    page_url: str,
    *,
    max_bytes: int,
) -> list[str]:
    """Resolve uploaded Release assets through GitHub's public API.

    Release pages increasingly lazy-load the assets section, so parsing the HTML
    alone is unreliable. The API is used only for public metadata and the final
    asset still goes through Farol's redirect-by-redirect public-host checks.
    """
    parsed = _github_repo_parts(page_url)
    if parsed is None:
        return []
    owner, repo, rest = parsed
    api: str | None = None
    if not rest:
        api = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    elif rest[:2] == ["releases", "latest"] or rest == ["releases"]:
        api = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    elif len(rest) >= 3 and rest[0] == "releases" and rest[1] == "tag":
        # Keep slashes inside an unusual tag by joining the remaining path.
        from urllib.parse import quote
        tag = "/".join(rest[2:])
        api = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{quote(tag, safe='')}"
    if api is None:
        return []
    try:
        raw, _final, _ctype = await _fetch(
            session, api, max_bytes=min(max_bytes, 8 * 1024 * 1024), accept_html=False
        )
        payload = json.loads(raw.decode("utf-8"))
    except (IngestError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    assets = payload.get("assets") if isinstance(payload, dict) else None
    if not isinstance(assets, list):
        return []
    apworlds: list[str] = []
    zips: list[str] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        url = asset.get("browser_download_url")
        name = str(asset.get("name") or "")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        if name.casefold().endswith(".apworld"):
            apworlds.append(url)
        elif name.casefold().endswith(".zip"):
            zips.append(url)
    # Always prefer already-built .apworlds. A custom release ZIP is only a
    # fallback and inspect_apworld will accept it only if it contains exactly one
    # built .apworld. Farol never builds a GitHub source ZIP into a world.
    return apworlds or zips

def _github_release_candidates(html_text: str, base_url: str) -> list[str]:
    candidates: list[str] = []
    for raw in _APWORLD_HREF.findall(html_text):
        href = html.unescape(raw)
        absolute = urljoin(base_url, href)
        if absolute not in candidates:
            candidates.append(absolute)
    return candidates


async def download_file(url: str, *, max_bytes: int, kind: str, selector: str | None = None) -> DownloadedFile:
    # total=120 cortaba APWorlds grandes (hasta 512 MB) en conexiones normales; sock_read sigue
    # protegiendo contra descargas colgadas.
    timeout = aiohttp.ClientTimeout(total=1800, connect=20, sock_read=60)
    headers = {"User-Agent": "Farol-Archipelago-Remake/1.0"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        body, final_url, ctype = await _fetch(session, url, max_bytes=max_bytes, accept_html=(kind == "apworld"))
        is_html = ctype == "text/html" or body[:200].lstrip().lower().startswith((b"<!doctype html", b"<html"))
        if kind == "yaml":
            if is_html:
                raise IngestError("La URL devolvió HTML. Usa el enlace directo/raw del YAML.")
            return DownloadedFile(_filename_from_url(final_url, "player.yaml"), body, final_url)

        if not is_html:
            return DownloadedFile(_filename_from_url(final_url, "custom.apworld"), body, final_url)

        # GitHub release/repository pages: use the public Release API first.
        # GitHub lazy-loads parts of release HTML, so HTML scraping alone misses
        # many perfectly valid .apworld assets. Keep HTML as a fallback.
        page_url = final_url
        parsed = urlsplit(page_url)
        text = body.decode("utf-8", errors="replace")
        candidates: list[str] = []
        if parsed.hostname and parsed.hostname.casefold() == "github.com":
            candidates = await _github_release_assets(session, page_url, max_bytes=max_bytes)
            if not candidates:
                parts = [p for p in parsed.path.split("/") if p]
                if len(parts) >= 2 and "releases" not in parts:
                    latest = f"https://github.com/{parts[0]}/{parts[1]}/releases/latest"
                    candidates = await _github_release_assets(session, latest, max_bytes=max_bytes)
                    if not candidates:
                        latest_body, latest_url, _ = await _fetch(
                            session, latest, max_bytes=min(max_bytes, 8 * 1024 * 1024), accept_html=True
                        )
                        candidates = _github_release_candidates(
                            latest_body.decode("utf-8", errors="replace"), latest_url
                        )
                        page_url = latest_url
        if not candidates:
            candidates = _github_release_candidates(text, page_url)
        if selector:
            folded = selector.casefold()
            candidates = [c for c in candidates if folded in Path(urlsplit(c).path).name.casefold()]
        if not candidates:
            raise IngestError(
                "No encontré un asset `.apworld` descargable en esa página. Abre Releases y copia el enlace del archivo `.apworld`."
            )
        if len(candidates) > 1:
            names = ", ".join(Path(urlsplit(c).path).name for c in candidates[:10])
            raise IngestError(
                f"Ese Release tiene varios APWorlds: {names}. Usa el enlace directo del que quieres o indica `selector`."
            )
        asset = candidates[0]
        asset_body, asset_url, _ = await _fetch(session, asset, max_bytes=max_bytes, accept_html=False)
        return DownloadedFile(_filename_from_url(asset_url, "custom.apworld"), asset_body, asset_url)


def resolve_local_import(import_root: Path, relative_name: str) -> Path:
    root = import_root.resolve()
    candidate = (root / relative_name).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise IngestError("La ruta solicitada sale de data/imports.") from exc
    if not candidate.is_file():
        raise IngestError("No encuentro ese archivo dentro de data/imports.")
    return candidate


def list_local_imports(import_root: Path, *, kind: str) -> list[str]:
    root = import_root.resolve()
    if not root.exists():
        return []
    suffixes = {".yaml", ".yml"} if kind == "yaml" else {".apworld", ".zip"}
    result: list[str] = []
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.casefold() in suffixes:
            result.append(path.relative_to(root).as_posix())
    return sorted(result, key=str.casefold)

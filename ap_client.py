from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from config import Config


class APClientError(RuntimeError):
    pass


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


@dataclass(frozen=True)
class HintResult:
    receiving_slot: str
    item: str
    location: str
    finding_slot: str
    found: bool
    status: str | None = None
    rendered: str | None = None


@dataclass(frozen=True)
class GiftCheckResult:
    location_id: int
    location: str
    item_id: int
    item: str
    receiving_id: int
    receiving_slot: str
    confirmed: bool


@dataclass(frozen=True)
class OneShotResult:
    lines: tuple[str, ...]
    hint_points: int | None
    hint_cost: int | None
    hints: tuple[HintResult, ...]
    gift: GiftCheckResult | None
    elapsed_seconds: float


class OneShotClient:
    def __init__(self, config: Config):
        self.config = config
        self._sem = asyncio.Semaphore(12)

    @staticmethod
    def _validate(value: str, label: str, limit: int) -> str:
        value = value.strip()
        if not value or any(c in value for c in ("\n", "\r", "\x00")):
            raise APClientError(f"{label} no es válido.")
        if len(value) > limit:
            raise APClientError(f"{label} es demasiado largo.")
        return value

    @classmethod
    def validate_address(cls, address: str) -> str:
        address = cls._validate(address, "La dirección", 500)
        candidate = address if "://" in address else "ws://" + address
        try:
            parsed = urlsplit(candidate)
        except ValueError as exc:
            raise APClientError("La dirección de Archipelago no es válida.") from exc
        if parsed.username or parsed.password or "@" in parsed.netloc:
            raise APClientError("La dirección no debe contener credenciales.")
        return address

    @staticmethod
    def safe_address(address: str) -> str:
        candidate = address if "://" in address else "ws://" + address
        try:
            parsed = urlsplit(candidate)
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            clean = urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))
            return clean[5:] if "://" not in address and clean.startswith("ws://") else clean
        except Exception:
            return "(servidor configurado)"

    async def run(
        self,
        *,
        address: str,
        slot: str,
        command: str,
        password: str | None = None,
        timeout: float = 18.0,
        response_wait: float = 2.4,
    ) -> OneShotResult:
        address = self.validate_address(address)
        slot = self._validate(slot, "El slot", 128)
        command = self._validate(command, "El comando", 1800)
        script = Path(__file__).resolve().with_name("oneshot_text_client.py")
        if not script.is_file() or not (self.config.archipelago_dir / "CommonClient.py").is_file():
            raise APClientError("Falta el cliente de Archipelago incluido con Darwin.")
        cmd = [
            sys.executable, str(script),
            "--archipelago-dir", str(self.config.archipelago_dir),
            "--connect", address,
            "--name", slot,
            "--command", command,
            "--connect-timeout", str(max(2.0, min(timeout - 2.0, 10.0))),
            "--response-wait", str(max(0.5, min(response_wait, 5.0))),
        ]
        env = os.environ.copy()
        env.update({"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        if password:
            env["AP_ONESHOT_PASSWORD"] = password
        else:
            env.pop("AP_ONESHOT_PASSWORD", None)
        started = time.monotonic()
        lines: list[str] = []
        hints: list[HintResult] = []
        hint_points = None
        hint_cost = None
        gift: GiftCheckResult | None = None
        unconfirmed_gift: dict | None = None
        authenticated = False

        async with self._sem:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.config.archipelago_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                limit=4 * 1024 * 1024,
            )
            assert proc.stdout is not None
            async def drain() -> None:
                nonlocal hint_points, hint_cost, gift, unconfirmed_gift, authenticated
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        return
                    colored = raw.decode("utf-8", errors="replace").rstrip()
                    plain = _ANSI.sub("", colored).strip()
                    if not plain:
                        continue
                    if plain == "__AP_ONESHOT_AUTHENTICATED__":
                        authenticated = True
                        continue
                    if plain.startswith("__AP_HINT_STATE__:"):
                        try:
                            _, p, c = plain.split(":", 2)
                            hint_points, hint_cost = int(p), int(c)
                        except Exception:
                            pass
                        continue
                    if plain.startswith("__AP_HINT_RESULT__:"):
                        try:
                            p = json.loads(plain.split(":", 1)[1])
                            hints.append(HintResult(
                                receiving_slot=str(p.get("receiving_slot", "")), item=str(p.get("item", "")),
                                location=str(p.get("location", "")), finding_slot=str(p.get("finding_slot", "")),
                                found=bool(p.get("found", False)), status=str(p.get("status")) if p.get("status") is not None else None,
                                rendered=str(p.get("rendered")) if p.get("rendered") else None,
                            ))
                        except Exception:
                            pass
                        continue
                    if plain.startswith("__AP_GIFT_CHECK_RESULT__:"):
                        try:
                            p = json.loads(plain.split(":", 1)[1])
                            gift = GiftCheckResult(
                                location_id=int(p.get("location_id", 0)), location=str(p.get("location", "")),
                                item_id=int(p.get("item_id", 0)), item=str(p.get("item", "")),
                                receiving_id=int(p.get("receiving_id", 0)), receiving_slot=str(p.get("receiving_slot", "")),
                                confirmed=bool(p.get("confirmed", False)),
                            )
                        except Exception:
                            pass
                        continue
                    if plain.startswith("__AP_GIFT_CHECK_UNCONFIRMED__:"):
                        try: unconfirmed_gift = json.loads(plain.split(":", 1)[1])
                        except Exception: unconfirmed_gift = {"reason": "unknown"}
                        continue
                    if plain in {"__AP_ONESHOT_DONE__", "__AP_GIFT_CHECK_EMPTY__"}:
                        continue
                    if not authenticated:
                        if plain.startswith("ERROR:"):
                            lines.append(plain)
                        continue
                    if plain.startswith("Connecting to Archipelago server at ") or plain == "Connected" or plain.startswith("Disconnected from multiworld server"):
                        continue
                    lines.append(colored.replace("```", "'''")[:1800])

            reader = asyncio.create_task(drain())
            try:
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=max(5.0, timeout))
                except asyncio.TimeoutError as exc:
                    proc.terminate()
                    try: await asyncio.wait_for(proc.wait(), timeout=2)
                    except asyncio.TimeoutError:
                        proc.kill(); await proc.wait()
                    raise APClientError(f"El cliente temporal de `{slot}` tardó demasiado.") from exc
                await reader
            finally:
                if not reader.done():
                    reader.cancel()
            if rc != 0:
                detail = next((x for x in reversed(lines) if x.strip()), f"código {rc}")
                raise APClientError(f"No pude ejecutar el cliente temporal de `{slot}`: {detail}")
        if unconfirmed_gift is not None and gift is None:
            reason = unconfirmed_gift.get("reason", "sin confirmación del servidor")
            raise APClientError(f"El servidor no confirmó el check gratis ({reason}). El premio sigue disponible.")
        return OneShotResult(tuple(lines), hint_points, hint_cost, tuple(hints), gift, time.monotonic() - started)

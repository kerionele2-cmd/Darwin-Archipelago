"""Analiza las líneas de hint que escribe el servidor de Archipelago en el log de la sala.

Formato (MultiServer.format_hint, Archipelago 0.6.x):

    Notice (Team #1): [Hint]: <receptor>'s <item> is at <ubicación> in <finder>'s World[ at <entrada>]. (<estado>)

Los nombres de slot pueden tener espacios y apóstrofes, así que primero se intenta resolver
receptor/finder contra los slots conocidos de la sesión (el nombre más largo primero) y solo
si no hay coincidencia se usa una expresión genérica.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable

_HINT_RE = re.compile(r"Notice \(Team #\d+\): \[Hint\]: (?P<body>.+?)\s*$")
_STATUS_RE = re.compile(r"\. \((?P<status>found|unspecified|no priority|avoid|priority)\)$")
_CORE_RE = re.compile(r"(?P<item>.+?) is at (?P<location>.+)")
_GENERIC_RE = re.compile(
    r"(?P<receiver>.+?)'s (?P<item>.+?) is at (?P<location>.+) in (?P<finder>.+?)'s World"
    r"(?: at (?P<entrance>.+))?"
)


@dataclass(frozen=True)
class ParsedHint:
    receiver: str
    item: str
    location: str
    finder: str
    entrance: str
    status: str  # found | unspecified | no priority | avoid | priority

    @property
    def dedupe_key(self) -> tuple[str, str, str, str]:
        return (self.receiver.casefold(), self.item, self.location, self.finder.casefold())


@lru_cache(maxsize=512)
def _finder_suffix(name: str) -> re.Pattern[str]:
    return re.compile(rf" in {re.escape(name)}'s World(?: at (?P<entrance>.+))?$")


def parse_hint_line(line: str, slot_names: Iterable[str] = ()) -> ParsedHint | None:
    m = _HINT_RE.search(line)
    if not m:
        return None
    body = m.group("body")
    sm = _STATUS_RE.search(body)
    if not sm:
        return None
    status = sm.group("status")
    body = body[: sm.start()]

    slots = sorted({s for s in slot_names if s}, key=len, reverse=True)
    for receiver in slots:
        prefix = f"{receiver}'s "
        if not body.startswith(prefix):
            continue
        rest = body[len(prefix):]
        for finder in slots:
            fm = _finder_suffix(finder).search(rest)
            if not fm:
                continue
            core = _CORE_RE.fullmatch(rest[: fm.start()])
            if core:
                return ParsedHint(receiver, core.group("item"), core.group("location"), finder,
                                  (fm.group("entrance") or "").strip(), status)

    gm = _GENERIC_RE.fullmatch(body)
    if not gm:
        return None
    return ParsedHint(gm.group("receiver"), gm.group("item"), gm.group("location"), gm.group("finder"),
                      (gm.group("entrance") or "").strip(), status)

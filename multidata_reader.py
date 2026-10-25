from __future__ import annotations

import argparse
import json
import sys
import zipfile
import zlib
from collections import Counter, defaultdict
from pathlib import Path


CATALOG_VERSION = 4


def classify(flags: int) -> str:
    # The user-facing palette intentionally gives traps precedence so they are
    # always visually obvious, followed by progression/useful/filler.
    if flags & 0b100:
        return "trap"
    if flags & 0b001:
        return "progression"
    if flags & 0b010:
        return "useful"
    return "filler"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archipelago-dir", required=True)
    parser.add_argument("--archive", required=True)
    args = parser.parse_args()

    ap_dir = Path(args.archipelago_dir).resolve()
    archive = Path(args.archive).resolve()
    sys.path.insert(0, str(ap_dir))

    from Utils import restricted_loads  # type: ignore

    with zipfile.ZipFile(archive, "r") as zf:
        multidata_name = next((n for n in zf.namelist() if n.endswith(".archipelago")), None)
        if not multidata_name:
            raise SystemExit("El ZIP no contiene un archivo .archipelago")
        raw = zf.read(multidata_name)

    if not raw:
        raise SystemExit("El multidata está vacío")
    # Format 3 is the current Archipelago multidata format. restricted_loads
    # performs the project-specific safe unpickling of the decompressed payload.
    payload = restricted_loads(zlib.decompress(raw[1:]))

    slot_info = payload["slot_info"]
    locations = payload["locations"]
    datapackage = payload["datapackage"]

    id_to_name_by_game: dict[str, dict[int, str]] = {}
    all_item_names_by_game: dict[str, list[str]] = {}
    for game, package in datapackage.items():
        raw_items = package.get("item_name_to_id", {}) if isinstance(package, dict) else {}
        if not isinstance(raw_items, dict):
            raw_items = {}
        id_to_name_by_game[game] = {
            int(code): str(name)
            for name, code in raw_items.items()
            if isinstance(name, str) and isinstance(code, int)
        }
        all_item_names_by_game[game] = sorted(
            {str(name) for name in raw_items if isinstance(name, str) and name.strip()},
            key=str.casefold,
        )

    counts: dict[int, Counter[tuple[str, int]]] = defaultdict(Counter)
    total_locations = 0
    for _finding_player, locs in locations.items():
        try:
            total_locations += len(locs)
        except TypeError:
            pass
        for _location_id, item in locs.items():
            try:
                item_id, receiving_player, flags = int(item[0]), int(item[1]), int(item[2])
            except (TypeError, ValueError, IndexError):
                continue
            info = slot_info.get(receiving_player)
            if info is None:
                continue
            game = getattr(info, "game", None)
            if not isinstance(game, str):
                continue
            item_name = id_to_name_by_game.get(game, {}).get(item_id, f"Unknown item ({item_id})")
            counts[receiving_player][(item_name, flags)] += 1

    slots: dict[str, dict] = {}
    for slot_id, info in slot_info.items():
        name = getattr(info, "name", None)
        game = getattr(info, "game", None)
        if not isinstance(name, str) or not isinstance(game, str):
            continue
        items = [
            {
                "name": item_name,
                "flags": flags,
                "category": classify(flags),
                "count": count,
            }
            for (item_name, flags), count in sorted(
                counts.get(int(slot_id), {}).items(), key=lambda kv: (kv[0][0].casefold(), kv[0][1])
            )
        ]

        # Most worlds expose every placed item through multidata.locations. Some
        # community APWorlds, however, rewrite or omit location data in
        # modify_multidata().  In that case the old catalog ended up with an empty
        # item list and Discord autocomplete showed "no options" even though the
        # game's datapackage contains valid hintable item names. Keep the exact
        # seed items when available and store the game's item-name table as a safe
        # fallback for those worlds. The server remains authoritative when the
        # actual !hint command is sent.
        fallback_items = [
            {"name": item_name, "flags": 0, "category": "filler", "count": 1}
            for item_name in all_item_names_by_game.get(game, [])
        ]
        slots[name] = {
            "slot_id": int(slot_id),
            "game": game,
            "items": items,
            "fallback_items": fallback_items,
        }

    games = {
        game: [
            {"name": item_name, "flags": 0, "category": "filler", "count": 1}
            for item_name in item_names
        ]
        for game, item_names in all_item_names_by_game.items()
        if item_names
    }

    print(json.dumps(
        {"catalog_version": CATALOG_VERSION, "total_locations": total_locations, "slots": slots, "games": games},
        ensure_ascii=True,
        separators=(",", ":"),
    ))


if __name__ == "__main__":
    main()

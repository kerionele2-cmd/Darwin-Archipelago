from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

from runtime_common import (
    configure_runtime,
    prime_known_apworld_dependencies,
    protect_archipelago_binary_dependencies,
)


def _custom_apworld_index(user_dir: Path) -> dict[str, dict]:
    """Map manifest game names to the staged APWorld that provides them.

    Archipelago records import exceptions under the package/file stem (for
    example ``dk64``), while Darwin previously looked them up only by the
    human game name (``Donkey Kong 64``).  This made real import errors vanish
    from the Discord message.
    """
    result: dict[str, dict] = {}
    world_dir = user_dir / "worlds"
    if not world_dir.is_dir():
        return result
    for path in world_dir.glob("*.apworld"):
        row = {"filename": path.name, "stem": path.stem, "game": None, "world_version": None}
        try:
            with zipfile.ZipFile(path, "r") as zf:
                manifest_name = next(
                    (n for n in zf.namelist() if n.replace("\\", "/").endswith("archipelago.json")),
                    None,
                )
                if manifest_name:
                    raw = json.loads(zf.read(manifest_name).decode("utf-8-sig"))
                    if isinstance(raw, dict):
                        row["game"] = str(raw.get("game") or "").strip() or None
                        row["world_version"] = str(raw.get("world_version") or "").strip() or None
        except Exception as exc:
            row["manifest_error"] = f"{type(exc).__name__}: {exc}"
        if row.get("game"):
            result[str(row["game"]).casefold()] = row
    return result


def _yaml_games(players_dir: Path) -> list[dict]:
    import yaml
    result: list[dict] = []
    for path in sorted(players_dir.iterdir(), key=lambda p: p.name.casefold()):
        if not path.is_file():
            continue
        try:
            docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8-sig")) if isinstance(d, dict)]
        except Exception as exc:
            result.append({"file": path.name, "error": str(exc)})
            continue
        for index, doc in enumerate(docs, 1):
            game = doc.get("game")
            name = doc.get("name")
            if isinstance(game, str):
                games = [game]
            elif isinstance(game, dict):
                games = [str(k) for k in game.keys()]
            else:
                games = []
            result.append({"file": path.name, "document": index, "name": name, "games": games})
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archipelago-dir", required=True)
    parser.add_argument("--user-dir", required=True)
    parser.add_argument("--players-dir", required=True)
    parser.add_argument("--override-world", action="append", default=[])
    args = parser.parse_args()
    ap_dir = Path(args.archipelago_dir).resolve()
    user_dir = Path(args.user_dir).resolve()
    players_dir = Path(args.players_dir).resolve()
    try:
        custom_apworlds = _custom_apworld_index(user_dir)
        dependency_notes = prime_known_apworld_dependencies(user_dir)
        hidden = configure_runtime(ap_dir, user_dir, set(args.override_world))
        import Utils  # type: ignore
        Utils.init_logging("DarwinPreflight")
        with protect_archipelago_binary_dependencies(ap_dir):
            import worlds  # type: ignore
        from worlds.AutoWorld import AutoWorldRegister  # type: ignore
        loaded = sorted(AutoWorldRegister.world_types.keys(), key=str.casefold)
        failed = dict(getattr(worlds, "failed_world_loads", {}) or {})
        yamls = _yaml_games(players_dir)
        missing: list[dict] = []
        loaded_folded = {g.casefold(): g for g in loaded}
        failed_folded = {str(k).casefold(): str(v) for k, v in failed.items()}
        for row in yamls:
            games = row.get("games") or []
            if len(games) == 1:
                game = str(games[0])
                if game.casefold() not in loaded_folded:
                    apworld = custom_apworlds.get(game.casefold())
                    reason = failed_folded.get(game.casefold())
                    # WorldSource.load() stores Python import failures under the
                    # APWorld stem (e.g. "dk64"), not under manifest game name.
                    if not reason and apworld:
                        reason = failed_folded.get(str(apworld.get("stem") or "").casefold())
                    missing.append({
                        **row,
                        "game": game,
                        "reason": reason,
                        "apworld": apworld.get("filename") if apworld else None,
                        "apworld_version": apworld.get("world_version") if apworld else None,
                    })
        payload = {
            "ok": not missing,
            "loaded_games": loaded,
            "failed_worlds": failed,
            "missing": missing,
            "hidden_builtin_worlds": sorted(hidden),
            "yamls": yamls,
            "dependency_notes": dependency_notes,
        }
        print("__DARWIN_PREFLIGHT__:" + json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)
        return 0 if not missing else 4
    except Exception as exc:
        import traceback
        traceback.print_exc()
        payload = {"ok": False, "fatal": f"{type(exc).__name__}: {exc}"}
        print("__DARWIN_PREFLIGHT__:" + json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

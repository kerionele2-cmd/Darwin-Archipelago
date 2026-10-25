from __future__ import annotations

import argparse
import json
import sys
import typing
from pathlib import Path

from runtime_common import configure_runtime


def resolve_settings_class(world_cls: type) -> type | None:
    annotation = getattr(world_cls, "__annotations__", {}).get("settings")
    if annotation is None:
        return None
    module = sys.modules.get(world_cls.__module__)
    if module is None:
        return None
    if isinstance(annotation, str):
        name = annotation
        if "[" in name:
            name = name.split("[", 1)[1].rsplit("]", 1)[0]
        return getattr(module, name.strip(" '\""), None)
    args = typing.get_args(annotation)
    candidate = args[0] if args else annotation
    return candidate if isinstance(candidate, type) else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archipelago-dir", required=True)
    parser.add_argument("--user-dir", required=True)
    parser.add_argument("--game", action="append", default=[])
    parser.add_argument("--override-world", action="append", default=[])
    args = parser.parse_args()
    ap_dir = Path(args.archipelago_dir).resolve()
    user_dir = Path(args.user_dir).resolve()
    configure_runtime(ap_dir, user_dir, set(args.override_world))
    import settings  # type: ignore
    settings.no_gui = True
    import worlds  # noqa: F401  # type: ignore
    from worlds.AutoWorld import AutoWorldRegister  # type: ignore
    result: dict[str, list[dict[str, str]]] = {}
    for game in args.game:
        world_cls = AutoWorldRegister.world_types.get(game)
        reqs: list[dict[str, str]] = []
        if world_cls is None:
            result[game] = reqs
            continue
        settings_cls = resolve_settings_class(world_cls)
        if settings_cls is not None:
            try:
                hints = settings_cls.get_type_hints() if hasattr(settings_cls, "get_type_hints") else getattr(settings_cls, "__annotations__", {})
            except Exception:
                hints = getattr(settings_cls, "__annotations__", {})
            for field, annotation in hints.items():
                for candidate in typing.get_args(annotation) or (annotation,):
                    if not isinstance(candidate, type):
                        continue
                    try: is_path = issubclass(candidate, settings.Path)
                    except TypeError: is_path = False
                    if not is_path or not getattr(candidate, "required", True):
                        continue
                    description = getattr(candidate, "description", None) or (candidate.__doc__ or "").strip()
                    reqs.append({
                        "field": field,
                        "kind": "ROM" if any(x in field.casefold() for x in ("rom", "bios", "iso")) else "archivo local",
                        "description": str(description).strip(),
                        "default": str(getattr(settings_cls, field, "") or ""),
                    })
                    break
        result[game] = reqs
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

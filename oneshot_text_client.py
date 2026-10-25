from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import re
import random
import sys
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="One-shot Archipelago Text Client")
    parser.add_argument("--archipelago-dir", required=True)
    parser.add_argument("--connect", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--command", required=True)
    parser.add_argument("--connect-timeout", type=float, default=10.0)
    parser.add_argument("--response-wait", type=float, default=1.8)
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    ap_dir = Path(args.archipelago_dir).resolve()
    if not (ap_dir / "CommonClient.py").exists():
        print(f"ERROR: CommonClient.py no encontrado en {ap_dir}", flush=True)
        return 2

    # Archipelago expects its source root to be importable and often uses cwd-relative files.
    sys.path.insert(0, str(ap_dir))
    os.chdir(ap_dir)

    import Utils  # type: ignore

    Utils.init_logging("TextClient", exception_logger="Client")

    from CommonClient import (  # type: ignore
        ClientCommandProcessor,
        CommonContext,
        server_loop,
    )

    class OneShotContext(CommonContext):
        tags = CommonContext.tags | {"TextOnly"}
        game = ""
        items_handling = 0b111
        want_slot_data = False

        def __init__(self, server_address: str, password: str | None) -> None:
            super().__init__(server_address, password)
            self.connected_event = asyncio.Event()
            self.response_event = asyncio.Event()
            self.hint_response_event = asyncio.Event()

        @staticmethod
        def _network_item_value(value, field: str, index: int, default=0):
            if hasattr(value, field):
                return getattr(value, field)
            if isinstance(value, dict):
                return value.get(field, default)
            try:
                return value[index]
            except (TypeError, IndexError, KeyError):
                return default

        def _hint_error_text(self, text: str) -> bool:
            lower = text.casefold()
            return any(marker in lower for marker in (
                "can't afford",
                "cannot afford",
                "nothing found for recognized item name",
                "no hints found",
                "marked as non-hintable",
                "unknown item",
                "not enough hint",
            ))

        def on_print(self, packet: dict):
            super().on_print(packet)
            text = str(packet.get("text", "")).strip()
            if text:
                self.response_event.set()
                if args.command.strip().casefold().startswith("!hint ") and self._hint_error_text(text):
                    self.hint_response_event.set()

        def on_print_json(self, packet: dict):
            # Keep the normal Archipelago Text Client output so Discord can mirror it.
            super().on_print_json(packet)
            data = packet.get("data", []) or []
            try:
                rendered = self.rawjsontotextparser(copy.deepcopy(list(data))).strip()
            except Exception:
                rendered = "".join(str(node.get("text", "")) for node in data if isinstance(node, dict)).strip()
            if rendered:
                self.response_event.set()

            if str(packet.get("type") or "") == "Hint":
                try:
                    receiving_id = int(packet.get("receiving") or 0)
                    net_item = packet.get("item")
                    item_id = int(self._network_item_value(net_item, "item", 0, 0) or 0)
                    location_id = int(self._network_item_value(net_item, "location", 1, 0) or 0)
                    finding_id = int(self._network_item_value(net_item, "player", 2, 0) or 0)
                    payload = {
                        "receiving_slot": str(self.player_names.get(receiving_id, receiving_id)),
                        "finding_slot": str(self.player_names.get(finding_id, finding_id)),
                        "item": str(self.item_names.lookup_in_slot(item_id, receiving_id)),
                        "location": str(self.location_names.lookup_in_slot(location_id, finding_id)),
                        "found": bool(packet.get("found", False)),
                        "rendered": rendered,
                    }
                    for node in data:
                        if isinstance(node, dict) and str(node.get("type") or "") == "hint_status":
                            payload["status"] = str(node.get("text", "")).strip()
                            break
                    print("__AP_HINT_RESULT__:" + json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)
                except Exception:
                    # Even if structured extraction fails, the regular rendered hint line
                    # remains available to the parent process.
                    pass
                self.hint_response_event.set()
            elif args.command.strip().casefold().startswith("!hint ") and self._hint_error_text(rendered):
                self.hint_response_event.set()

        async def server_auth(self, password_requested: bool = False):
            if password_requested and not self.password:
                await super().server_auth(password_requested)
            await self.get_username()
            await self.send_connect(game="")

        def on_package(self, cmd: str, packet: dict):
            if cmd == "Connected":
                self.game = self.slot_info[self.slot].game
                self.connected_event.set()

        async def disconnect(self, allow_autoreconnect: bool = False):
            self.game = ""
            await super().disconnect(allow_autoreconnect)

    password = os.getenv("AP_ONESHOT_PASSWORD") or None
    ctx = OneShotContext(args.connect, password)
    ctx.auth = args.name
    ctx.server_task = asyncio.create_task(server_loop(ctx), name="server loop")

    try:
        await asyncio.wait_for(ctx.connected_event.wait(), timeout=max(1.0, args.connect_timeout))
    except asyncio.TimeoutError:
        print("ERROR: tiempo agotado esperando autenticación del slot", flush=True)
        try:
            await ctx.disconnect()
        except Exception:
            pass
        await ctx.shutdown()
        return 3

    # Marker is consumed by the Discord bot and never displayed to users.
    print("__AP_ONESHOT_AUTHENTICATED__", flush=True)
    # Report Archipelago's real hint economy for this slot. RoomInfo exposes the
    # configured hint percentage while Connected exposes currently available
    # points and the exact set of locations for this slot.
    try:
        hint_percent = int(ctx.hint_cost or 0)
        total_locations = len(ctx.server_locations)
        exact_hint_cost = max(1, int(hint_percent * 0.01 * total_locations)) if hint_percent else 0
        print(f"__AP_HINT_STATE__:{int(ctx.hint_points or 0)}:{exact_hint_cost}", flush=True)
    except Exception:
        pass

    # Darwin Archipelago's optional joke reward uses a short-lived real player
    # connection. Scout the selected location first so the Discord message can
    # name the exact item/recipient, then send a legitimate LocationChecks packet
    # and wait for the server's RoomUpdate confirmation before reporting success.
    if args.command.strip() == "__DARWIN_GIFT_CHECK__":
        missing = tuple(ctx.missing_locations)
        if not missing:
            print("__AP_GIFT_CHECK_EMPTY__", flush=True)
        else:
            location_id = random.SystemRandom().choice(missing)
            try:
                location_name = str(ctx.location_names.lookup_in_game(location_id))
            except Exception:
                location_name = str(location_id)

            # LocationScouts is the server-authoritative way to ask what item is
            # at a location. It does not spend hint points or mark the location.
            location_info = None
            for _attempt in range(2):
                await ctx.send_msgs([{
                    "cmd": "LocationScouts",
                    "locations": [int(location_id)],
                    "create_as_hint": 0,
                }])
                for _ in range(20):
                    location_info = ctx.locations_info.get(location_id)
                    if location_info is not None:
                        break
                    await asyncio.sleep(0.1)
                if location_info is not None:
                    break

            if location_info is None:
                print(
                    "__AP_GIFT_CHECK_UNCONFIRMED__:"
                    + json.dumps(
                        {"location_id": int(location_id), "location": location_name, "reason": "scout_timeout"},
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ),
                    flush=True,
                )
            else:
                receiving_id = int(ctx._network_item_value(location_info, "player", 2, 0) or 0)
                item_id = int(ctx._network_item_value(location_info, "item", 0, 0) or 0)
                try:
                    item_name = str(ctx.item_names.lookup_in_slot(item_id, receiving_id))
                except Exception:
                    item_name = str(item_id)
                receiving_slot = str(ctx.player_names.get(receiving_id, receiving_id))
                payload = {
                    "location_id": int(location_id),
                    "location": location_name,
                    "item_id": int(item_id),
                    "item": item_name,
                    "receiving_id": int(receiving_id),
                    "receiving_slot": receiving_slot,
                }

                checked = await ctx.check_locations({location_id})
                if location_id not in checked:
                    # It may have been checked by another connection between the
                    # Connected packet and our click. A fresh connection below is
                    # authoritative, so do not call it a failure yet.
                    confirmed = location_id in ctx.checked_locations and location_id not in ctx.missing_locations
                else:
                    confirmed = False
                    # Wait for the normal RoomUpdate first. Re-send the exact same
                    # idempotent LocationChecks packet once if WebHost is slow.
                    for attempt in range(2):
                        for _ in range(30):
                            if location_id in ctx.checked_locations and location_id not in ctx.missing_locations:
                                confirmed = True
                                break
                            await asyncio.sleep(0.1)
                        if confirmed:
                            break
                        await ctx.send_msgs([{
                            "cmd": "LocationChecks",
                            "locations": [int(location_id)],
                        }])

                # A duplicate LocationChecks produces no RoomUpdate. This happens
                # when the location was checked concurrently (or WebHost delivered
                # the acknowledgement late). Reconnect once and use the server's
                # fresh Connected.checked_locations as the final authority.
                if not confirmed:
                    try:
                        await ctx.disconnect()
                    except Exception:
                        pass
                    verify_ctx = OneShotContext(args.connect, password)
                    verify_ctx.auth = args.name
                    verify_ctx.server_task = asyncio.create_task(server_loop(verify_ctx), name="gift verify server loop")
                    try:
                        await asyncio.wait_for(verify_ctx.connected_event.wait(), timeout=max(2.0, min(args.connect_timeout, 8.0)))
                        confirmed = location_id in verify_ctx.checked_locations and location_id not in verify_ctx.missing_locations
                    except asyncio.TimeoutError:
                        confirmed = False
                    finally:
                        try:
                            await verify_ctx.disconnect()
                        except Exception:
                            pass
                        verify_ctx.exit_event.set()
                        try:
                            await verify_ctx.shutdown()
                        except Exception:
                            pass

                marker = "__AP_GIFT_CHECK_RESULT__:" if confirmed else "__AP_GIFT_CHECK_UNCONFIRMED__:"
                payload["confirmed"] = confirmed
                if not confirmed:
                    payload["reason"] = "server_recheck_failed"
                print(
                    marker + json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
                    flush=True,
                )
                if confirmed:
                    await asyncio.sleep(0.35)

        try:
            await ctx.disconnect()
        finally:
            ctx.exit_event.set()
            await ctx.shutdown()
        print("__AP_ONESHOT_DONE__", flush=True)
        return 0

    processor = ClientCommandProcessor(ctx)
    try:
        processor(args.command)
    except Exception as exc:
        print(f"ERROR: no se pudo ejecutar el comando: {exc}", flush=True)

    # Hints need a real Hint packet (or a concrete server-side denial). Do not let
    # join/part chatter satisfy the wait, otherwise the client disconnects before the
    # server tells us who owns the item and at which location it is.
    is_hint = args.command.strip().casefold().startswith("!hint ")
    try:
        if is_hint:
            await asyncio.wait_for(ctx.hint_response_event.wait(), timeout=max(1.0, args.response_wait))
            await asyncio.sleep(0.7)
        else:
            await asyncio.wait_for(ctx.response_event.wait(), timeout=max(0.25, args.response_wait))
            await asyncio.sleep(0.45)
    except asyncio.TimeoutError:
        pass

    try:
        await ctx.disconnect()
    finally:
        ctx.exit_event.set()
        await ctx.shutdown()

    print("__AP_ONESHOT_DONE__", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

import asyncio
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from aiohttp import web

from archipelago_webhost import ArchipelagoWebHost, HostedRoom, WebHostError


def complete_payloads():
    return (
        {"player_locations_total": [
            {"team": 0, "player": 1, "total_locations": 2},
            {"team": 0, "player": 2, "total_locations": 1},
        ]},
        {"player_checks_done": [
            {"team": 0, "player": 1, "locations": [10, 11]},
            {"team": 0, "player": 2, "locations": [20]},
        ]},
    )


class CompletionPayloadTests(unittest.TestCase):
    def test_every_players_checks_are_required(self):
        static, progress = complete_payloads()
        self.assertTrue(ArchipelagoWebHost._tracker_reports_complete(static, progress))
        progress["player_checks_done"][0]["locations"].pop()
        progress["total_checks_done"] = [{"team": 0, "checks_done": 99999}]
        progress["player_status"] = [{"team": 0, "player": 1, "status": 30}]
        self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))

    def test_missing_duplicate_or_extra_players_are_unknown(self):
        static, progress = complete_payloads()
        bad_checks = [
            progress["player_checks_done"][:1],
            progress["player_checks_done"] * 2,
            progress["player_checks_done"] + [{"team": 0, "player": 3, "locations": []}],
        ]
        for checks in bad_checks:
            with self.subTest(checks=checks):
                self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(
                    static, {"player_checks_done": checks},
                ))
        static["player_locations_total"] *= 2
        self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))

    def test_checks_cannot_be_inflated_with_duplicates_or_extra_ids(self):
        for locations in ([10, 10], [10, 11, 12]):
            static, progress = complete_payloads()
            progress["player_checks_done"][0]["locations"] = locations
            with self.subTest(locations=locations):
                self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))

    def test_all_teams_must_be_complete(self):
        static, progress = complete_payloads()
        static["player_locations_total"].append({"team": 1, "player": 1, "total_locations": 1})
        progress["player_checks_done"].append({"team": 1, "player": 1, "locations": []})
        self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))
        progress["player_checks_done"][-1]["locations"] = [10]
        self.assertTrue(ArchipelagoWebHost._tracker_reports_complete(static, progress))

    def test_zero_check_slot_allowed_but_empty_room_is_not_complete(self):
        static, progress = complete_payloads()
        static["player_locations_total"].append({"team": 0, "player": 3, "total_locations": 0})
        progress["player_checks_done"].append({"team": 0, "player": 3, "locations": []})
        self.assertTrue(ArchipelagoWebHost._tracker_reports_complete(static, progress))
        self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(
            {"player_locations_total": [static["player_locations_total"][-1]]},
            {"player_checks_done": [progress["player_checks_done"][-1]]},
        ))
        self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(
            {"player_locations_total": []}, {"player_checks_done": []},
        ))

    def test_location_sets_are_verified_when_static_ids_are_available(self):
        static, progress = complete_payloads()
        static["player_locations_total"][0]["locations"] = [10, 11]
        self.assertTrue(ArchipelagoWebHost._tracker_reports_complete(static, progress))
        progress["player_checks_done"][0]["locations"] = [10, 99]
        self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))

    def test_malformed_data_is_not_completion(self):
        mutations = [
            ("static", "team", True), ("static", "team", -1),
            ("static", "player", 0), ("static", "total_locations", -1),
            ("static", "total_locations", "2"), ("static", "locations", None),
            ("checks", "locations", "10,11"), ("checks", "locations", [True, 11]),
            ("checks", "locations", [10, {}]), ("checks", "team", "0"),
        ]
        for target, key, value in mutations:
            static, progress = complete_payloads()
            row = (static["player_locations_total"] if target == "static"
                   else progress["player_checks_done"])[0]
            row[key] = value
            with self.subTest(target=target, key=key, value=value):
                self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))
        for static, progress in [(None, {}), ({}, None), ({}, {}), ([], []),
                                 ({"player_locations_total": [None]}, {"player_checks_done": []})]:
            with self.subTest(static=static, progress=progress):
                self.assertFalse(ArchipelagoWebHost._tracker_reports_complete(static, progress))


class CompletionHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.static, self.progress = complete_payloads()
        self.calls = []
        self.static_status = 200
        self.malformed_progress = False
        self.redirect_static = False
        self.change_room_on_progress = False
        self.delete_room_on_progress = False
        self.delay_progress = False

        async def room(request):
            self.calls.append(request.path)
            return web.Response(text='<a href="/tracker/track-token">Tracker</a>', content_type='text/html')

        async def static(request):
            self.calls.append(request.path)
            self.assertNotIn('Cookie', request.headers)
            if self.redirect_static:
                return web.Response(status=302, headers={'Location': self.base_url + '/should-not-follow'})
            return web.json_response(self.static, status=self.static_status)

        async def progress(request):
            self.calls.append(request.path)
            self.assertNotIn('Cookie', request.headers)
            if self.delay_progress:
                await asyncio.sleep(0.1)
            if self.change_room_on_progress:
                self.client.save_room('session', HostedRoom('seed-new', self.base_url + '/room/new-room', '', 2.0))
            if self.delete_room_on_progress:
                shutil.rmtree(Path(self.tmp.name) / 'sessions' / 'session')
            if self.malformed_progress:
                return web.Response(text='<html>Unavailable</html>', content_type='text/html')
            return web.json_response(self.progress)

        app = web.Application()
        app.router.add_get('/room/room-token', room)
        app.router.add_get('/api/static_tracker/track-token', static)
        app.router.add_get('/api/tracker/track-token', progress)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]
        self.base_url = f'http://127.0.0.1:{port}'
        config = SimpleNamespace(
            data_dir=Path(self.tmp.name), archipelago_webhost_url=self.base_url,
            archipelago_webhost_timeout_seconds=1,
        )
        self.client = ArchipelagoWebHost(config)
        self.room = HostedRoom('seed-old', self.base_url + '/room/room-token', '', 1.0)
        self.client.save_room('session', self.room)

    async def asyncTearDown(self):
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def test_reads_official_endpoints_without_owner_cookie(self):
        self.assertTrue(await self.client.is_room_complete('session'))
        self.assertEqual(self.calls, [
            '/room/room-token', '/api/static_tracker/track-token', '/api/tracker/track-token',
        ])

    async def test_http_failure_malformed_json_and_timeout_preserve_session(self):
        for failure in ('http', 'json', 'timeout'):
            self.static_status = 503 if failure == 'http' else 200
            self.malformed_progress = failure == 'json'
            self.delay_progress = failure == 'timeout'
            self.client.config.archipelago_webhost_timeout_seconds = 0.01 if failure == 'timeout' else 1
            with self.subTest(failure=failure):
                self.assertFalse(await self.client.is_room_complete('session'))
                self.assertEqual(self.client.load_room('session'), self.room)

    async def test_redirects_are_not_followed(self):
        self.redirect_static = True
        self.assertFalse(await self.client.is_room_complete('session'))
        self.assertEqual(self.calls, ['/room/room-token', '/api/static_tracker/track-token'])

    async def test_changed_room_is_not_reported_complete(self):
        self.change_room_on_progress = True
        self.assertFalse(await self.client.is_room_complete('session'))

    async def test_deleted_room_is_not_recreated(self):
        self.delete_room_on_progress = True
        self.assertFalse(await self.client.is_room_complete('session'))
        self.assertFalse((Path(self.tmp.name) / 'sessions' / 'session').exists())

    async def test_foreign_room_or_tracker_url_is_rejected(self):
        self.client.get_tracker_url = AsyncMock(return_value='https://unrelated.invalid/tracker/token')
        self.assertFalse(await self.client.is_room_complete('session'))
        self.assertEqual(self.calls, [])
        self.client.save_room('session', HostedRoom('seed', 'https://unrelated.invalid/room/token', '', 1.0))
        self.client.get_tracker_url.reset_mock()
        self.assertFalse(await self.client.is_room_complete('session'))
        self.client.get_tracker_url.assert_not_awaited()

    async def test_no_saved_room_does_not_request_anything(self):
        self.assertFalse(await self.client.is_room_complete('absent'))
        self.assertEqual(self.calls, [])

    async def test_retired_session_rejects_late_writes(self):
        self.client.save_room_log_offset('session', 30)
        self.client.retire_session('session')
        shutil.rmtree(Path(self.tmp.name) / 'sessions' / 'session')
        for save in (lambda: self.client.save_room('session', self.room),
                     lambda: self.client.save_room_log_offset('session', 100)):
            with self.assertRaises(WebHostError):
                save()
        self.assertIsNone(self.client.load_room('session'))
        self.assertIsNone(self.client.load_room_log_offset('session'))
        self.assertFalse(await self.client.is_room_complete('session'))
        self.assertFalse((Path(self.tmp.name) / 'sessions' / 'session').exists())
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()

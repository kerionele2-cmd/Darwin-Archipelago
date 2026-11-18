"""Room ownership recovery coverage using only a local fake WebHost."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web

from archipelago_webhost import ArchipelagoWebHost, HostedRoom, WebHostError


class WebHostOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-owner-test-")
        self.data_dir = Path(self.tmp.name)
        self.cookie_path = self.data_dir / ".archipelago-webhost-session.json"
        self.calls = []
        self.commands = []
        self.key = "123-456"

        def owner_html():
            return '<form method="post"><input name="cmd" type="text"></form>'

        async def get_room(request):
            self.calls.append((request.method, request.path))
            if request.cookies.get("session") == "fake-owner-cookie":
                return web.Response(text=owner_html(), content_type="text/html")
            response = web.Response(text="<p>Public room information</p>", content_type="text/html")
            # A real WebHost can issue a fresh anonymous cookie when the old
            # identity is missing. A refused command must not save it over the
            # ownership file being restored from the user's backup.
            response.set_cookie("session", "fake-visitor-cookie")
            return response

        async def post_room(request):
            self.calls.append((request.method, request.path))
            if request.cookies.get("session") != "fake-owner-cookie":
                raise web.HTTPForbidden()
            self.commands.append((await request.post())["cmd"])
            return web.Response(text=owner_html(), content_type="text/html")

        async def unexpected_room_creation(request):
            self.calls.append((request.method, request.path))
            self.fail("Recovering ownership must not upload a seed or create another room")

        app = web.Application()
        app.router.add_get("/room/existing-room", get_room)
        app.router.add_post("/room/existing-room", post_room)
        app.router.add_get("/new_room/{seed}", unexpected_room_creation)
        app.router.add_post("/uploads", unexpected_room_creation)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        # CookieJar deliberately rejects cookies for IP literals by default.
        # localhost is still local and exercises the normal secure jar behavior.
        self.base_url = f"http://localhost:{port}"
        self.config = SimpleNamespace(
            data_dir=self.data_dir,
            archipelago_webhost_url=self.base_url,
            archipelago_webhost_timeout_seconds=2,
        )
        self.room = HostedRoom(
            seed_url=self.base_url + "/seed/existing-seed",
            room_url=self.base_url + "/room/existing-room",
            address="localhost:1234",
            created_at=1.0,
        )

    async def asyncTearDown(self):
        await self.runner.cleanup()
        self.tmp.cleanup()

    def write_fake_cookie(self, value):
        self.cookie_path.write_text(json.dumps({"cookies": {"session": value}}), encoding="utf-8")

    def make_client(self, cookie=None):
        if cookie is not None:
            self.write_fake_cookie(cookie)
        client = ArchipelagoWebHost(self.config)
        client.save_room(self.key, self.room)
        return client

    async def test_corrupt_owner_file_cannot_be_replaced_by_an_anonymous_upload(self):
        client = self.make_client('fake-owner-cookie')
        self.cookie_path.write_bytes(b'{broken-owner-file')
        self.config.archipelago_auto_host = True
        self.config.archipelago_upload_max_bytes = 10000
        archive = self.data_dir / 'seed.zip'
        archive.write_bytes(b'offline-zip')
        with patch('archipelago_webhost.aiohttp.ClientSession', side_effect=AssertionError('No remote request allowed')):
            with self.assertRaisesRegex(WebHostError, 'Protección'):
                await client.upload_and_create_room(self.key, archive)
        self.assertEqual(self.cookie_path.read_bytes(), b'{broken-owner-file')

    async def test_corrupt_room_is_not_treated_as_an_absent_room(self):
        client = self.make_client('fake-owner-cookie')
        path = client._room_metadata_path(self.key)
        backup = path.with_name(path.name + '.backup')
        before = backup.read_bytes()
        path.write_bytes(b'{broken-room')
        with self.assertRaisesRegex(WebHostError, 'Protección'):
            client.load_room(self.key)
        self.assertEqual(backup.read_bytes(), before)
        client.clear_room(self.key)
        self.assertFalse(backup.exists())
        self.assertIsNone(client.load_room(self.key))

    async def test_existing_room_and_owner_are_backed_up_without_changing_them(self):
        client = self.make_client('fake-owner-cookie')
        path = client._room_metadata_path(self.key)
        path.with_name(path.name + '.backup').unlink()
        before = {p: p.read_bytes() for p in (path, self.cookie_path)}
        self.assertEqual(client.load_room(self.key), self.room)
        for source, value in before.items():
            self.assertEqual(source.read_bytes(), value)
            self.assertEqual(source.with_name(source.name + '.backup').read_bytes(), value)

    async def assert_owner_refusal_preserves_data(self, client):
        metadata = self.data_dir / "sessions" / self.key / "hosted-room.json"
        before_metadata = metadata.read_bytes()
        before_cookie = self.cookie_path.read_bytes() if self.cookie_path.exists() else None

        with self.assertRaises(WebHostError) as caught:
            await client.send_room_command(self.key, "/release CloudSmoke")

        message = str(caught.exception)
        self.assertNotIn("Crea una sala nueva", message)
        self.assertNotIn("/seed host", message)
        self.assertIn(".archipelago-webhost-session.json", message)
        self.assertEqual(metadata.read_bytes(), before_metadata)
        self.assertEqual(client.load_room(self.key), self.room)
        self.assertEqual(
            self.cookie_path.read_bytes() if self.cookie_path.exists() else None,
            before_cookie,
        )
        self.assertEqual(self.commands, [])
        self.assertTrue(all(method == "GET" and path == "/room/existing-room"
                            for method, path in self.calls))

    async def test_persisted_owner_cookie_sends_command_to_existing_room(self):
        client = self.make_client("fake-owner-cookie")
        metadata = (self.data_dir / "sessions" / self.key / "hosted-room.json").read_bytes()

        await client.send_room_command(self.key, "/release CloudSmoke")

        self.assertEqual(self.calls, [
            ("GET", "/room/existing-room"), ("POST", "/room/existing-room"),
        ])
        self.assertEqual(self.commands, ["/release CloudSmoke"])
        self.assertEqual(client.load_room(self.key), self.room)
        self.assertEqual(
            (self.data_dir / "sessions" / self.key / "hosted-room.json").read_bytes(), metadata,
        )
        self.assertEqual(json.loads(self.cookie_path.read_text())["cookies"]["session"],
                         "fake-owner-cookie")

    async def test_utf8_bom_cookie_file_keeps_existing_room_ownership(self):
        self.cookie_path.write_text(
            json.dumps({"cookies": {"session": "fake-owner-cookie"}}),
            encoding="utf-8-sig",
        )
        client = ArchipelagoWebHost(self.config)
        client.save_room(self.key, self.room)

        await client.send_room_command(self.key, "/release CloudSmoke")

        self.assertEqual(self.commands, ["/release CloudSmoke"])
        self.assertEqual(self.calls, [
            ("GET", "/room/existing-room"), ("POST", "/room/existing-room"),
        ])
        self.assertEqual(client.load_room(self.key), self.room)

    async def test_missing_cookie_refuses_without_post_or_creating_cookie_file(self):
        await self.assert_owner_refusal_preserves_data(self.make_client())

    async def test_wrong_cookie_refuses_without_overwriting_identity(self):
        await self.assert_owner_refusal_preserves_data(self.make_client("fake-other-owner"))

    async def test_restoring_cookie_after_start_requires_new_client(self):
        client = self.make_client()
        await self.assert_owner_refusal_preserves_data(client)

        # Simulate restoring the original ownership file while the bot is still
        # running: the existing client retains its already-created visitor jar.
        self.write_fake_cookie("fake-owner-cookie")
        await self.assert_owner_refusal_preserves_data(client)

        restarted_client = ArchipelagoWebHost(self.config)
        await restarted_client.send_room_command(self.key, "/release CloudSmoke")

        self.assertEqual(self.commands, ["/release CloudSmoke"])
        self.assertEqual(self.calls, [
            ("GET", "/room/existing-room"),
            ("GET", "/room/existing-room"),
            ("GET", "/room/existing-room"),
            ("POST", "/room/existing-room"),
        ])
        self.assertEqual(restarted_client.load_room(self.key), self.room)

"""A local-only ownership diagnostic must not disclose or alter credentials."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web

from archipelago_webhost import ArchipelagoWebHost, HostedRoom
import diagnosticar_salas as diagnostic


class OwnershipDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="darwin-diagnostic-test-")
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        self.data = self.project / "data"
        self.cookie_path = self.data / ".archipelago-webhost-session.json"
        self.key = "123-456"
        self.owner_cookie = "PRIVATE-OWNER-COOKIE-DO-NOT-PRINT"
        self.rotated_cookie = "PRIVATE-ROTATED-COOKIE-DO-NOT-PRINT"
        self.room_token = "PRIVATE-ROOM-TOKEN-DO-NOT-PRINT"
        self.seed_token = "PRIVATE-SEED-TOKEN-DO-NOT-PRINT"
        self.discord_token = "PRIVATE-DISCORD-TOKEN-DO-NOT-PRINT"
        self.body_marker = "PRIVATE-HTML-BODY-DO-NOT-PRINT"
        self.calls = []
        self.owner_console = True
        self.response_status = 200

        async def get_room(request):
            self.calls.append((request.method, request.path))
            is_owner = request.cookies.get("session") == self.owner_cookie
            text = self.body_marker
            if is_owner and self.owner_console:
                text += '<form method="post"><input name="cmd"></form>'
            response = web.Response(text=text, content_type="text/html", status=self.response_status)
            response.set_cookie("session", self.rotated_cookie)
            return response

        async def forbidden_side_effect(request):
            self.calls.append((request.method, request.path))
            raise AssertionError("The diagnostic must only GET the existing room")

        app = web.Application()
        app.router.add_get("/room/" + self.room_token, get_room)
        app.router.add_route("*", "/{tail:.*}", forbidden_side_effect)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://localhost:{port}"
        config = SimpleNamespace(
            data_dir=self.data, archipelago_webhost_url=self.base_url,
            archipelago_webhost_timeout_seconds=2,
        )
        self.client = ArchipelagoWebHost(config)
        self.room = HostedRoom(
            self.base_url + "/seed/" + self.seed_token,
            self.base_url + "/room/" + self.room_token,
            "PRIVATE-SERVER-ADDRESS.invalid:1234", 1.0,
        )
        self.client.save_room(self.key, self.room)
        self.metadata = self.data / "sessions" / self.key / "hosted-room.json"
        self.cookie_path.write_text(
            json.dumps({"cookies": {"session": self.owner_cookie}}), encoding="utf-8",
        )

    async def asyncTearDown(self):
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def run_diagnostic(self):
        output = io.StringIO()
        # Never read the real project's .env, even on a machine that has one.
        with patch.object(diagnostic, "load_dotenv"), patch.dict(os.environ, {
            "DATA_DIR": "./data", "ARCHIPELAGO_WEBHOST_URL": self.base_url,
            "DISCORD_TOKEN": self.discord_token,
        }), redirect_stdout(output):
            code = await diagnostic.diagnose(self.project)
        rendered = output.getvalue()
        for value in (
            self.owner_cookie, self.rotated_cookie, self.room_token, self.seed_token,
            self.discord_token, self.body_marker, self.base_url,
            "PRIVATE-SERVER-ADDRESS.invalid", "FOREIGN-USER", "FOREIGN-PASSWORD",
        ):
            self.assertNotIn(value, rendered)
        return code, rendered

    async def test_owner_check_is_get_only_without_saving_refreshed_cookie(self):
        before_cookie, before_room = self.cookie_path.read_bytes(), self.metadata.read_bytes()

        code, output = await self.run_diagnostic()

        self.assertEqual(code, 0)
        self.assertIn(str(self.data.resolve()), output)
        self.assertIn("1 de 1 salas", output)
        self.assertIn("consola de propietario DISPONIBLE", output)
        self.assertEqual(self.calls, [("GET", "/room/" + self.room_token)])
        self.assertEqual(self.cookie_path.read_bytes(), before_cookie)
        self.assertEqual(self.metadata.read_bytes(), before_room)

    async def test_non_owner_result_does_not_send_command_or_change_files(self):
        self.owner_console = False
        before_cookie, before_room = self.cookie_path.read_bytes(), self.metadata.read_bytes()

        code, output = await self.run_diagnostic()

        self.assertEqual(code, 0)
        self.assertIn("consola de propietario NO DISPONIBLE", output)
        self.assertIn("0 de 1 salas", output)
        self.assertEqual(self.calls, [("GET", "/room/" + self.room_token)])
        self.assertEqual(self.cookie_path.read_bytes(), before_cookie)
        self.assertEqual(self.metadata.read_bytes(), before_room)

    async def test_missing_or_malformed_cookie_stops_before_http(self):
        cases = (
            None, b"not-json", b"[]", b"null", b'{"cookies":[]}',
            b'{"cookies":{}}', b'{"cookies":{"session":""}}',
            b'{"cookies":{"session":"   "}}', b'{"cookies":{"session":42}}',
            b'{"cookies":{"session":["not-a-cookie"]}}',
        )
        for contents in cases:
            with self.subTest(contents=contents):
                if contents is None:
                    self.cookie_path.unlink(missing_ok=True)
                else:
                    self.cookie_path.write_bytes(contents)
                with patch("aiohttp.ClientSession", side_effect=AssertionError("HTTP forbidden")):
                    code, output = await self.run_diagnostic()
                self.assertEqual(code, 2)
                self.assertIn("NO / ARCHIVO NO VALIDO", output)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.cookie_path.read_bytes() if self.cookie_path.exists() else None,
                                 contents)

    async def test_foreign_room_url_does_not_make_request_or_leak_credentials(self):
        foreign = HostedRoom(
            self.room.seed_url,
            "https://FOREIGN-USER:FOREIGN-PASSWORD@foreign.invalid/room/" + self.room_token,
            self.room.address, self.room.created_at,
        )
        self.client.save_room(self.key, foreign)
        before_cookie, before_room = self.cookie_path.read_bytes(), self.metadata.read_bytes()
        with patch("aiohttp.ClientSession._request", AsyncMock(side_effect=AssertionError("HTTP forbidden"))) as request:
            code, output = await self.run_diagnostic()
        self.assertEqual(code, 0)
        self.assertIn("URL incompatible", output)
        request.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.cookie_path.read_bytes(), before_cookie)
        self.assertEqual(self.metadata.read_bytes(), before_room)

    async def test_http_failure_reports_status_without_body_or_credentials(self):
        self.response_status = 403
        code, output = await self.run_diagnostic()
        self.assertEqual(code, 0)
        self.assertIn("HTTP 403; permiso NO CONFIRMADO", output)
        self.assertEqual(self.calls, [("GET", "/room/" + self.room_token)])

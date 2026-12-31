"""Exercise installed deSEC code against a disposable loopback fixture only."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import httpx
import desec
from core import api, env

TOKEN = "synthetic-not-a-secret"
TOKENS = [{"id": "fixture-id", "name": "fixture-token", "perm_manage_tokens": False}]
DOMAINS = [{"name": "fixture.invalid", "published": True}]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def request_fixture(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = json.loads(data) if data else None
        request = (self.command, self.path, self.headers.get("Authorization"), payload)
        self.server.requests.append(request)
        if self.headers.get("Authorization") != f"Token {TOKEN}":
            status, result = 401, {"detail": "invalid fixture token"}
        elif self.server.responses:
            status, result = self.server.responses.pop(0)
        elif self.path == "/api/v1/auth/tokens/":
            status, result = 200, TOKENS
        elif self.path == "/api/v1/domains/":
            status, result = 200, DOMAINS
        else:
            status, result = 404, {"detail": "unexpected fixture route"}
        body = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PATCH = do_DELETE = request_fixture


class InstalledTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config = self.home / ".config/mech-goodies/desec.env"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests, self.server.responses = [], []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            f"DESEC_API_BASE=http://127.0.0.1:{self.server.server_port}/api/v1/\n",
            encoding="utf-8",
        )
        scope = patch.object(env, "ENV_PATH", self.config)
        scope.start()
        self.addCleanup(scope.stop)
        # Do not allow a host token or HTTP proxy into the fixture.
        isolation = patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "DESEC_TOKEN": ""})
        isolation.start()
        self.addCleanup(isolation.stop)

    def test_installed_command_and_readonly_cli(self):
        self.assertNotIn(str(Path(__file__).resolve().parents[1]), str(Path(desec.__file__).resolve()))
        command = shutil.which("desec")
        self.assertIsNotNone(command)
        environment = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        help_result = subprocess.run([command, "--help"], cwd=self.home, env=environment, text=True, capture_output=True, check=True)
        self.assertIn("token", help_result.stdout)
        result = subprocess.run([command, "--token", TOKEN, "--output", "json", "domain", "list"],
                                cwd=self.home, env=environment, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout), DOMAINS)
        self.assertEqual(self.server.requests, [("GET", "/api/v1/domains/", f"Token {TOKEN}", None)])

    def test_record_create_conflict_update_and_forbidden(self):
        payload = {"subname": "test", "type": "A", "ttl": 300, "records": ["192.0.2.5"]}
        self.server.responses[:] = [(409, {}), (200, payload)]
        self.assertEqual(api.upsert_rrset(TOKEN, "fixture.invalid", "test", "A", 300, ["192.0.2.5"]), payload)
        self.assertEqual(self.server.requests, [
            ("POST", "/api/v1/domains/fixture.invalid/rrsets/", f"Token {TOKEN}", payload),
            ("PATCH", "/api/v1/domains/fixture.invalid/rrsets/test/A/", f"Token {TOKEN}", {"ttl": 300, "records": ["192.0.2.5"]}),
        ])
        self.server.requests.clear()
        self.server.responses[:] = [(403, {"detail": "denied"})]
        with self.assertRaises(httpx.HTTPStatusError) as error:
            api.upsert_rrset(TOKEN, "fixture.invalid", "test", "A", 300, ["192.0.2.5"])
        self.assertEqual(error.exception.response.status_code, 403)
        self.assertEqual(len(self.server.requests), 1)

    def test_scoped_ddns_policy_sequence(self):
        token = {"id": "fixture-created", "name": "fixture-ddns", "token": "synthetic-new-token"}
        self.server.responses[:] = [(201, token), (201, {}), (201, {}), (201, {})]
        self.assertEqual(api.provision_ddns_token(TOKEN, "fixture-ddns", "fixture.invalid", "host", None, None), token)
        reqs = self.server.requests
        self.assertEqual(len(reqs), 4)
        self.assertEqual(reqs[0], ("POST", "/api/v1/auth/tokens/", f"Token {TOKEN}", {
            "name": "fixture-ddns", "perm_manage_tokens": False, "perm_create_domain": False,
            "perm_delete_domain": False, "auto_policy": False,
        }))
        for req in reqs[1:]:
            self.assertEqual(req[:3], ("POST", "/api/v1/auth/tokens/fixture-created/policies/rrsets/", f"Token {TOKEN}"))
        self.assertEqual([req[3] for req in reqs[1:]], [
            {"domain": None, "subname": None, "type": None, "perm_write": False},
            {"domain": "fixture.invalid", "subname": "host", "type": "A", "perm_write": True},
            {"domain": "fixture.invalid", "subname": "host", "type": "AAAA", "perm_write": True},
        ])

    def test_apex_policy_never_becomes_wildcard(self):
        token = {"id": "fixture-created", "name": "fixture-apex", "token": "synthetic-new-token"}
        for apex in ("", "@"):
            with self.subTest(apex=apex):
                self.server.requests.clear()
                self.server.responses[:] = [(201, token), (201, {}), (201, {}), (201, {})]
                api.provision_ddns_token(TOKEN, "fixture-apex", "fixture.invalid", apex, None, None)
                policies = [request[3] for request in self.server.requests[1:]]
                self.assertEqual(policies, [
                    {"domain": None, "subname": None, "type": None, "perm_write": False},
                    {"domain": "fixture.invalid", "subname": "", "type": "A", "perm_write": True},
                    {"domain": "fixture.invalid", "subname": "", "type": "AAAA", "perm_write": True},
                ])
        self.assertEqual(api._acme_subname("@"), "_acme-challenge")

    def test_apex_rrset_uses_empty_payload_and_at_endpoint(self):
        payload = {"subname": "", "type": "A", "ttl": 300, "records": ["192.0.2.5"]}
        for apex in ("", "@"):
            with self.subTest(apex=apex):
                self.server.requests.clear()
                self.server.responses[:] = [(409, {}), (200, payload), (200, {})]
                api.upsert_rrset(TOKEN, "fixture.invalid", apex, "A", 300, ["192.0.2.5"])
                api.delete_rrset(TOKEN, "fixture.invalid", apex, "A")
                self.assertEqual(self.server.requests, [
                    ("POST", "/api/v1/domains/fixture.invalid/rrsets/", f"Token {TOKEN}", payload),
                    ("PATCH", "/api/v1/domains/fixture.invalid/rrsets/@/A/", f"Token {TOKEN}", {"ttl": 300, "records": ["192.0.2.5"]}),
                    ("DELETE", "/api/v1/domains/fixture.invalid/rrsets/@/A/", f"Token {TOKEN}", None),
                ])

    def test_token_rejection(self):
        with self.assertRaises(httpx.HTTPStatusError) as error:
            api.list_tokens("invalid-synthetic-token")
        self.assertEqual(error.exception.response.status_code, 401)

    def test_tui_login_screen(self):
        from tui.app import DeSECApp
        from textual.widgets import Input

        async def smoke():
            async with DeSECApp().run_test(size=(100, 32)) as pilot:
                await pilot.pause()
                field = pilot.app.screen.query_one("#token-input", Input)
                self.assertTrue(field.password)
                self.assertEqual(field.value, "")
        asyncio.run(smoke())
        self.assertEqual(self.server.requests, [])

    def test_qt_native_window(self):
        from PySide6.QtWidgets import QApplication
        from gui.app import MainWindow

        app = QApplication.instance() or QApplication([])
        window = MainWindow(TOKEN)
        window.show()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                app.processEvents()
                if window._tokens_page._table.rowCount() and window._domains_page._table.rowCount():
                    break
                time.sleep(0.01)
            self.assertEqual(window._tokens_page._table.item(0, 1).text(), TOKENS[0]["name"])
            window._nav.setCurrentRow(1)
            app.processEvents()
            self.assertEqual(window._domains_page._table.item(0, 0).text(), DOMAINS[0]["name"])
            self.assertEqual(window._stack.currentWidget(), window._domains_page)
        finally:
            window.close()
            app.processEvents()
        self.assertCountEqual([req[1] for req in self.server.requests],
                              ["/api/v1/auth/tokens/", "/api/v1/domains/"])


if __name__ == "__main__":
    unittest.main()

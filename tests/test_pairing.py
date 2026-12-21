"""Exercise Studio pairing with temporary loopback listeners and fake sessions."""

from contextlib import ExitStack, closing
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from apploop import pairing, sessions, studio
from apploop.core import Engine
from apploop.session_protocol import lease, private_directory

SESSION = "a" * 32
START = {"action": "start", "sessionId": SESSION, "bind": "127.0.0.1", "allowLan": False}
INACTIVE = {"ok": True, "exitCode": 0, "active": False, "remainingSeconds": 0}


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.project = root / "project"
        self.project.mkdir()
        self.stack.enter_context(patch.dict(os.environ, {"APPLOOP_HOME": str(root / "state")}))
        self.store = sessions.Store(self.project)
        self.directory = private_directory(self.store.root / SESSION, create=True)
        self.expires = time.time() + 30
        self.record("running")
        self.stack.enter_context(lease(self.directory / "worker.lock"))
        self.studio = self.stack.enter_context(studio._StudioServer(Engine(self.project), 0, studio.ROOT / "studio"))
        loop = threading.Thread(target=self.studio.serve_forever, kwargs={"poll_interval": 0.01})
        loop.start()
        self.stack.callback(loop.join)
        self.stack.callback(self.studio.shutdown)

    def record(self, state):
        sessions.save(self.directory, {"session": {"id": SESSION, "state": state, "expiresAt": self.expires}})

    def request(self, args, *, route="/api/pad", headers=None, method="POST"):
        auth = {"X-AppLoop-Token": self.studio.token, "Origin": self.studio.origin,
                "Content-Type": "application/json"}
        auth.update(headers or {})
        body = args if isinstance(args, str) else json.dumps(args)
        with closing(http.client.HTTPConnection("127.0.0.1", self.studio.server_port, timeout=2)) as conn:
            conn.request(method, route, body, auth)
            response = conn.getresponse()
            return response.status, response.headers, json.loads(response.read())

    def start(self):
        with patch.object(pairing, "_qr", return_value="data:image/png;base64,AA==") as qr:
            status, headers, result = self.request(START)
        self.assertEqual(status, 200, result)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(set(result), {*INACTIVE, "url", "qr"})
        self.assertTrue(result["active"])
        self.assertGreaterEqual(result["remainingSeconds"], 0)
        self.assertLessEqual(result["remainingSeconds"], 30)
        self.assertEqual(result["qr"], "data:image/png;base64,AA==")
        qr.assert_called_once_with(result["url"])
        parts = urlsplit(result["url"])
        self.assertEqual((parts.scheme, parts.hostname, parts.path, parts.query), ("http", "127.0.0.1", "/", ""))
        self.assertRegex(parts.fragment, r"^token=[A-Za-z0-9_-]{43}$")
        return parts

    def connection(self, parts):
        return socket.create_connection((parts.hostname, parts.port), timeout=1)

    def assert_listener_closed(self, parts, listener):
        listener.thread.join(2)
        self.assertFalse(listener.thread.is_alive())
        with self.assertRaises(ConnectionRefusedError), closing(self.connection(parts)):
            pass

    def test_start_status_and_stop_are_scoped_and_return_token_once(self):
        parts = self.start()
        listener = self.studio.pairings._listeners[SESSION]
        self.assertEqual(self.request(START)[0], 409)
        status, _, active = self.request({"action": "status", "sessionId": SESSION})
        self.assertEqual(status, 200)
        self.assertEqual(set(active), set(INACTIVE))
        self.assertTrue(active["active"])
        with closing(http.client.HTTPConnection(parts.hostname, parts.port, timeout=2)) as conn:
            conn.request("GET", "/")
            self.assertEqual(conn.getresponse().status, 200)
            conn.request("GET", f"/api/preview/{SESSION}")
            self.assertEqual(conn.getresponse().status, 404)
        request = {"action": "stop", "sessionId": SESSION}
        self.assertEqual(self.request(request)[2], INACTIVE)
        self.assertEqual(self.request(request)[2], INACTIVE)
        self.assert_listener_closed(parts, listener)
        self.assertNotEqual(self.start().fragment, parts.fragment)

    def test_studio_guards_and_strict_pairing_schema_reject_before_binding(self):
        for headers, expected in (
            ({"X-AppLoop-Token": "bad"}, 403), ({"Origin": "null"}, 403),
            ({"Host": "localhost"}, 403), ({"Content-Type": "text/plain"}, 415),
            ({"Transfer-Encoding": "chunked"}, 400),
        ):
            self.assertEqual(self.request(START, headers=headers)[0], expected)
        self.assertEqual(self.request(START, method="GET")[0], 404)
        for data in (
            {**START, "bind": "0.0.0.0"}, {**START, "bind": "localhost"},
            {**START, "bind": "127.0.0.2"}, {**START, "bind": "10.0.1.1"},
            {**START, "bind": "8.8.8.8", "allowLan": True},
            {**START, "bind": "192.168.255.255", "allowLan": True},
            {**START, "allowLan": 1}, {**START, "allowPreview": True},
            {**START, "action": "status"}, {**START, "sessionId": "../../bad"},
            '{"action":"status","action":"start"}',
        ):
            with self.subTest(data=data):
                self.assertEqual(self.request(data)[0], 400)
        self.assertEqual(self.request({**START, "sessionId": "b" * 32})[0], 409)
        self.record("starting")
        self.assertEqual(self.request(START)[0], 409)
        self.assertFalse(self.studio.pairings._listeners)

    def test_external_session_end_closes_listener_without_studio_requests(self):
        parts = self.start()
        listener = self.studio.pairings._listeners[SESSION]
        self.record("stopping")
        self.assert_listener_closed(parts, listener)
        self.assertEqual(self.request({"action": "status", "sessionId": SESSION})[2], INACTIVE)

    def test_session_expiry_clips_pairing_and_closes_listener(self):
        self.expires = time.time() + 0.5
        self.record("running")
        parts = self.start()
        listener = self.studio.pairings._listeners[SESSION]
        self.assertLessEqual(listener.deadline - time.monotonic(), 0.5)
        self.assert_listener_closed(parts, listener)
        self.assertEqual(self.request(START)[0], 409)

    def test_pairing_hard_expiry_closes_listener_while_session_is_running(self):
        with patch.object(pairing, "_LIFETIME", 0.5):
            parts = self.start()
        listener = self.studio.pairings._listeners[SESSION]
        self.assert_listener_closed(parts, listener)
        self.assertNotEqual(self.start().fragment, parts.fragment)

    def test_studio_shutdown_closes_incomplete_pad_requests(self):
        parts = self.start()
        listener = self.studio.pairings._listeners[SESSION]
        with closing(self.connection(parts)) as peer:
            peer.sendall(b"POST /api/pencil HTTP/1.1\r\nHost: ")
            deadline = time.monotonic() + 1
            while not listener._sockets and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(listener._sockets)
            self.studio.shutdown()
            self.assertEqual(peer.recv(1), b"")
        self.assert_listener_closed(parts, listener)

    def test_session_stop_route_revokes_pairing(self):
        parts = self.start()
        listener = self.studio.pairings._listeners[SESSION]
        with patch.object(sessions, "call", return_value={"ok": True, "exitCode": 0}) as call:
            self.assertEqual(self.request({"sessionId": SESSION}, route="/api/stop")[0], 200)
        call.assert_called_once_with(self.store.project, "stop", {"sessionId": SESSION})
        self.assert_listener_closed(parts, listener)

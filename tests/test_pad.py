import contextlib
import http.client
import io
import json
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from apploop import pad


SESSION = "a" * 32
REQUEST = "c" * 32
PROJECT = Path("/project")
HOST = "127.0.0.1:4646"
ORIGIN = "http://" + HOST
TOKEN = "a-browser-token"


def sample(phase, time=0):
    return {"x": 0.25, "y": 0.75, "force": 0.7, "altitude": 1.1, "azimuth": 1.7,
            "time": time, "phase": phase}


class PadHttpTests(unittest.TestCase):
    def setUp(self):
        self.server = SimpleNamespace(
            origin=ORIGIN, host=HOST, token=TOKEN, deadline=time.monotonic() + 60,
            project=PROJECT, session_id=SESSION, commands=threading.Lock(),
            assets={"/": ("text/html; charset=utf-8", b"<h1>Pencil Pad</h1>")},
        )
        mocked = patch.object(pad.sessions, "call", return_value={
            "ok": True, "exitCode": 0,
            "receipt": {"canvasFound": True, "pointCount": 3, "sdkPosted": 3,
                        "nativePencil": True, "private": "/private/project"},
            "session": {"id": SESSION},
        })
        self.call = mocked.start()
        self.addCleanup(mocked.stop)

    def raw_request(self, request_line, headers, body=b""):
        request = request_line + b"\r\n" + b"".join(
            name.encode() + b": " + value.encode() + b"\r\n"
            for name, value in headers
        ) + b"\r\n" + body
        outgoing = io.BytesIO()
        wire = SimpleNamespace(
            settimeout=lambda timeout: None,
            makefile=lambda mode, size: io.BytesIO(request),
            sendall=outgoing.write,
        )
        pad._Handler(wire, ("local-test", 0), self.server)
        peer = SimpleNamespace(makefile=lambda mode: io.BytesIO(outgoing.getvalue()))
        with http.client.HTTPResponse(peer) as response:
            response.begin()
            return response.status, dict(response.getheaders()), response.read()

    def api(self, payload=None, **headers):
        body = payload if isinstance(payload, bytes) else json.dumps(
            payload if payload is not None else {"action": "status", "requestId": REQUEST}
        ).encode()
        auth = {"Host": HOST, "Origin": ORIGIN, "X-AppLoop-Token": TOKEN,
                "Content-Type": "application/json", "Content-Length": str(len(body))}
        auth.update(headers)
        status, _, data = self.raw_request(
            b"POST /api/pencil HTTP/1.1",
            [(key, value) for key, value in auth.items() if value is not None], body)
        return status, json.loads(data)

    def test_serves_only_known_assets_without_caching_or_logging(self):
        logs = io.StringIO()
        with contextlib.redirect_stderr(logs):
            code, headers, body = self.raw_request(b"GET / HTTP/1.1", [("Host", HOST)])
            missing, _, _ = self.raw_request(b"GET /arbitrary HTTP/1.1", [("Host", HOST)])
        self.assertEqual((code, missing), (200, 404))
        self.assertIn(b"Pencil Pad", body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(logs.getvalue(), "")
        self.call.assert_not_called()

    def test_requires_exact_host_origin_and_browser_token(self):
        cases = (
            ({"Host": "localhost:4646"}, 403),
            ({"Origin": None}, 403),
            ({"Origin": "null"}, 403),
            ({"Origin": ORIGIN + ".example"}, 403),
            ({"X-AppLoop-Token": None}, 401),
            ({"X-AppLoop-Token": "wrong"}, 401),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                self.assertEqual(self.api(**headers)[0], expected)
        self.call.assert_not_called()

    def test_delivers_only_to_paired_session_and_limits_receipt(self):
        points = [sample("down"), sample("move", 0.05), sample("up", 0.07)]
        code, data = self.api({"action": "stroke", "requestId": REQUEST, "points": points})
        self.assertEqual(code, 200)
        self.call.assert_called_once_with(PROJECT, "pencil", {
            "action": "stroke", "sessionId": SESSION, "requestId": "pad-" + REQUEST, "points": points,
        })
        self.assertEqual(data["receipt"], {"layer": "pencilkit-document", "nativePencil": False,
                                           "canvasFound": True, "pointCount": 3, "sdkPosted": 3})
        self.assertNotIn("session", data)

    def test_accepts_cancel_hover_and_hover_exit(self):
        commands = [
            [sample("down"), sample("cancel", 0.1)],
            [sample("hover"), sample("hoverEnd", 0.1)],
            [sample("hoverEnd")],
        ]
        for points in commands:
            with self.subTest(points=points):
                self.assertEqual(self.api({"action": "stroke", "requestId": REQUEST, "points": points})[0], 200)
        self.assertEqual(self.call.call_count, len(commands))

    def test_rejects_invalid_payloads_without_dispatch(self):
        self.assertEqual(self.api(**{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.api(**{"Content-Length": str(pad.REQUEST_LIMIT + 1)})[0], 413)
        payload = {"action": "stroke", "requestId": REQUEST}
        cases = (
            b'{"action":"status","action":"clear"}',
            {"action": "status", "requestId": REQUEST, "sessionId": SESSION},
            {**payload, "points": [sample("down"), sample("hover")]},
            {**payload, "points": [sample("down", 0.1), sample("up")]},
            {**payload, "points": [sample("down"), sample("up", 3601)]},
            {**payload, "points": [sample("down"), {**sample("up"), "force": 1.1}]},
            {**payload, "points": [sample("down")] + [sample("move")] * 2047 + [sample("up")]},
        )
        for index, body in enumerate(cases):
            with self.subTest(case=index):
                self.assertEqual(self.api(body)[0], 400)
        self.call.assert_not_called()

    def test_busy_and_expired_requests_are_never_dispatched(self):
        with self.server.commands:
            self.assertEqual(self.api()[0], 409)
        self.server.deadline = time.monotonic() - 1
        code, data = self.api()
        self.assertEqual(code, 410)
        self.assertEqual(data["error"]["code"], "PAD_EXPIRED")
        self.call.assert_not_called()

    def test_propagates_sanitized_backend_error(self):
        self.call.return_value = {
            "exitCode": 4,
            "error": {"code": "BRIDGE_TIMEOUT", "message": "/private/project"},
        }
        code, data = self.api()
        self.assertEqual(code, 504)
        self.assertEqual(data["error"]["code"], "BRIDGE_TIMEOUT")
        self.assertNotIn("/private", str(data))


class PadServeTests(unittest.TestCase):
    def test_requires_explicit_owned_address_category(self):
        for address in ("127.0.0.1", "127.0.0.2"):
            pad._check_bind(address, False)
        for address in ("10.1.2.3", "172.16.0.2", "192.168.1.20"):
            pad._check_bind(address, True)
            with self.assertRaises(ValueError):
                pad._check_bind(address, False)
        for address in ("0.0.0.0", "8.8.8.8", "100.64.0.2", "172.32.0.2", "::1", "localhost"):
            with self.assertRaises(ValueError):
                pad._check_bind(address, True)

    def test_refuses_inactive_session(self):
        for state, expires in (("starting", 60), ("running", -1), ("stopped", 60)):
            with self.subTest(state=state, expires=expires), patch.object(pad.sessions, "call",
                return_value={"ok": True, "session": {"state": state, "expiresAt": time.time() + expires}}
            ) as call, patch.object(pad, "_Server") as server, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(pad.serve(PROJECT, SESSION), 3)
                call.assert_called_once_with(PROJECT, "status", {"sessionId": SESSION})
                server.assert_not_called()

    def test_link_fragment_lifetime_and_lan_warning(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(pad.sessions, "call", return_value={
            "ok": True, "session": {"state": "running", "expiresAt": time.time() + 60},
        }), patch.object(pad, "_Server") as server, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            handler = server.return_value.__enter__.return_value
            handler.origin = "http://192.168.1.20:4646"
            handler.token = TOKEN
            handler.deadline = time.monotonic() - 1
            self.assertEqual(pad.serve(PROJECT, SESSION, bind="192.168.1.20", allow_lan=True), 0)
        address, project, session, assets, lifetime = server.call_args.args
        self.assertEqual((address, project, session), (("192.168.1.20", 0), PROJECT, SESSION))
        self.assertEqual(set(assets), {"/", "/pad.js", "/pad.css"})
        self.assertTrue(0 < lifetime <= 60)
        self.assertEqual(stdout.getvalue(), f"http://192.168.1.20:4646/#token={TOKEN}\n")
        self.assertIn("unencrypted", stderr.getvalue())

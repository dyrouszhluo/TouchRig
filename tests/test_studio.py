"""Exercise Studio over loopback with fake sessions and media."""

from contextlib import closing, redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from apploop import __version__, studio
from apploop.core import Engine


def _fixtures(directory):
    directory.mkdir()
    for name, _ in studio._ASSETS.values():
        (directory / name).write_text(name, encoding="utf-8")


class StudioHTTPTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.project = Path(workspace.name) / "My Project"
        self.project.mkdir()
        home = patch.dict(os.environ, {"APPLOOP_HOME": str(Path(workspace.name) / "state")})
        home.start()
        self.addCleanup(home.stop)
        self.assets = assets = Path(workspace.name) / "studio"
        _fixtures(assets)
        (assets / "private.json").write_text("private", encoding="utf-8")
        self.engine = Engine(self.project)
        self.server = studio._StudioServer(self.engine, 0, assets)
        self.addCleanup(self.server.server_close)
        listener = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        listener.start()
        self.addCleanup(listener.join)
        self.addCleanup(self.server.shutdown)
        self.auth = {"X-AppLoop-Token": self.server.token}

    def request(self, method, path, headers=None, body=None, *, server=None):
        conn = http.client.HTTPConnection("127.0.0.1", (server or self.server).server_port, timeout=2)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_shell_is_public_but_only_allowlisted_assets_are_served(self):
        for path, (name, content_type) in studio._ASSETS.items():
            with self.subTest(path=path):
                status, headers, body = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], content_type)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertEqual(body, name.encode())
        for path in ("/private.json", "/../private.json", "/%2e%2e/private.json", "/etc/passwd",
                     "/index.html?unused=1"):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path, self.auth)[0], 404)

    def test_info_uses_engine_identity_without_launching_sessions(self):
        with patch("apploop.sessions.call") as call:
            status, headers, body = self.request("GET", "/api/info", {
                **self.auth, "Origin": self.server.origin,
            })
        call.assert_not_called()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {
            "ok": True, "exitCode": 0, "version": "P2", "productVersion": __version__, "projectName": self.project.name,
            "projectId": self.engine.project_id,
        })
        self.assertNotIn(str(self.engine.project).encode(), body)
        self.assertNotIn(self.server.token.encode(), body)
        self.assertNotIn("Set-Cookie", headers)

    def test_host_origin_and_auth_are_checked_before_dispatch(self):
        with patch("apploop.sessions.call") as call:
            for headers in (
                {}, {"X-AppLoop-Token": "wrong"},
                {"X-AppLoop-Token": b"\xff"}, {"Cookie": f"token={self.server.token}"},
                {**self.auth, "Host": "localhost"},
                {**self.auth, "Origin": "http://evil.invalid"},
                {**self.auth, "Origin": "null"},
            ):
                with self.subTest(header_names=list(headers)):
                    status, response_headers, body = self.request(
                        "POST", "/api/list", {"Content-Type": "application/json", **headers}, "{}")
                    self.assertEqual(status, 403)
                    self.assertNotIn("Access-Control-Allow-Origin", response_headers)
                    self.assertNotIn(self.server.token.encode(), body)
            self.assertEqual(self.request("GET", "/", {"Host": "elsewhere.invalid"})[0], 403)
            self.assertEqual(self.request("GET", f"/api/info?token={self.server.token}")[0], 403)
            self.assertNotIn("Access-Control-Allow-Origin", self.request(
                "OPTIONS", "/api/list", {"Origin": "http://evil.invalid"})[1])
        call.assert_not_called()

    def test_ambiguous_header_is_rejected(self):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)) as conn:
            conn.putrequest("GET", "/api/info")
            conn.putheader("X-AppLoop-Token", self.server.token)
            conn.putheader("X-AppLoop-Token", self.server.token)
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 403)

    def test_control_requests_dispatch_only_allowed_names_and_json_objects(self):
        headers = {**self.auth, "Content-Type": "application/json; charset=utf-8"}
        reply = {"ok": True, "exitCode": 0, "session": {"state": "starting"}}
        with patch("apploop.sessions.call", return_value=reply) as call:
            payload = {"requestId": "start-test", "demo": True, "allowPreview": True}
            status, _, body = self.request("POST", "/api/start", headers, json.dumps(payload))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), reply)
            call.assert_called_once_with(self.engine.project, "start", payload)
            call.reset_mock()
            for body in ("[1]", "null", '{"x":NaN}', '{"x":1,"x":2}', "{", b'{"x":"\xff"}'):
                with self.subTest(body=body):
                    self.assertEqual(self.request("POST", "/api/start", headers, body)[0], 400)
            self.assertEqual(self.request("POST", "/api/start", self.auth, "{}")[0], 415)
            self.assertEqual(self.request("POST", "/api/start", {
                **headers, "Content-Length": str(studio.REQUEST_LIMIT + 1),
            }, "{}")[0], 413)
            self.assertEqual(self.request("POST", "/api/start", {
                **headers, "Transfer-Encoding": "chunked",
            }, "{}")[0], 400)
            self.assertEqual(self.request("POST", "/api/read", headers, "{}")[0], 404)
            call.assert_not_called()

    def test_studio_only_reads_an_existing_android_runtime_on_a_project_lease(self):
        headers = {**self.auth, "Content-Type": "application/json"}
        lab = studio.MobileLab("a" * 32, "emulator-5554", "b" * 32, threading.Event())
        snapshot = {"serial": lab.serial, "leaseId": lab.lease,
                    "package": "dev.apploop.androidlab", "operation": "snapshot"}
        def send(payload):
            return self.request("POST", "/api/android_stream", headers, json.dumps(payload))[0]
        with patch.object(self.engine, "call", return_value={"ok": True, "exitCode": 0}) as tool:
            for action in ("connect", "disconnect", "wait", "changes"):
                self.assertEqual(send({**snapshot, "operation": action}), 403)
            self.assertEqual(send({**snapshot, "allowDevice": True}), 403)
            self.assertEqual(send({**snapshot, "leaseId": None}), 403)
            self.server.lab = lab
            self.assertEqual(send({**snapshot, "serial": "emulator-5556"}), 403)
            self.assertEqual(send({**snapshot, "package": "some.other.app"}), 403)
            tool.assert_not_called()
            self.assertEqual(send(snapshot), 200)
            tool.assert_called_once_with("apploop_android_stream", snapshot)

    def test_mobile_demo_serves_only_its_own_targets_and_shuts_down_on_request(self):
        headers = {**self.auth, "Content-Type": "application/json"}
        self.assertEqual(404, self.request("POST", "/api/lab_end", headers, "{}")[0])
        lab = studio.MobileLab("a" * 32, "emulator-5554", "b" * 32, threading.Event())
        self.server.lab = lab
        self.assertEqual(200, self.save_layout(lab.layout()))
        info = json.loads(self.request("GET", "/api/info", self.auth)[2])
        self.assertLessEqual(info["mobileLabSeconds"], 900)
        self.assertGreater(info["mobileLabSeconds"], 0)
        target = {"serial": lab.serial, "leaseId": lab.lease}
        listing = {"ok": True, "exitCode": 0, "devices": [
            {**target, "kind": "emulator", "state": "device"},
            {"serial": "private-phone", "kind": "device", "state": "device"},
            {**target, "kind": "emulator", "state": "device", "leaseId": "e" * 32}]}
        with patch.object(self.engine, "call", return_value=listing) as tool:
            status, _, data = self.request("POST", "/api/devices_list", headers, "{}")
            self.assertEqual(200, status)
            tool.assert_called_once_with("apploop_android_devices", {})
            rows = json.loads(data)["devices"]
            self.assertEqual([lab.key], [d["key"] for d in rows])
            self.assertNotIn(b"private-phone", data)
            tool.reset_mock()
            for action, args in [
                ("start", {"demo": True}), ("stop", {"sessionId": lab.session}),
                ("pad", {"action": "start", "sessionId": lab.session}),
                ("source", {"sessionId": lab.session, "camera": "device", "allowDevice": True}),
                ("pencil", {"sessionId": "c" * 32}),
                ("android_emulator_stop", {"leaseId": lab.lease}),
                ("android_preview", {**target, "allowDevice": True}),
                ("android_preview", {**target, "serial": "private-phone"}),
                ("android_snapshot", {**target, "leaseId": "e" * 32}),
                ("android_tap", {**target, "resourceId": "other.app:id/login"}),
                ("lab_end", {"sessionId": lab.session}),
            ]:
                with self.subTest(action=action):
                    self.assertEqual(403, self.request("POST", "/api/" + action, headers, json.dumps(args))[0])
            self.assertEqual(404, self.request("GET", "/api/preview/" + "e" * 32, self.auth)[0])
            tool.assert_not_called()
            self.assertEqual(200, self.request("POST", "/api/android_preview", headers, json.dumps(target))[0])
            tool.assert_called_once_with("apploop_android_preview", target)
        self.assertFalse(lab.stop.is_set())
        self.assertEqual(403, self.request("POST", "/api/lab_end", {}, "{}")[0])
        self.assertFalse(lab.stop.is_set())
        self.assertEqual(200, self.request("POST", "/api/lab_end", headers, "{}")[0])
        self.assertTrue(lab.stop.is_set())
        self.assertEqual(403, self.request("POST", "/api/list", headers, "{}")[0])

    def test_lab_checks_bind_the_selected_pair_and_preserve_business_failures(self):
        headers = {**self.auth, "Content-Type": "application/json"}
        request = {"name": "runtime-login", "requestId": "f" * 32}

        def submit(payload):
            status, _, data = self.request("POST", "/api/lab_check", headers, json.dumps(payload))
            return status, json.loads(data)

        self.assertEqual(404, submit(request)[0])
        lab = studio.MobileLab("a" * 32, "emulator-5554", "b" * 32, threading.Event())
        self.server.lab = lab
        report = {"ok": False, "exitCode": 1, "journey": request["name"], "targets": [
            {"platform": "ios", "failure": {"code": "JOURNEY_ASSERTION_FAILED", "index": 4}}]}
        with patch.object(self.engine, "call", return_value=report) as tool:
            for change in ({"ios": {}}, {"android": {}}, {"allowDevice": True},
                           {"name": "project-run"}, {"requestId": []}, {"requestId": "invalid"}):
                self.assertEqual(403, submit({**request, **change})[0])
            with lab.edits:
                self.assertEqual(409, submit(request)[0])
            tool.assert_not_called()
            status, response = submit(request)
            self.assertEqual(status, 200)
            self.assertFalse(response["report"]["ok"])
            self.assertEqual(response["report"], report)
            tool.assert_called_once_with("apploop_journey_run", {
                **request, "bundled": True, "ios": {"sessionId": lab.session},
                "android": {"serial": lab.serial, "leaseId": lab.lease, "package": "dev.apploop.androidlab"},
            })
            tool.return_value = {"ok": False, "exitCode": 3, "error": {"code": "JOURNEY_TARGET_BUSY"}}
            status, response = submit({**request, "name": "runtime-recovery"})
            self.assertEqual(status, 409)
            self.assertNotIn("report", response)

    def test_demo_with_expired_deadline_cannot_operate_targets(self):
        lab = studio.MobileLab("a" * 32, "emulator-5554", "b" * 32, threading.Event(), deadline=0)
        self.assertEqual(lab.remaining, 0)
        self.assertFalse(lab.allows("source", {"sessionId": lab.session, "camera": "off", "microphone": "synthetic"}))
        self.assertFalse(lab.allows("android_preview", {"serial": lab.serial, "leaseId": lab.lease}))

    def layout(self):
        return {
            "version": 1,
            "configurations": [{
                "key": "demo-phone", "name": "iPhone · 相机", "model": "iphone", "demo": False,
                "x": -25.5, "y": 40, "depth": 1, "path": "App Folder/App.xcodeproj", "scheme": "App",
                "link": "a" * 32, "imported": False, "template": False, "manual": True,
            }],
            "selected": "demo-phone",
            "hidden": ["b" * 32],
            "view": {"x": 5, "y": 170, "zoom": 1.3},
            "inspector": True,
            "timeline": False,
        }

    def save_layout(self, layout):
        return self.request("POST", "/api/layout", {**self.auth, "Content-Type": "application/json"},
                            json.dumps({"layout": layout}))[0]

    def test_layout_persists_across_ports_and_is_project_scoped(self):
        path = self.engine.root / "studio-layout.json"
        self.assertIsNone(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"])
        self.assertFalse(path.exists())
        with patch("apploop.sessions.call") as call:
            self.assertEqual(self.save_layout(self.layout()), 200)
            for project, want in ((self.project, self.layout()), (self.project.parent, None)):
                with studio._StudioServer(Engine(project), 0, self.assets) as server:
                    self.assertNotEqual(server.server_port, self.server.server_port)
                    handler = threading.Thread(target=server.handle_request)
                    handler.start()
                    try:
                        status, headers, body = self.request(
                            "GET", "/api/layout", {"X-AppLoop-Token": server.token}, server=server,
                        )
                    finally:
                        handler.join()
                    self.assertEqual(status, 200)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(json.loads(body)["layout"], want)
                    self.assertNotIn(server.token.encode(), body)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.engine.root.stat().st_mode & 0o777, 0o700)
        call.assert_not_called()

    def test_layout_rejects_untrusted_requests_and_preserves_previous_value(self):
        layout = self.layout()
        self.assertEqual(self.save_layout(layout), 200)
        for headers in ({}, {**self.auth, "Host": "localhost"}, {**self.auth, "Origin": "https://other.invalid"}):
            for method in ("GET", "POST"):
                self.assertEqual(self.request(method, "/api/layout", headers)[0], 403)

        headers = {**self.auth, "Content-Type": "application/json"}
        for body in ('{}', '{"layout":null,"token":"secret"}', '{"layout":null,"layout":null}'):
            self.assertEqual(self.request("POST", "/api/layout", headers, body)[0], 400)
        self.assertEqual(self.request("POST", "/api/layout", self.auth, "{}")[0], 415)
        self.assertEqual(self.request("POST", "/api/layout", {
            **headers, "Content-Length": str(studio.REQUEST_LIMIT + 1),
        }, "{}")[0], 413)

        self.project.joinpath("External.xcodeproj").symlink_to(self.project.parent)
        for field, value in (
            ("name", "tab\t"), ("x", True), ("y", -1_000_001), ("depth", 0.5), ("model", "mac"),
            ("path", "../Other.xcodeproj"), ("path", "/Other.xcworkspace"), ("path", "External.xcodeproj"),
            ("scheme", "A&b"), ("link", "bad"), ("camera", "device"), ("points", []), ("allowPreview", True),
        ):
            with self.subTest(field=field, value=value):
                invalid = self.layout()
                invalid["configurations"][0][field] = value
                self.assertEqual(self.save_layout(invalid), 400)
        for field, value in (
            ("configurations", [{}, {}]), ("configurations", layout["configurations"] * 2),
            ("selected", "missing"), ("hidden", ["a" * 32]), ("view", {"x": 1, "y": 2, "zoom": 0}),
            ("timeline", 1), ("version", True),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(self.save_layout({**layout, field: value}), 400)
        self.assertEqual(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"], layout)

    def test_layout_defaults_after_reset_corruption_and_unsafe_storage(self):
        self.assertEqual(self.save_layout(self.layout()), 200)
        path = self.engine.root / "studio-layout.json"
        for body in ("", "{}", "broken", '{"version":1,"version":1}', " " * (studio.REQUEST_LIMIT + 1)):
            with self.subTest(length=len(body)):
                path.write_text(body)
                self.assertIsNone(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"])
        path.unlink()
        other = self.engine.root / "other.json"
        other.write_text(json.dumps(self.layout()))
        other.chmod(0o600)
        path.symlink_to(other)
        self.assertIsNone(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"])
        self.assertEqual(self.save_layout(None), 200)
        self.assertIsNone(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"])
        self.assertEqual(json.loads(other.read_text()), self.layout())
        empty = {**self.layout(), "configurations": [], "selected": None}
        self.assertEqual(self.save_layout(empty), 200)
        self.assertEqual(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"], empty)
        self.engine.root.chmod(0o755)
        self.assertEqual(self.save_layout(self.layout()), 500)
        self.assertIsNone(json.loads(self.request("GET", "/api/layout", self.auth)[2])["layout"])

    def test_preview_is_authenticated_bounded_and_not_cached(self):
        jpeg = b"\xff\xd8\xffpreview\xff\xd9"
        session = "c" * 32
        route = f"/api/preview/{session}"
        with patch("apploop.sessions.preview", return_value=jpeg) as preview:
            self.assertEqual(self.request("GET", route)[0], 403)
            self.assertEqual(self.request("GET", "/api/preview/../../private.json", self.auth)[0], 404)
            preview.assert_not_called()
            status, headers, body = self.request("GET", route, self.auth)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "image/jpeg")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(body, jpeg)
            preview.assert_called_once_with(self.engine.project, session)
            with patch.object(studio, "PREVIEW_LIMIT", len(jpeg) - 1):
                self.assertEqual(self.request("GET", route, self.auth)[0], 409)
            preview.return_value = b"arbitrary data"
            self.assertEqual(self.request("GET", route, self.auth)[0], 409)
            preview.side_effect = RuntimeError("/secret/filesystem/path")
            status, _, body = self.request("GET", route, self.auth)
            self.assertEqual(status, 409)
            self.assertNotIn(b"/secret", body)

    def test_unexpected_errors_hide_details_and_do_not_log(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), patch("apploop.sessions.call", side_effect=RuntimeError(self.server.token)):
            status, _, body = self.request("POST", "/api/list", {
                **self.auth, "Content-Type": "application/json",
            }, "{}")
        self.assertEqual(status, 500)
        self.assertNotIn(self.server.token.encode(), body)
        self.assertEqual(stderr.getvalue(), "")


class StudioLaunchTests(unittest.TestCase):
    def test_asset_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            assets = root / "studio"
            _fixtures(assets)
            (root / "secret").write_text("private", encoding="utf-8")
            (assets / "index.html").unlink()
            (assets / "index.html").symlink_to(root / "secret")
            with self.assertRaises(OSError):
                studio._StudioServer(Engine(root), 0, assets)

    def test_browser_gets_fragment_and_failure_prints_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _fixtures(root / "studio")
            for browser_result, pencil in ((True, False), (False, False), (True, True), (False, True)):
                with self.subTest(browser_result=browser_result, pencil=pencil), redirect_stdout(io.StringIO()) as output:
                    with patch.object(studio, "ROOT", root), patch.object(
                        studio._StudioServer, "handle_request", side_effect=KeyboardInterrupt
                    ), patch.object(studio.webbrowser, "open", return_value=browser_result) as browser:
                        self.assertEqual(studio.serve(root, pencil=pencil), 0)
                    launch = browser.call_args.args[0]
                    parts = urlsplit(launch)
                    self.assertEqual(parts.hostname, "127.0.0.1")
                    self.assertGreater(parts.port, 0)
                    self.assertEqual(parts.path, "/")
                    self.assertEqual(parts.query, "")
                    self.assertRegex(parts.fragment, r"^token=[0-9a-f]{64}" + ("&pencil=1" if pencil else "") + "$")
                    self.assertEqual(output.getvalue(), "" if browser_result else launch + "\n")

    def test_loopback_startup_is_independent_of_dns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _fixtures(root / "studio")
            with patch("socket.getfqdn", side_effect=AssertionError("unexpected DNS lookup")):
                with studio._StudioServer(Engine(root), 0, root / "studio") as server:
                    self.assertEqual(server.server_name, "127.0.0.1")
                    self.assertEqual(server.origin, f"http://127.0.0.1:{server.socket.getsockname()[1]}")

    def test_no_open_flushes_usable_url_and_signals_close_listener(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _fixtures(root / "studio")
            for signum in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(signum=signum):
                    with subprocess.Popen(
                        [sys.executable, "-c",
                         "import sys; from pathlib import Path; from apploop import studio; "
                         "studio.ROOT = Path(sys.argv[1]); "
                         "raise SystemExit(studio.serve(studio.ROOT, open_browser=False))",
                         str(root)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=studio.ROOT,
                    ) as process:
                        try:
                            with selectors.DefaultSelector() as selector:
                                selector.register(process.stdout, selectors.EVENT_READ)
                                self.assertTrue(selector.select(5), "Studio launch link was not flushed.")
                            parts = urlsplit(process.stdout.readline().decode().strip())
                            self.assertEqual(parts.hostname, "127.0.0.1")
                            with closing(http.client.HTTPConnection(parts.hostname, parts.port, timeout=2)) as conn:
                                conn.request("GET", "/api/info", headers={
                                    "X-AppLoop-Token": parts.fragment.removeprefix("token="),
                                })
                                self.assertEqual(conn.getresponse().status, 200)
                            process.send_signal(signum)
                            _, stderr = process.communicate(timeout=5)
                            self.assertEqual(process.returncode, 0, stderr)
                            with self.assertRaises(ConnectionRefusedError):
                                with closing(http.client.HTTPConnection(parts.hostname, parts.port, timeout=2)) as conn:
                                    conn.request("GET", "/")
                        finally:
                            if process.poll() is None:
                                process.kill()


if __name__ == "__main__":
    unittest.main()

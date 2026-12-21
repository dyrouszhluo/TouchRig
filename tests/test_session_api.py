"""CLI and MCP session entry points exercised without simulator or device use."""

from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from apploop import cli, live, sessions
from apploop.core import Engine
from apploop.mcp import MCPServer
from apploop.profiles import PROFILES, ProfileEngine
from apploop.session_protocol import REQUIRED


SESSION_ID = "a" * 32
POINT = {"x": 0.5, "y": 0.25, "force": 0.71, "altitude": 0.8, "azimuth": 2, "time": 0, "phase": "down"}
POINTS = [POINT, {**POINT, "phase": "up", "time": 1}]


class SessionAPI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name).resolve()
        env = patch.dict(os.environ, APPLOOP_HOME=str(self.project / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.engine = Engine(self.project)

    def run_cli(self, *args, factory=Engine):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, "--project", str(self.project), "--json"], engine_factory=factory)
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def test_cli_dispatches_all_session_actions_with_global_options_at_end(self):
        inputs = [
            (["devices"], {}),
            (["list"], {}),
            (["start", "--demo", "--name", "Input Lab", "--model", "ipad", "--preview", "--ttl", "90"],
             {"demo": True, "name": "Input Lab", "model": "ipad", "allowPreview": True, "ttl": 90}),
            (["status", SESSION_ID], {"sessionId": SESSION_ID}),
            (["events", SESSION_ID, "--after", "4"], {"sessionId": SESSION_ID, "after": 4}),
            (["stream", SESSION_ID, "wait", "--after", "4", "--process-instance", "b" * 32,
              "--where", '{"storage.daily":1}', "--timeout-ms", "1200"],
             {"sessionId": SESSION_ID, "operation": "wait", "after": 4, "processInstance": "b" * 32,
              "where": {"storage.daily": 1}, "timeoutMs": 1200}),
            (["stop", SESSION_ID], {"sessionId": SESSION_ID}),
            (["source", SESSION_ID, "--camera", "off", "--microphone", "device", "--allow-device",
              "--duration", "8", "--fps", "12", "--tone", "600", "--seed", "11", "--request-id", "replace"],
             {"sessionId": SESSION_ID, "camera": "off", "microphone": "device", "allowDevice": True,
              "duration": 8, "fps": 12, "tone": 600, "seed": 11, "requestId": "replace"}),
            (["pencil", SESSION_ID, "--action", "undo"], {"sessionId": SESSION_ID, "action": "undo"}),
            (["tap", SESSION_ID, "photo.take", "--request-id", "tap"], {
                "sessionId": SESSION_ID, "target": "photo.take", "requestId": "tap"}),
            (["snapshot", SESSION_ID], {"sessionId": SESSION_ID}),
        ]
        with patch.object(sessions, "call", return_value={"ok": True, "exitCode": 0}) as backend:
            with patch.object(Engine, "_locked", side_effect=AssertionError("legacy run lock used")):
                for argv, expected in inputs:
                    with self.subTest(action=argv[0]):
                        self.assertEqual(self.run_cli("session", *argv), (0, {"ok": True, "exitCode": 0}, ""))
                        project, action, params = backend.call_args.args
                        self.assertEqual((project, action), (self.project, argv[0]))
                        if "requestId" in REQUIRED[action] and "requestId" not in expected:
                            self.assertRegex(params.pop("requestId"), r"^[0-9a-f]{32}$")
                        self.assertEqual(params, expected)

                self.run_cli("session", "start", "--demo")
                request_id = backend.call_args.args[2]["requestId"]
                self.run_cli("session", "start", "--demo")
                self.assertNotEqual(request_id, backend.call_args.args[2]["requestId"])

    def test_cli_preview_opts_in_and_returns_json_image(self):
        frame = b"\xff\xd8fake\xff\xd9"
        with patch.object(sessions, "_preview_frame", return_value=frame) as capture:
            code, result, _ = self.run_cli("session", "preview", SESSION_ID)
            self.assertEqual((code, result["error"]["code"]), (3, "PREVIEW_FORBIDDEN"))
            capture.assert_not_called()
            code, result, _ = self.run_cli("session", "preview", SESSION_ID, "--allow-preview")
            self.assertEqual(code, 0)
            self.assertEqual(result, {"ok": True, "exitCode": 0,
                                      "mimeType": "image/jpeg", "data": "/9hmYWtl/9k="})
            capture.assert_called_once_with(self.project, SESSION_ID)

    def test_mcp_image_blocks_and_preview_profiles(self):
        expected_profiles = {
            "apploop_session_preview": {"all", "ios"},
            "apploop_devices_preview": {"all", "ios"},
            "apploop_android_preview": {"all", "android"},
        }

        def request(server, method, **params):
            return server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            })["result"]

        for profile in PROFILES:
            server = MCPServer(ProfileEngine(self.engine, profile))
            request(server, "initialize")
            names = {tool["name"] for tool in request(server, "tools/list")["tools"]}
            for name, profiles in expected_profiles.items():
                self.assertEqual(name in names, profile in profiles)
                if profile not in profiles:
                    result = request(server, "tools/call", name=name)
                    self.assertTrue(result["isError"])
                    self.assertEqual(result["structuredContent"]["error"]["code"], "unknown_tool")

        backend = Mock()
        server = MCPServer(backend)
        request(server, "initialize")
        for name in expected_profiles:
            mime = "image/jpeg" if name == "apploop_session_preview" else "image/png"
            payload = {"mimeType": mime, "width": 1, "height": 1}
            backend.call.return_value = {**payload, "data": "aW1hZ2U="}
            result = request(server, "tools/call", name=name)
            self.assertFalse(result["isError"])
            self.assertEqual(result["structuredContent"], payload)
            self.assertEqual(json.loads(result["content"][0]["text"]), payload)
            self.assertEqual(result["content"][1], {"type": "image", "mimeType": mime, "data": "aW1hZ2U="})
            self.assertEqual(backend.call.return_value["data"], "aW1hZ2U=")
            backend.call.return_value["ok"] = False
            result = request(server, "tools/call", name=name)
            self.assertTrue(result["isError"])
            self.assertEqual(len(result["content"]), 1)
            self.assertNotIn("data", result["structuredContent"])

        backend.call.return_value = {"data": "YXJ0aWZhY3Q="}
        result = request(server, "tools/call", name="apploop_artifact_read")
        self.assertEqual(result["structuredContent"], backend.call.return_value)
        self.assertEqual(len(result["content"]), 1)

    def test_cli_requires_fresh_explicit_device_consent(self):
        starts = ["session", "start", "--demo", "--camera", "device"]
        replaces = ["session", "source", SESSION_ID, "--camera", "off", "--microphone", "device"]
        with patch.object(sessions, "start", return_value={"ok": True, "exitCode": 0}) as start:
            self.assertEqual(self.run_cli(*starts, "--allow-device")[0], 0)
            self.assertTrue(start.call_args.args[1]["allowDevice"])
            for args in (starts, replaces):
                with self.subTest(args=args):
                    result, output, _ = self.run_cli(*args)
                    self.assertEqual(result, 3)
                    self.assertEqual(output["error"]["code"], "DEVICE_CONSENT_REQUIRED")
            start.assert_called_once()

    def test_authorize_validates_before_preparing_and_only_requests_selected_inputs(self):
        with patch.object(live, "prepare", return_value=Path("/mock/host")) as prepare, \
                patch.object(live.subprocess, "run") as run:
            for flags in ((), ("--allow-device",), ("--camera",)):
                code, _, _ = self.run_cli("session", "authorize", *flags)
                self.assertIn(code, (2, 3))
            prepare.assert_not_called()
            run.assert_not_called()
            run.return_value = Mock(returncode=0, stdout=b'{"camera":{"available":true,"authorization":"authorized"}}')
            code, report, _ = self.run_cli("session", "authorize", "--camera", "--allow-device")
            self.assertEqual(code, 0)
            self.assertEqual(set(report), {"ok", "exitCode", "camera"})
            self.assertEqual(run.call_args.args[0], ["/mock/host", "authorize", "--allow-device", "--camera", "device"])
            self.assertEqual(run.call_args.kwargs["timeout"], 190)

    def test_authorize_fails_closed_on_host_errors_and_invalid_results(self):
        with patch.object(live, "prepare", return_value=Path("/mock/host")), \
                patch.object(live.subprocess, "run") as run:
            for result in (Mock(returncode=3, stderr=b'{"code":"permission_denied","message":"private"}'),
                           Mock(returncode=0, stdout=b'{"camera":{"available":true,"authorization":"denied"}}'),
                           Mock(returncode=0, stdout=b'broken')):
                run.return_value = result
                code, report, _ = self.run_cli("session", "authorize", "--camera", "--allow-device")
                self.assertEqual(code, 3)
                self.assertNotIn("private", json.dumps(report))
            run.side_effect = live.subprocess.TimeoutExpired("host", 190)
            code, report, _ = self.run_cli("session", "authorize", "--microphone", "--allow-device")
            self.assertEqual((code, report["error"]["code"]), (3, "permission_timeout"))

    def test_cli_reads_pencil_from_a_file_or_pipe(self):
        file = self.project / "points.json"
        file.write_text(json.dumps(POINTS), encoding="utf-8")
        with patch.object(sessions, "call", return_value={"ok": True, "exitCode": 0}) as backend:
            for options in (["--points", str(file)], ["--points", "-"], []):
                with patch.object(sys, "stdin", io.StringIO(json.dumps(POINTS))):
                    code, _, _ = self.run_cli("session", "pencil", SESSION_ID, *options)
                self.assertEqual(code, 0)
                self.assertEqual(backend.call_args.args[2]["points"], POINTS)

            backend.reset_mock()
            with patch.object(sys, "stdin", io.StringIO("[")):
                code, error, _ = self.run_cli("session", "pencil", SESSION_ID, "--points", "-")
            self.assertEqual(code, 2)
            self.assertEqual(error["error"]["code"], "INVALID_ARGUMENTS")
            backend.assert_not_called()

    def test_canvas_and_pad_dispatch_without_engine_and_accept_global_flags(self):
        studio, pad = ModuleType("apploop.studio"), ModuleType("apploop.pad")
        studio.serve, pad.serve = Mock(return_value=0), Mock(return_value=0)
        factory = Mock(side_effect=AssertionError("interactive commands constructed Engine"))
        with patch.dict(sys.modules, {"apploop.studio": studio, "apploop.pad": pad}):
            self.assertEqual(self.run_cli("canvas", "--no-open", "--port", "0", factory=factory)[0], 0)
            studio.serve.assert_called_once_with(self.project, port=0, open_browser=False, pencil=False)
            self.assertEqual(self.run_cli("canvas", "--pencil", "--port", "1234", factory=factory)[0], 0)
            studio.serve.assert_called_with(self.project, port=1234, open_browser=True, pencil=True)
            self.assertEqual(self.run_cli("canvas", "--mobile-demo", "avd", "--pencil", factory=factory)[0], 2)
            self.assertEqual(self.run_cli("pad", SESSION_ID, factory=factory)[0], 0)
            self.assertEqual(self.run_cli("pad", SESSION_ID, "--bind", "0.0.0.0", "--port", "8000",
                                          "--seconds", "90", "--allow-lan", factory=factory)[0], 0)
        self.assertEqual(studio.serve.call_count, 2)
        self.assertEqual(pad.serve.call_count, 2)
        self.assertEqual(pad.serve.call_args_list[0].kwargs,
                         {"bind": "127.0.0.1", "port": 0, "seconds": 600, "allow_lan": False})
        pad.serve.assert_called_with(self.project, SESSION_ID, bind="0.0.0.0", port=8000,
                                    seconds=90, allow_lan=True)
        factory.assert_not_called()

    def test_mcp_advertises_strict_nested_schema_and_returns_session_errors(self):
        server = MCPServer(self.engine)

        def request(method, **params):
            return server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            })["result"]

        self.assertIn(request("initialize", protocolVersion="2025-11-25")["protocolVersion"],
                      ("2025-11-25", "2025-06-18"))
        tools = {tool["name"]: tool["inputSchema"] for tool in request("tools/list")["tools"]}
        self.assertEqual({name for name in tools if name.startswith("apploop_session_")},
                         {"apploop_session_" + action for action in REQUIRED})
        pencil = tools["apploop_session_pencil"]
        self.assertFalse(pencil["additionalProperties"])
        points = pencil["properties"]["points"]
        item = points["items"]
        self.assertEqual(points["maxItems"], 2048)
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(set(item["required"]), POINT.keys())
        self.assertEqual(item["properties"]["force"]["maximum"], 1)

        preview_tool = "apploop_session_preview"
        self.assertEqual(set(tools[preview_tool]["required"]), {"sessionId", "allowPreview"})
        preview_args = {"sessionId": SESSION_ID, "allowPreview": True}
        with patch.object(sessions, "_preview_frame", return_value=b"\xff\xd8fake\xff\xd9") as capture:
            denied = request("tools/call", name=preview_tool, arguments={**preview_args, "allowPreview": False})
            self.assertTrue(denied["isError"])
            self.assertEqual(denied["structuredContent"]["error"]["code"], "PREVIEW_FORBIDDEN")
            self.assertEqual(len(denied["content"]), 1)
            capture.assert_not_called()
            allowed = request("tools/call", name=preview_tool, arguments=preview_args)
            self.assertFalse(allowed["isError"])
            self.assertEqual(allowed["content"][1],
                             {"type": "image", "mimeType": "image/jpeg", "data": "/9hmYWtl/9k="})
            self.assertNotIn("data", allowed["structuredContent"])
            capture.assert_called_once_with(self.project, SESSION_ID)

        empty = request("tools/call", name="apploop_session_list", arguments={})
        self.assertFalse(empty["isError"])
        self.assertEqual(empty["structuredContent"]["sessions"], [])

        wrong_points = [[POINT, {**POINTS[1], "secret": "private"}],
                        [POINT, {**POINTS[1], "force": True}],
                        [POINT, {**POINTS[1], "phase": "move"}]]
        for invalid in wrong_points:
            with self.subTest(invalid=invalid):
                response = request("tools/call", name="apploop_session_pencil", arguments={
                    "sessionId": SESSION_ID, "requestId": "pencil", "action": "stroke", "points": invalid,
                })
                self.assertTrue(response["isError"])
                result = response["structuredContent"]
                self.assertEqual(result, json.loads(response["content"][0]["text"]))
                self.assertEqual(result["error"]["code"], "INVALID_ARGUMENTS")
                self.assertNotIn("private", str(response))


if __name__ == "__main__":
    unittest.main()

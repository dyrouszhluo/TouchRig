import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import Any, Dict, List, Tuple
from unittest.mock import patch
from uuid import uuid4

from apploop.core import Engine

from apploop.mcp import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    RESOURCE_NOT_FOUND,
    SERVER_NOT_INITIALIZED,
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPServer,
    serve,
)
from apploop.review_store import Store


SAMPLE_TOOLS = [
    {
        "name": "apploop_doctor",
        "description": "Check environment readiness",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "apploop_describe",
        "description": "Describe engine and tools",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "apploop_scenario_run",
        "description": "Start a scenario run",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scenario": {"type": "string"},
                "requestId": {"type": "string"},
            },
            "required": ["scenario", "requestId"],
        },
    },
]


class FakeEngine:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    def call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((name, dict(args)))
        if name == "apploop_describe":
            return {
                "protocol": "1.0",
                "engineId": "apploop-local",
                "projectId": "abc123",
                "tools": SAMPLE_TOOLS,
            }
        if name == "apploop_doctor":
            return {"ok": True, "exitCode": 0}
        if name == "apploop_scenario_run":
            if "scenario" not in args:
                return {
                    "error": {"code": "invalid_args", "message": "scenario required"},
                    "exitCode": 2,
                }
            return {
                "runId": "run-001",
                "state": "queued",
                "done": False,
                "exitCode": None,
                "scenario": args["scenario"],
                "requestId": args.get("requestId", ""),
            }
        if name == "apploop_boom":
            raise RuntimeError("unexpected failure")
        return {
            "error": {"code": "unknown_tool", "message": f"Unknown tool: {name}"},
            "exitCode": 2,
        }


def _run_stdio(engine: FakeEngine, lines: List[str], binary: bool = True) -> List[Any]:
    payload = "\n".join(lines) + "\n"
    if binary:
        stdin = io.BytesIO(payload.encode("utf-8"))
        stdout = io.BytesIO()
        serve(engine, stdin=stdin, stdout=stdout)
        raw = stdout.getvalue().decode("utf-8")
    else:
        stdin = io.StringIO(payload)
        stdout = io.StringIO()
        serve(engine, stdin=stdin, stdout=stdout)
        raw = stdout.getvalue()
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


class TestMCPServer(unittest.TestCase):
    def test_initialize_negotiation_supported_and_fallback(self) -> None:
        engine = FakeEngine()
        server = MCPServer(engine)

        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "0.1"},
                },
            }
        )
        assert isinstance(resp, dict)
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", resp["result"]["capabilities"])
        self.assertEqual(resp["result"]["serverInfo"]["name"], "apploop")
        self.assertTrue(server.initialized)

        # Fallback for unsupported version
        server2 = MCPServer(engine)
        resp2 = server2.handle_message(
            {
                "jsonrpc": "2.0",
                "id": "init-2",
                "method": "initialize",
                "params": {"protocolVersion": "1999-01-01"},
            }
        )
        assert isinstance(resp2, dict)
        self.assertEqual(resp2["result"]["protocolVersion"], SUPPORTED_PROTOCOL_VERSIONS[0])

    def test_pre_initialize_guard_and_ping(self) -> None:
        engine = FakeEngine()
        server = MCPServer(engine)

        # ping allowed before initialize
        ping = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 1, "result": {}})

        # tools/list rejected before initialize
        blocked = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert isinstance(blocked, dict)
        self.assertEqual(blocked["error"]["code"], SERVER_NOT_INITIALIZED)

    def test_stdio_full_flow_structured_and_text(self) -> None:
        engine = FakeEngine()
        messages = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "",  # blank line ignored
            json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "apploop_scenario_run",
                        "arguments": {"scenario": "offline-check", "requestId": "req-1"},
                    },
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "apploop_scenario_run",
                        "arguments": {},
                    },
                }
            ),
        ]

        responses = _run_stdio(engine, messages, binary=True)
        # Only 4 requests had ids; notifications produced no responses
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4])

        # tools/list
        self.assertEqual(responses[1]["result"]["tools"], SAMPLE_TOOLS)

        # tools/call success -> structuredContent + text
        call_ok = responses[2]["result"]
        self.assertFalse(call_ok["isError"])
        self.assertEqual(call_ok["structuredContent"]["runId"], "run-001")
        self.assertEqual(call_ok["content"][0]["type"], "text")
        self.assertEqual(json.loads(call_ok["content"][0]["text"]), call_ok["structuredContent"])

        # tools/call engine error -> isError True, structuredContent + text
        call_err = responses[3]["result"]
        self.assertTrue(call_err["isError"])
        self.assertEqual(call_err["structuredContent"]["error"]["code"], "invalid_args")
        self.assertEqual(call_err["structuredContent"]["exitCode"], 2)
        self.assertEqual(json.loads(call_err["content"][0]["text"]), call_err["structuredContent"])

    def test_stdio_text_streams_and_exception_handling(self) -> None:
        engine = FakeEngine()
        messages = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "apploop_boom", "arguments": {}},
                }
            ),
        ]
        responses = _run_stdio(engine, messages, binary=False)
        self.assertEqual(len(responses), 2)
        res = responses[1]["result"]
        self.assertTrue(res["isError"])
        self.assertEqual(res["structuredContent"]["error"]["code"], "internal_error")
        self.assertIn("unexpected failure", res["structuredContent"]["error"]["message"])

    def test_jsonrpc_errors_and_batch(self) -> None:
        engine = FakeEngine()
        server = MCPServer(engine)
        server.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize"})

        # Parse error
        parse_resp = json.loads(server.handle_line("{not valid json") or "{}")
        self.assertEqual(parse_resp["error"]["code"], PARSE_ERROR)
        self.assertIsNone(parse_resp["id"])

        # Invalid request
        inv = server.handle_message({"jsonrpc": "1.0", "id": 10, "method": "ping"})
        assert isinstance(inv, dict)
        self.assertEqual(inv["error"]["code"], INVALID_REQUEST)

        # Method not found
        nf = server.handle_message({"jsonrpc": "2.0", "id": 11, "method": "resources/list"})
        assert isinstance(nf, dict)
        self.assertEqual(nf["error"]["code"], METHOD_NOT_FOUND)

        # Invalid params for tools/call
        bad_params = server.handle_message(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": ""}}
        )
        assert isinstance(bad_params, dict)
        self.assertEqual(bad_params["error"]["code"], INVALID_PARAMS)

        bad_args = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "apploop_doctor", "arguments": ["not", "dict"]},
            }
        )
        assert isinstance(bad_args, dict)
        self.assertEqual(bad_args["error"]["code"], INVALID_PARAMS)

        # Empty batch
        empty_batch = server.handle_message([])
        assert isinstance(empty_batch, dict)
        self.assertEqual(empty_batch["error"]["code"], INVALID_REQUEST)

        # Batch with request + notification
        batch_resp = server.handle_message(
            [
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 14, "method": "ping"},
            ]
        )
        self.assertEqual(batch_resp, [{"jsonrpc": "2.0", "id": 14, "result": {}}])
        self.assertTrue(server.client_initialized)


class TestMCPBuild(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve() / "project"
        self.project.mkdir()
        self.home = self.project.parent / "home"
        self.start_patch(patch.dict(os.environ, {"APPLOOP_HOME": str(self.home)}))
        self.engine = Engine(self.project)
        self.server = MCPServer(self.engine)
        self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.discover = self.start_patch(patch("apploop.build.discover", return_value=[
            {"path": "A.xcodeproj", "scheme": "App"},
            {"path": "B.xcodeproj", "scheme": "App"},
        ]))
        self.build = self.start_patch(patch("apploop.build.build"))

    def start_patch(self, fixture):
        self.addCleanup(fixture.stop)
        return fixture.start()

    def invoke(self, arguments):
        response = self.server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "apploop_build", "arguments": arguments},
        })
        return response["result"]

    def test_persists_selected_product_without_run_lock(self):
        listed = self.server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertIn("apploop_build", [tool["name"] for tool in listed["result"]["tools"]])

        def compile_app(project, path, scheme, derived, variant, cancelled):
            self.assertEqual((project, path, scheme, variant),
                             (self.project, "A.xcodeproj", "App", "buggy"))
            self.assertFalse(cancelled())
            app = derived / "App.app"
            app.mkdir()
            (app / "App").write_text("compiled")
            return {"ok": True, "app": str(app), "bundleId": "com.example.app",
                    "diagnostics": [], "exitCode": 0}

        self.build.side_effect = compile_app
        with patch.object(self.engine, "_locked", side_effect=AssertionError("run lock acquired")):
            response = self.invoke({"path": "A.xcodeproj", "scheme": "App", "variant": "buggy"})
        self.assertFalse(response["isError"])
        result = response["structuredContent"]
        app = Path(result["app"])
        self.assertTrue(app.is_relative_to(self.home / "builds"))
        self.assertEqual((app / "App").read_text(), "compiled")
        self.assertFalse(self.build.call_args.args[3].exists())

    def test_rejects_invalid_inputs_before_discovery(self):
        (self.project / "link.xcodeproj").symlink_to(self.home)
        for arguments, code in (
            ({"path": "../outside.xcodeproj"}, "INVALID_PATH"),
            ({"path": str(self.home)}, "INVALID_PATH"),
            ({"path": "link.xcodeproj"}, "INVALID_PATH"),
            ({"path": []}, "INVALID_ARGUMENTS"),
            ({"scheme": False}, "INVALID_ARGUMENTS"),
            ({"variant": "release"}, "INVALID_ARGUMENTS"),
            ({"project": str(self.home)}, "INVALID_ARGUMENTS"),
        ):
            with self.subTest(arguments=arguments):
                response = self.invoke(arguments)
                self.assertTrue(response["isError"])
                self.assertEqual(response["structuredContent"]["error"]["code"], code)
        self.discover.assert_not_called()
        self.build.assert_not_called()

    def test_reports_discovery_and_compile_errors(self):
        response = self.invoke({})
        self.assertTrue(response["isError"])
        self.assertEqual(response["structuredContent"]["error"]["code"], "AMBIGUOUS_PROJECT")
        self.build.assert_not_called()

        alias = self.project.parent / "project-alias"
        alias.symlink_to(self.project, target_is_directory=True)
        self.build.return_value = {
            "ok": False, "app": "unused.app", "bundleId": None, "exitCode": 65,
            "processExitCode": 65,
            "diagnostics": [{"file": str(alias / "Sources" / "App.swift"), "line": 305,
                             "message": "token=secret-value"}],
        }
        response = self.invoke({"path": "A.xcodeproj"})
        self.assertTrue(response["isError"])
        self.assertEqual(response["structuredContent"]["error"]["code"], "BUILD_FAILED")
        self.assertEqual(response["structuredContent"]["exitCode"], 4)
        self.assertEqual(response["structuredContent"]["processExitCode"], 65)
        self.assertEqual(response["structuredContent"]["diagnostics"], [
            {"file": "Sources/App.swift", "line": 305, "message": "token=[REDACTED]"},
        ])
        self.assertIsNone(response["structuredContent"]["app"])
        self.assertNotIn("secret-value", json.dumps(response))
        self.assertNotIn(str(self.project), json.dumps(response))
        self.assertEqual(self.build.call_args.args[4], "fixed")

    def test_preserves_configuration_and_environment_status(self):
        for status in (2, 3):
            with self.subTest(status=status):
                self.build.return_value = {"ok": False, "app": None, "bundleId": None,
                                           "exitCode": status, "diagnostics": []}
                response = self.invoke({"path": "A.xcodeproj"})
                self.assertTrue(response["isError"])
                self.assertEqual(response["structuredContent"]["exitCode"], status)


class TestMCPReviewResources(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve() / "App"
        self.project.mkdir()
        env = patch.dict(os.environ, APPLOOP_HOME=str(self.project.parent / "home"))
        env.start()
        self.addCleanup(env.stop)
        self.engine = Engine(self.project)
        self.engine.root.mkdir(mode=0o700, parents=True)

    def card(self, *, platform="android", submit=True):
        image = b"\x89PNG\r\n\x1a\nprivate-pixels"
        frame_id = Store(self.engine.root).put_frame({
            "mimeType": "image/png", "unit": "px", "width": 100, "height": 100,
            "consistency": "verifiedWindow", "truncated": False, "capturedAt": 1,
            "device": {"platform": platform}, "build": {}, "context": {},
            "nodes": [{"index": 0, "class": "Button", "bounds": [0, 0, 100, 100],
                       "hidden": True, "label": "hidden-label", "identifier": "hidden-id"}],
        }, image)
        with patch("apploop.review_geometry.annotate", return_value=image):
            result = self.engine.call("apploop_review_create", {
                "frameId": frame_id, "requestId": uuid4().hex, "expected": "private-author-note",
                "selection": {"kind": "point", "points": [{"x": 0.5, "y": 0.5}]},
                "submit": submit,
            })
        self.assertTrue(result["ok"], result)
        return result["card"]

    def stdio(self, calls, *, profile="core", project=None, version="2025-06-18"):
        requests = [
            {"id": 1, "method": "initialize", "params": {
                "protocolVersion": version, "capabilities": {},
                "clientInfo": {"name": "resource-test", "version": "1.0"},
            }},
            {"method": "notifications/initialized"},
        ]
        requests.extend({"id": i, "method": method, "params": params}
                        for i, (method, params) in enumerate(calls, 2))
        wire = "".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests)
        exe = Path(__file__).resolve().parents[1] / "bin" / "apploop"
        child = subprocess.run([exe, "--project", project or self.project, "mcp", "serve",
                                "--profile", profile], input=wire, text=True, capture_output=True,
                               timeout=10, check=True)
        replies = [json.loads(line) for line in child.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], list(range(1, len(calls) + 2)))
        return replies

    def test_stdio_discovery_and_read_across_negotiated_versions(self):
        android = self.card()
        ios = self.card(platform="ios")
        draft = self.card(submit=False)
        Store(self.engine.root).update(ios["cardId"], ios["revision"], {"state": "confirmed"})
        for profile, version, expected_cards in (
            ("core", "2025-06-18", [ios, android]),
            ("all", "2025-06-18", [ios, android]),
            ("ios", "2025-03-26", [ios]),
            ("android", "2024-11-05", [android]),
        ):
            with self.subTest(profile=profile):
                card = expected_cards[0]
                params = {"uri": card["ref"]}
                init, listing, templates, read, show, draft_read = self.stdio([
                    ("resources/list", {}), ("resources/templates/list", {}),
                    ("resources/read", params), ("tools/call", {"name": "apploop_review_show",
                                                               "arguments": {"cardId": card["cardId"]}}),
                    ("resources/read", {"uri": draft["ref"]}),
                ], version=version, profile=profile)
                self.assertEqual(init["result"]["protocolVersion"], version)
                self.assertEqual(init["result"]["capabilities"]["resources"],
                                 {"listChanged": False, "subscribe": False})
                self.assertEqual(listing["result"], {"resources": [{
                    "uri": item["ref"], "name": f"Review card #{item['number']}",
                    "description": f"Review phase: {'confirmed' if item is ios else 'pending'}",
                    "mimeType": "application/json",
                } for item in expected_cards]})
                self.assertEqual(templates["result"], {"resourceTemplates": []})
                contents, = read["result"]["contents"]
                self.assertEqual(set(contents), {"uri", "mimeType", "text"})
                self.assertEqual(contents["uri"], card["ref"])
                self.assertEqual(contents["mimeType"], "application/json")
                self.assertEqual(json.loads(contents["text"]),
                                 {"card": show["result"]["structuredContent"]["card"]})
                self.assertIn("private-author-note", contents["text"])
                for private in ("hidden-label", "hidden-id", "private-pixels", "iVBORw0KGgo"):
                    self.assertNotIn(private, contents["text"])
                self.assertEqual(draft_read["error"]["code"], RESOURCE_NOT_FOUND)

    def test_stdio_pagination_survives_new_cards_and_rejects_invalid_cursors(self):
        cards = [self.card() for _ in range(51)]
        _, page = self.stdio([("resources/list", {})])
        first = page["result"]
        self.assertEqual([row["uri"] for row in first["resources"]],
                         [card["ref"] for card in reversed(cards[1:])])
        cursor = first["nextCursor"]
        self.assertIsInstance(cursor, str)
        self.card()
        invalid_cursors = (1, None, "", "review:0", "review:01", "review:9007199254740992", "review:12\n")
        _, page, *errors = self.stdio(
            [("resources/list", {"cursor": cursor})]
            + [("resources/list", {"cursor": value}) for value in invalid_cursors]
        )
        self.assertEqual([row["uri"] for row in page["result"]["resources"]], [cards[0]["ref"]])
        self.assertNotIn("nextCursor", page["result"])
        self.assertTrue(all(reply["error"]["code"] == INVALID_PARAMS for reply in errors))

    def test_stdio_does_not_read_outside_resource_or_project_scope(self):
        card = self.card()
        uri = card["ref"]
        invalid_uris = (
            "file:///etc/passwd", "https://example.invalid/" + card["cardId"], str(self.project),
            uri + "/image", uri + "?download=1", uri + "#preview", uri + "\n",
            uri.replace("/review/", "/review/../review/"), uri.replace("review/", "review:80/"),
            uri.replace("review/", "review/%61"), "touchrig://review/" + "A" * 32,
            "touchrig://review/" + "a" * 31, "touchrig:///review/" + card["cardId"], 42, None,
        )
        _, *errors = self.stdio([("resources/read", {"uri": value}) for value in invalid_uris])
        self.assertTrue(all(reply["error"]["code"] == INVALID_PARAMS for reply in errors))

        other = self.project.parent / "Another"
        other.mkdir()
        for kwargs in ({"project": other}, {"profile": "ios"}):
            with self.subTest(**kwargs):
                _, listing, read = self.stdio([("resources/list", {}), ("resources/read", {"uri": uri})], **kwargs)
                self.assertEqual(listing["result"], {"resources": []})
                self.assertEqual(read["error"], {"code": RESOURCE_NOT_FOUND, "message": "Review resource not found"})

    def test_stdio_does_not_advertise_or_offer_resources_in_other_profiles(self):
        card = self.card()
        for profile in ("runner", "delivery"):
            with self.subTest(profile=profile):
                init, tools, *errors = self.stdio([
                    ("tools/list", {}), ("resources/list", {}),
                    ("resources/read", {"uri": card["ref"]}), ("resources/templates/list", {}),
                ], profile=profile)
                self.assertNotIn("resources", init["result"]["capabilities"])
                self.assertTrue(all("review_" not in tool["name"] for tool in tools["result"]["tools"]))
                self.assertTrue(all(reply["error"]["code"] == METHOD_NOT_FOUND for reply in errors))
        _, *errors = self.stdio([(method, {"uri": card["ref"]})
                                for method in ("resources/subscribe", "resources/write", "resources/delete")])
        self.assertTrue(all(reply["error"]["code"] == METHOD_NOT_FOUND for reply in errors))


if __name__ == "__main__":
    unittest.main()

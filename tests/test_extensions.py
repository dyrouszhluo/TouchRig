"""Contracts shared by the generated CLI, engine and MCP."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apploop import cli, catalog, extensions
from apploop.core import Engine
from apploop.mcp import MCPServer


class ExtensionContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        self.env = patch.dict(os.environ, {"APPLOOP_HOME": str(self.base / "state")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.engine = Engine(self.project)
        self.server = self.server_for(self.engine)

    @staticmethod
    def server_for(engine):
        server = MCPServer(engine)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2024-11-05",
                                          "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        return server

    def rpc(self, method, params, server=None):
        return (server or self.server).handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": method, "params": params})["result"]

    def call(self, name, args, server=None):
        return self.rpc("tools/call", {"name": "apploop_" + name, "arguments": args},
                        server)["structuredContent"]

    def cli(self, args, project=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--project", str(project or self.project), "--json", *args])
        return code, json.loads(out.getvalue())

    def test_registry_parity(self):
        names = [t["name"] for t in catalog.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(extensions.TOOLS)
        listed = self.rpc("tools/list", {})["tools"]
        self.assertEqual(listed, catalog.TOOLS)
        self.assertEqual(self.engine.call("apploop_describe", {})["tools"], listed)
        for tool in extensions.TOOLS:
            self.assertIn(tool, listed)
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
        self.assertNotIn("apploop_delivery_approve", names)

    def test_generated_cli_mapping(self):
        cases = [
            (["android", "tap", "--serial", "emulator-5554", "--resource-id", "id/button"],
             "android_tap", {"serial": "emulator-5554", "resourceId": "id/button"}),
            (["conditions", "scan", "--path", "Sources"], "conditions_scan", {"path": "Sources"}),
            (["pool", "acquire", "--resources", '["a","b"]', "--job-id", "job", "--ttl", "5"],
             "pool_acquire", {"resources": ["a", "b"], "jobId": "job", "ttl": 5}),
            (["physical", "stop", "--device", "abc", "--pid", "42", "--no-allow-device"],
             "physical_stop", {"device": "abc", "pid": 42, "allowDevice": False}),
            (["journey", "run", "--name", "login", "--request-id", "req", "--ios", '{"sessionId":"abc"}',
              "--bundled"], "journey_run", {"name": "login", "requestId": "req",
                                            "ios": {"sessionId": "abc"}, "bundled": True}),
            (["runner", "status", "--job-id", "abc"], "runner_status", {"jobId": "abc"}),
            (["delivery", "execute", "--delivery-id", "abc", "--stage", "sign"],
             "delivery_execute", {"deliveryId": "abc", "stage": "sign"}),
        ]
        class Recorder:
            def call(self, name, args):
                return {"name": name, "args": args}

        for argv, name, args in cases:
            with self.subTest(name=name):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = cli.main(["--json", *argv], engine_factory=lambda _: Recorder())
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out.getvalue()),
                                 {"name": "apploop_" + name, "args": args})

    def test_invalid_arguments(self):
        cases = [
            ("pool_list", {"includeExpired": "false"}),
            ("pool_acquire", {"resources": "a", "jobId": "job"}),
            ("pool_acquire", {"resources": [], "jobId": "job"}),
            ("pool_acquire", {"resources": [1], "jobId": "job"}),
            ("pool_acquire", {"resources": ["a"], "jobId": "job", "ttl": 0}),
            ("pool_acquire", {"resources": ["a"], "jobId": "job", "ttl": 86401}),
            ("pool_acquire", {"resources": ["a"], "jobId": "job", "ttl": True}),
            ("pool_list", {"unexpected": 1}),
            ("journey_run", {"name": "login", "requestId": "req", "ios": {"extra": True}}),
            ("physical_stop", {"device": "abc", "pid": 0, "allowDevice": True}),
        ]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                direct = self.engine.call("apploop_" + name, args)
                self.assertEqual(direct["error"]["code"], "INVALID_ARGUMENTS")
                self.assertEqual(self.call(name, args), direct)
        code, payload = self.cli(["pool", "list", "--include-expired", "--resources", '[1]'])
        self.assertNotEqual(code, 0)
        self.assertEqual(payload["error"]["code"], "INVALID_ARGUMENTS")

    def test_approval_is_local_and_errors_are_redacted(self):
        self.assertTrue(cli._build_parser().parse_args(
            ["delivery", "approve", "--delivery-id", "abc", "--stage", "sign", "--digest", "abc"]).approval)
        self.assertEqual(self.call("delivery_approve", {})["error"]["code"], "UNKNOWN_TOOL")
        with patch.object(extensions.conditions, "handle", side_effect=RuntimeError("/private/secret/path")):
            payload = self.call("conditions_scan", {})
        self.assertEqual(payload["error"]["code"], "PROVIDER_ERROR")
        self.assertNotIn("/private/secret/path", json.dumps(payload))

    def test_pool_round_trip_and_project_isolation(self):
        other = self.base / "other"
        other.mkdir()
        other_server = self.server_for(Engine(other))
        code, lease = self.cli(["pool", "acquire", "--resources", '["device-a"]', "--job-id", "job"])
        self.assertEqual(code, 0)
        credentials = {key: lease[key] for key in ("leaseId", "leaseToken")}
        self.assertEqual(len(self.call("pool_list", {})["leases"]), 1)
        self.assertEqual(self.call("pool_list", {}, other_server)["leases"], [])
        heartbeat = self.call("pool_heartbeat", credentials)
        self.assertTrue(heartbeat["ok"])
        code, released = self.cli(["pool", "release", "--lease-id", credentials["leaseId"],
                                   "--lease-token=" + credentials["leaseToken"]])
        self.assertEqual(code, 0)
        self.assertTrue(released["ok"])
        self.assertEqual(self.call("pool_list", {})["leases"], [])
        second = self.call("pool_acquire", {"resources": ["device-a"], "jobId": "other"}, other_server)
        self.assertTrue(second["ok"])
        self.assertEqual(self.call("pool_list", {})["leases"], [])
        self.assertTrue(self.call("pool_release", {k: second[k] for k in credentials}, other_server)["ok"])


if __name__ == "__main__":
    unittest.main()

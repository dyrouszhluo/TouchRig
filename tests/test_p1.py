import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from apploop.endpoint import Endpoint
from apploop.release_probe import verify
from apploop import smoke


class EndpointTests(unittest.TestCase):
    def test_real_refusal_then_restore(self):
        with Endpoint() as endpoint:
            port = endpoint.port

            def request(deadline, action):
                self.assertEqual(action, "probeEndpoint")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        state = "connected"
                except ConnectionRefusedError:
                    state = "refused"
                return {"ok": True, "observation": state}

            client = Mock()
            client.request.side_effect = request
            self.assertTrue(endpoint.transition(client, False))
            self.assertEqual(endpoint.observations, ["connected", "refused"])
            self.assertTrue(endpoint.transition(client, True))
            self.assertEqual(endpoint.observations, ["refused", "connected"])
            self.assertEqual(endpoint.port, port)
            self.assertEqual(client.request.call_count, 4)
        self.assertIsNone(endpoint.server)

    def test_missing_observation_does_not_prove_outage(self):
        with Endpoint() as endpoint:
            client = Mock()
            client.request.return_value = {"ok": 1, "observation": "connected"}
            self.assertFalse(endpoint.transition(client, False))
            self.assertEqual(endpoint.observations, ["unknown"])
            client.request.return_value = None
            self.assertFalse(endpoint.transition(client, False))
            self.assertTrue(endpoint.online)
            client.request.side_effect = [{"ok": True, "observation": "connected"},
                                          {"ok": True, "observation": "unknown"}]
            self.assertFalse(endpoint.transition(client, False))

    def test_reject_unsupported_action_combinations(self):
        import json
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            (root / "A.xcodeproj").mkdir()
            folder = root / ".apploop/smoke"
            folder.mkdir(parents=True)
            off = {"testEndpoint": "offline"}
            on = {"testEndpoint": "online"}
            swipe = {"swipe": {"target": "list", "direction": "up"}}
            for steps in ([on, off], [off], [off, swipe, on], [swipe, {"coldRestart": True}]):
                (folder / "network.json").write_text(json.dumps({
                    "version": 1, "app": {"path": "A.xcodeproj", "scheme": "A"}, "steps": steps}))
                with self.assertRaises(ValueError):
                    smoke._scenario(root, "network")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.request = {"requestId": "r", "kind": "release", "check": "startup",
                        "settings": {"project": "A.xcodeproj", "scheme": "A", "visible": "ready"},
                        "review": {"bundleId": "dev.example", "platform": "ios", "buildConfiguration": {
                            "configuration": "Release", "xcodeProject": "A.xcodeproj", "scheme": "A"}}}

    def test_reject_other_scheme_before_execution(self):
        self.request["settings"]["scheme"] = "B"
        with self.assertRaises(ValueError):
            verify(Path.cwd(), self.request)

    def test_release_requires_healthy_ui_and_cleanup(self):
        with patch("apploop.release_probe._build", return_value=(Path("A.app"), {
                "DTSDKBuild": "sdk", "DTXcodeBuild": "ide"})), patch(
                "apploop.release_probe.tree_digest", return_value="a" * 64), patch(
                "apploop.release_probe.Device") as device, patch("apploop.release_probe._observe") as obs:
            sim = device.return_value.__enter__.return_value
            sim.runtime_id, sim.runtime_build, sim.device_type_id = "ios", "1", "phone"
            for result, cleanup in [(None, "complete"), ("APP_CRASHED", "complete"), (None, "failed")]:
                obs.return_value = result
                sim.cleanup = cleanup
                report = verify(Path.cwd(), self.request)
                passed = not result and cleanup == "complete"
                self.assertEqual(report["outcome"], "passed" if passed else "failed")
                self.assertEqual(report["checks"][0]["passed"], passed)
                self.assertFalse(report["debugBridge"])

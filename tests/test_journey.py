from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apploop import journey
from apploop.extension_api import Fault


class RuntimeTarget:
    def __init__(self, platform):
        self.platform = platform
        self.calls = []
        self.snapshot = {}
        self.mutate = lambda request, snapshot: snapshot

    def _event(self, name, fields, level="info"):
        logs = self.snapshot["logs"]
        logs.append({"sequence": len(logs) + 1, "event": name, "fields": fields, "level": level})

    def __call__(self, request):
        self.calls.append(deepcopy(request))
        operation = request["operation"]
        params = request["params"]
        login_event = "login.changed" if self.platform == "ios" else "auth.changed"
        profile_event = "profile.fetched" if self.platform == "ios" else "profile.fetch"
        if operation == "reset":
            self.snapshot = {
                "login": {"status": "signed-out", "alias": None},
                "route": "home",
                "storage": {"profileResult": "idle"},
                "network": {"profile": {"outcome": None, "hits": 0, "misses": 0}},
                "logs": [], "actions": [],
            }
        elif operation == "mock":
            self.snapshot["network"]["profile"]["outcome"] = (
                None if params["outcome"] == "clear" else params["outcome"])
        elif operation == "perform":
            action = params["name"]
            if action in ("login", "switch-account"):
                self.snapshot["login"] = {"status": "signed-in", "alias": params["args"]["alias"]}
                self.snapshot["storage"]["profileResult"] = "idle"
                self._event(login_event, self.snapshot["login"])
                if self.platform == "ios":
                    self.snapshot["route"] = "profile"
            elif action == "route":
                self.snapshot["route"] = params["args"]["route"]
                self._event("route.changed", {"route": self.snapshot["route"]})
            elif action == "fetch-profile":
                endpoint = self.snapshot["network"]["profile"]
                if endpoint["outcome"] is None:
                    result, level = "mock-miss", "warning"
                    endpoint["misses"] += 1
                else:
                    result = endpoint["outcome"]
                    level = "info" if result == "success" else "warning"
                    endpoint["hits"] += 1
                self.snapshot["storage"]["profileResult"] = result
                self._event(profile_event, {"result": result}, level)
            elif action == "expire":
                self.snapshot["login"]["status"] = "expired"
                self.snapshot["route"] = "home"
                self.snapshot["storage"]["profileResult"] = "idle"
                self._event(login_event, {"status": "expired"})
            elif action == "logout":
                self.snapshot["login"] = {"status": "signed-out", "alias": None}
                self.snapshot["storage"]["profileResult"] = "idle"
                self._event(login_event, {"status": "signed-out"})
            else:
                raise AssertionError(f"Unsupported fake action {action}")
        return self.mutate(request, deepcopy(self.snapshot))


class JourneyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        self.home = self.project / "private"
        self.home.mkdir(mode=0o700)
        self.ios = RuntimeTarget("ios")
        self.android = RuntimeTarget("android")
        self.args = {
            "name": "runtime-login", "bundled": True, "requestId": "ci-first",
            "ios": {"sessionId": "a" * 32},
            "android": {"package": "dev.apploop.androidlab", "serial": "emulator-5554", "leaseId": "b" * 32},
        }

        def ios_call(project, name, args):
            self.assertEqual((self.project, "runtime"), (project, name))
            self.assertEqual(self.args["ios"]["sessionId"], args["sessionId"])
            return {"ok": True, "snapshot": self.ios(args)}

        def android_call(name, args, project, home):
            self.assertEqual(("android_runtime", self.project, self.home), (name, project, home))
            for key, value in self.args["android"].items():
                self.assertEqual(value, args[key])
            return {"snapshot": self.android(args)}

        from apploop import sessions
        for destination, implementation in [(sessions, ios_call), (journey.android_sdk, android_call)]:
            patcher = patch.object(destination, "call" if destination is sessions else "handle",
                                   side_effect=implementation)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_journey(self, **args):
        return journey.handle("journey_run", {**self.args, **args}, self.project, self.home)

    def project_journey(self, data, name="my-journey"):
        directory = self.project / "apploop" / "journeys"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_same_business_flow_on_both_targets_and_historical_replay(self):
        result = self.run_journey()
        self.assertTrue(result["ok"], result)
        ios, android = result["targets"]
        self.assertEqual([row["step"] for row in ios["steps"]], [row["step"] for row in android["steps"]])
        self.assertEqual(9, len(ios["steps"]))
        self.assertEqual({"status": "passed"}, android["cleanup"])
        self.assertEqual("reset", self.android.calls[-1]["operation"])
        self.assertEqual("reset", self.ios.calls[0]["operation"])
        ids = [call["requestId"] for call in self.ios.calls + self.android.calls]
        self.assertEqual(22, len(set(ids)))
        self.assertTrue(all(len(value) == 32 for value in ids))
        self.assertNotIn("demo-a", json.dumps(result))
        self.assertNotIn("emulator-5554", json.dumps(result))
        self.assertEqual({**result, "replayed": True}, self.run_journey())
        self.assertEqual(11, len(self.ios.calls))
        with self.assertRaisesRegex(Fault, "different journey inputs"):
            self.run_journey(android={**self.args["android"], "serial": "emulator-5556"})
        self.assertEqual(11, len(self.android.calls))

    def test_single_android_target_with_explicit_consent(self):
        del self.args["ios"]
        self.args["android"].pop("leaseId")
        self.args["android"]["allowDevice"] = True
        result = self.run_journey()
        self.assertTrue(result["ok"])
        self.assertEqual(["android"], [target["platform"] for target in result["targets"]])
        self.assertEqual([], self.ios.calls)

    def test_first_failure_is_reported_and_the_other_target_finishes(self):
        def wrong_route(request, snapshot):
            if request["params"].get("name") == "route":
                snapshot["route"] = "settings"
            return snapshot

        self.ios.mutate = wrong_route
        result = self.run_journey()
        ios, android = result["targets"]
        self.assertEqual(1, result["exitCode"])
        self.assertFalse(result["ok"])
        self.assertEqual("open-profile", ios["failure"]["step"])
        self.assertIn({"field": "route", "passed": False}, ios["steps"][-1]["checks"])
        self.assertEqual("passed", ios["cleanup"]["status"])
        self.assertEqual(0, android["exitCode"])

    def test_missing_device_and_malformed_evidence_do_not_pass(self):
        def absent(*args):
            raise Fault("ANDROID_DEVICE_UNAVAILABLE", "Private test error", 3)

        def missing_storage(request, snapshot):
            if request["operation"] == "inspect":
                snapshot["storage"] = {}
            return snapshot

        self.ios.mutate = missing_storage
        with patch.object(journey.android_sdk, "handle", side_effect=absent):
            result = self.run_journey()
        ios, android = result["targets"]
        self.assertEqual("baseline", ios["failure"]["step"])
        self.assertIn({"field": "storage.profileResult", "passed": False}, ios["steps"][0]["checks"])
        self.assertEqual("ANDROID_DEVICE_UNAVAILABLE", android["failure"]["code"])
        self.assertEqual("setup", android["failure"]["stage"])
        self.assertEqual("not-started", android["cleanup"]["status"])
        self.assertNotIn("Private test error", json.dumps(result))

        self.ios.mutate = lambda request, snapshot: None
        del self.args["android"]
        result = self.run_journey(requestId="invalid-snapshot")
        self.assertEqual("INVALID_SNAPSHOT", result["targets"][0]["failure"]["code"])

    def test_reused_log_and_cleanup_failure(self):
        def stale_event(request, snapshot):
            if request["params"].get("name") == "route":
                snapshot["logs"] = snapshot["logs"][:-1]
            if request["operation"] == "reset" and len(self.ios.calls) > 1:
                return None
            return snapshot

        self.ios.mutate = stale_event
        del self.args["android"]
        result = self.run_journey()
        target = result["targets"][0]
        self.assertEqual("open-profile", target["failure"]["step"])
        self.assertEqual("failed", target["cleanup"]["status"])
        self.assertIn({"field": "events[1]", "passed": False}, target["steps"][-1]["checks"])

    def test_recovery_detects_cached_data_crossing_accounts_and_resets_both_targets(self):
        def retain_previous_profile(request, snapshot):
            if request["params"].get("name") == "switch-account":
                snapshot["storage"]["profileResult"] = "success"
            return snapshot

        self.android.mutate = retain_previous_profile
        report = self.run_journey(name="runtime-recovery")
        self.assertFalse(report["ok"])
        ios, android = report["targets"]
        self.assertEqual(0, ios["exitCode"])
        self.assertEqual("isolate-new-account", android["failure"]["step"])
        self.assertIn({"field": "storage.profileResult", "passed": False}, android["steps"][-1]["checks"])
        self.assertTrue(all(t["cleanup"]["status"] == "passed" for t in (ios, android)))

    def test_project_journey_uses_fresh_events_and_rejects_changed_contents(self):
        steps = [
            {"id": "login", "operation": "perform", "params": {"name": "login", "args": {"alias": "demo-a"}},
             "expect": {"events": [{"name": "login.changed"}]}},
            {"id": "inspect", "operation": "inspect", "expect": {"events": [{"name": "login.changed"}]}},
        ]
        self.project_journey({"version": 1, "steps": steps})
        del self.args["android"]
        listing = journey.handle("journey_list", {}, self.project, self.home)
        self.assertEqual([{"name": "my-journey", "bundled": False},
                          {"name": "runtime-login", "bundled": True},
                          {"name": "runtime-recovery", "bundled": True}], listing["journeys"])
        result = self.run_journey(name="my-journey", bundled=False)
        self.assertEqual("inspect", result["targets"][0]["failure"]["step"])
        steps[1]["expect"] = {"login": {"status": "signed-in"}}
        self.project_journey({"version": 1, "steps": steps})
        with self.assertRaisesRegex(Fault, "different journey inputs"):
            self.run_journey(name="my-journey", bundled=False)
        result = self.run_journey(name="my-journey", bundled=False, requestId="ci-other")
        self.assertTrue(result["ok"])

    def test_schema_and_path_errors_happen_before_touching_targets(self):
        good_step = {"id": "one", "operation": "inspect", "expect": {"route": "home"}}
        for steps in ([], [good_step] * 33, [good_step] * 2,
                      [{**good_step, "operation": "shell"}],
                      [{**good_step, "expect": {"network": {"profile": {"hits": True}}}}],
                      [{**good_step, "expect": {"events": [{"name": {"ios": "route.changed"}}]}}],
                      [{**good_step, "params": {"password": "secret"}}],
                      [{**good_step, "expect": {"storage": {"alias": "person@example.com"}}}]):
            with self.subTest(steps=steps[:1]):
                self.project_journey({"version": 1, "steps": steps})
                with self.assertRaisesRegex(Fault, "Invalid journey"):
                    self.run_journey(name="my-journey", bundled=False)
        path = self.project_journey({"version": 1, "steps": [good_step]})
        path.write_text('{"version":1,"version":1,"steps":[]}', encoding="utf-8")
        with self.assertRaisesRegex(Fault, "unique keys"):
            self.run_journey(name="my-journey", bundled=False)
        path.unlink()
        path.symlink_to(journey._SOURCE.joinpath(*journey._BUNDLED_PARTS, "runtime-login.json"))
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.run_journey(name="my-journey", bundled=False)
        with self.assertRaisesRegex(Fault, "Invalid journey name"):
            self.run_journey(name="../runtime-login", bundled=False)
        with self.assertRaisesRegex(Fault, "lease or set allowDevice"):
            self.run_journey(android={"package": "dev.apploop.androidlab", "serial": "emulator-5554"})
        self.assertEqual([], self.ios.calls)
        self.assertEqual([], self.android.calls)


if __name__ == "__main__":
    unittest.main()

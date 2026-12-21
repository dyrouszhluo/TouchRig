import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apploop import acceptance, smoke


class SmokeAcceptanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / "project"
        self.work = self.root / "work"
        self.config_file = self.project / ".apploop" / "smoke" / "lesson-retry.json"
        self.config_file.parent.mkdir(parents=True)
        self.work.mkdir()
        (self.project / "Demo.xcodeproj").mkdir()
        self.config = {
            "version": 1,
            "app": {"path": "Demo.xcodeproj", "scheme": "Demo"},
            "steps": [{"tap": "lesson-retry"}, {"expect": {"visible": "reading-food"}}],
        }
        self.write_config()

    def write_config(self, **formatting):
        self.config_file.write_text(json.dumps(self.config, **formatting), encoding="utf-8")

    def run_smoke(self):
        return smoke.execute(self.project, "lesson-retry", "fixed", self.work,
                             lambda: False, lambda _: None)

    def test_native_compiler_exit_preserves_safe_location_and_does_not_become_worker_error(self):
        diagnostics = [{"file": str(self.project / "Classroom.swift"), "line": 247,
                        "message": "private compiler detail"}]
        for native in (65, 1, 2, 3, -9):
            built = {"ok": False, "exitCode": native, "processExitCode": native, "diagnostics": diagnostics}
            with self.subTest(native=native), patch.object(smoke.build, "build", return_value=built):
                result = self.run_smoke()
                self.assertEqual((result["outcome"], result["exitCode"]), ("error", 4))
                self.assertEqual(result["processExitCode"], native)
                self.assertEqual(result["failure"]["code"], "build_failed")
                self.assertEqual(result["cleanup"], "complete")
                self.assertEqual(result["buildLocations"], [{"file": "Classroom.swift", "line": 247}])
                self.assertNotIn("private compiler detail", json.dumps(result))
                self.assertNotIn(str(self.project), json.dumps(result))
        for code in (2, 3):
            self.assertEqual(smoke.build.failure_exit_code({"exitCode": code}), code)

    def test_scope_and_semantic_changes(self):
        with patch.object(smoke.build, "build", return_value={"ok": False, "exitCode": 4}):
            original = self.run_smoke()["acceptance"]
            self.assertEqual(original["expectedAssertions"], 3)
            self.assertRegex(original["specDigest"], r"^[0-9a-f]{64}$")
            self.assertNotIn("reading-food", json.dumps(original))
            self.assertNotIn(str(self.root), json.dumps(original))

            # Whitespace, explicit defaults, and redundant separators preserve behavior.
            self.config["driver"] = "auto"
            self.config["allowScreenshot"] = False
            self.config["app"]["path"] = "./Demo.xcodeproj"
            self.write_config(sort_keys=True, indent=4)
            self.assertEqual(self.run_smoke()["acceptance"], original)

            self.config["steps"][1]["expect"]["visible"] = "question"
            self.write_config()
            self.assertNotEqual(self.run_smoke()["acceptance"]["specDigest"], original["specDigest"])
            self.config["steps"][1]["expect"]["visible"] = "reading-food"
            self.config["steps"].reverse()
            self.write_config()
            self.assertNotEqual(self.run_smoke()["acceptance"]["specDigest"], original["specDigest"])
            self.config["steps"].reverse()

            self.config["app"]["scheme"] = "Other"
            self.write_config()
            self.assertNotEqual(self.run_smoke()["acceptance"]["specDigest"], original["specDigest"])
            self.config["app"]["scheme"] = "Demo"
            self.config["driver"] = "xcuitest"
            self.write_config()
            self.assertNotEqual(self.run_smoke()["acceptance"]["specDigest"], original["specDigest"])

    def test_duplicate_keys_cannot_produce_commitment(self):
        raw = self.config_file.read_text(encoding="utf-8")
        self.config_file.write_text(raw.replace('"version": 1', '"version": 1, "version": 1'),
                                    encoding="utf-8")
        with patch.object(smoke.build, "build") as build:
            report = self.run_smoke()
        self.assertEqual(report["failure"]["code"], "smoke_config")
        self.assertNotIn("acceptance", report)
        build.assert_not_called()

    def test_live_step_records_the_driver_after_mid_run_fallback(self):
        app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True)
        built = {"ok": True, "app": str(app), "bundleId": "dev.apploop.demo"}
        retry = {"ok": True, "ready": True, "visible": ["lesson-retry"]}
        reading = {"ok": True, "ready": True, "visible": ["reading-food"]}
        with patch.object(smoke.build, "build", return_value=built), \
                patch.object(smoke, "_build_bridge"), \
                patch.object(smoke.device, "Device") as device, \
                patch.object(smoke, "XCUISession") as session, \
                patch.object(smoke.UI, "request", side_effect=[retry, retry, retry, None]), \
                patch.object(smoke, "TIMEOUT", 0.1), patch.object(smoke, "POLL_INTERVAL", 0.11):
            device.return_value.cleanup = "complete"
            device.return_value.launch.return_value = os.getpid()
            session.return_value.__enter__.return_value.request.return_value = reading
            report = self.run_smoke()
        self.assertEqual(report["outcome"], "passed")
        self.assertTrue(acceptance.valid_evidence(report))
        assertions = report["assertions"]
        self.assertEqual([row["name"] for row in assertions],
                         ["foreground UI", "step 1 tap", "step 2 visible"])
        self.assertEqual([row["step"] for row in assertions], [0, 1, 2])
        self.assertEqual([row["driver"] for row in assertions], ["in-process", "in-process", "xcuitest"])
        self.assertEqual(len({row["assertionId"] for row in assertions}), len(assertions))
        self.assertNotIn("reading-food", json.dumps(report))
        self.assertFalse(acceptance.valid_evidence({**report, "assertions": assertions[:-1]}))
        prefix = [assertions[0], {**assertions[1], "passed": False}]
        self.assertTrue(acceptance.valid_evidence({**report, "outcome": "failed", "assertions": prefix}))
        self.assertFalse(acceptance.valid_evidence({
            **report, "assertions": [{**assertions[0], "driver": "other"}, *assertions[1:]],
        }))

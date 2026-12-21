import json
import os
from pathlib import Path
import plistlib
import shutil
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from apploop import provenance, review_proof, runner, smoke
from apploop.core import Engine, _atomic_json
from apploop.extension_api import Fault


class ReviewProofTests(unittest.TestCase):
    name = "lesson-case"
    target = {"path": "Lesson.xcodeproj", "scheme": "Lesson"}
    bundle = "dev.apploop.lesson"
    runtime = "com.apple.CoreSimulator.SimRuntime.iOS-26-2"
    device_type = "com.apple.CoreSimulator.SimDeviceType.iPhone-17"
    baseline_id = "a" * 32
    current_id = "b" * 32
    session_id = "c" * 32

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        home = patch.dict(os.environ, {"APPLOOP_HOME": str(self.root / "state")})
        home.start()
        self.addCleanup(home.stop)
        self.project = self.root / "checkout"
        self.config = self.project / ".apploop" / "smoke" / (self.name + ".json")
        self.config.parent.mkdir(parents=True)
        (self.project / self.target["path"]).mkdir()
        self.source = self.project / "Main.swift"
        self.source.write_text("let visible = false\n")
        self.configure("private-accessibility-id")
        self.engine = Engine(self.project)

    def configure(self, identifier):
        self.config.write_text(json.dumps({"version": 1, "app": self.target, "driver": "xcuitest",
                                           "steps": [{"expect": {"visible": identifier}},
                                                     {"tap": "private-button"}]}))

    def _simulator(self):
        return SimpleNamespace(runtime_id=self.runtime, runtime_build="23C11",
                               device_type_id=self.device_type)

    def _product(self, path, nonce):
        path.mkdir(parents=True)
        (path / "Lesson").write_text(self.source.read_text() + nonce)
        (path / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": self.bundle, "DTXcodeBuild": "17C10", "DTSDKBuild": "23C11",
        }))

    def capture(self, engine=None):
        engine = engine or self.engine
        product = self.root / "live" / "Lesson.app"
        if not product.exists():
            self._product(product, "different build timestamp")
        source = provenance.tree_digest(engine.project, source=True, cancelled=lambda: False)
        measured = provenance.measure(engine.project, product, self._simulator(), source, "fixed", lambda: False)
        capture = time.time_ns() // 1_000_000
        session = engine.root / "sessions" / self.session_id
        session.mkdir(parents=True, exist_ok=True)
        _atomic_json(session / "state.json", {"session": {
            "id": self.session_id, "app": self.target, "demo": False, "model": "iphone", "bundleId": self.bundle,
            "createdAt": capture / 1000 - 1, "expiresAt": capture / 1000 + 60, "provenance": measured,
        }})
        return {"cardId": "card-1", "createdAt": capture, "frame": {"capturedAt": capture},
                "scenario": review_proof.describe(engine.project, self.name), "build": measured,
                "captureSourceDigest": source,
                "device": {"platform": "ios", "model": "iphone", "bundleId": self.bundle,
                           "sessionId": self.session_id, "app": dict(self.target)}}

    def record(self, run_id, *, passed, parent=None):
        work = self.engine.root / run_id / "work"
        app = work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Lesson.app"
        self._product(app, run_id)
        params = {"scenario": self.name, "requestId": "request-" + run_id, "variant": "fixed", "fresh": True}
        if parent:
            params["parentRun"] = parent
        built = {"ok": True, "app": str(app), "bundleId": self.bundle}
        visible = ["private-button", "private-accessibility-id"] if passed else ["private-button"]
        with patch.object(smoke.build, "build", return_value=built), \
                patch.object(smoke.device, "Device") as device, patch.object(smoke, "XCUISession") as xcui, \
                patch.object(smoke, "TIMEOUT", 0.01), patch.object(smoke, "POLL_INTERVAL", 0.001):
            simulator = device.return_value
            simulator.cleanup = "complete"
            simulator.launch.return_value = os.getpid()
            for key, value in vars(self._simulator()).items():
                setattr(simulator, key, value)
            xcui.return_value.__enter__.return_value.request.return_value = {
                "ok": True, "ready": True, "visible": visible,
            }
            report = runner.execute(self.project, self.name, "fixed", work, lambda: False, lambda _: None)
        self.assertEqual(report["outcome"], "passed" if passed else "failed")
        stored = {"runId": run_id, "params": params, "cancelRequests": []}
        if parent:
            stored["parentCompleteAtSubmit"] = True
        self.engine._finish(stored, report)
        return stored["report"]

    def bind(self, card):
        receipt = review_proof.bind(self.project, card, self.baseline_id)
        self.assertTrue(receipt["eligible"], receipt)
        card["baseline"] = receipt
        return card

    def passing_pair(self, *, failure_before_capture=False):
        if failure_before_capture:
            self.record(self.baseline_id, passed=False)
        card = self.capture()
        if not failure_before_capture:
            self.record(self.baseline_id, passed=False)
        self.bind(card)
        self.source.write_text("let visible = true\n")
        time.sleep(0.002)
        self.record(self.current_id, passed=True, parent=self.baseline_id)
        return card

    def test_eligible_reproduction_of_original_source_then_fresh_linked_pass(self):
        card = self.passing_pair()
        baseline = self.engine._load(self.baseline_id)["report"]
        self.assertGreaterEqual(baseline["startedAt"], card["frame"]["capturedAt"])
        self.assertNotEqual(card["build"]["appDigest"], baseline["provenance"]["appDigest"])
        result = review_proof.check(self.project, card, self.current_id)
        self.assertEqual(result, {"eligible": True, "reason": "REGRESSION_CLEARED", "runId": self.current_id,
                                 "baselineRunId": self.baseline_id, "step": 1,
                                 "specDigest": card["scenario"]["specDigest"],
                                 "assertionId": card["baseline"]["assertionId"]})
        self.assertNotIn("private-", json.dumps(card))

    def test_failure_can_precede_capture_and_later_checkout_change_invalidates_pass(self):
        card = self.passing_pair(failure_before_capture=True)
        self.assertTrue(review_proof.check(self.project, card, self.current_id)["eligible"])
        self.source.write_text("let visible = false // later change\n")
        self.assertEqual(review_proof.check(self.project, card, self.current_id)["reason"], "STALE_SOURCE")

    def test_scenario_retarget_and_sibling_project_run_are_rejected(self):
        card = self.passing_pair()
        self.configure("different-identifier")
        self.assertEqual(review_proof.check(self.project, card, self.current_id)["reason"], "SCENARIO_CHANGED")
        self.configure("private-accessibility-id")
        sibling = self.root / "sibling"
        shutil.copytree(self.project, sibling)
        sibling_card = self.capture(Engine(sibling))
        result = review_proof.bind(sibling, sibling_card, self.baseline_id)
        self.assertEqual(result["reason"], "RUN_NOT_FOUND")

    def test_sham_pass_cannot_supply_its_own_comparison_or_assertions(self):
        card = self.passing_pair()
        stored = self.engine._load(self.current_id)
        self.assertTrue(stored["report"]["fixCheck"]["regressionCleared"])
        stored["report"]["assertions"].pop()
        self.engine._save(stored)
        result = review_proof.check(self.project, card, self.current_id)
        self.assertEqual(result["reason"], "INCOMPLETE_EVIDENCE")
        self.assertFalse(result["eligible"])

    def test_same_size_artifact_corruption_fails_after_engine_fix_check(self):
        card = self.passing_pair()
        timeline = self.engine.root / self.current_id / "work" / "artifacts" / "timeline.jsonl"
        meta = timeline.stat()
        data = timeline.read_bytes()
        timeline.write_bytes(data.replace(b'"phase": "tap"', b'"phase": "TAP"'))
        os.utime(timeline, ns=(meta.st_atime_ns, meta.st_mtime_ns))
        self.assertEqual(len(data), timeline.stat().st_size)
        self.assertEqual(review_proof.check(self.project, card, self.current_id)["reason"], "INVALID_ARTIFACT")

    def test_checked_run_and_bound_failure_are_reread(self):
        card = self.passing_pair()
        stored = self.engine._load(self.baseline_id)
        stored["report"]["failure"]["message"] = "replacement text"
        self.engine._save(stored)
        self.assertEqual(review_proof.check(self.project, card, self.current_id)["reason"], "BASELINE_CHANGED")

    def test_pass_from_before_card_does_not_clear_it(self):
        card = self.passing_pair()
        current = self.engine._load(self.current_id)["report"]
        card["createdAt"] = current["finishedAt"]
        self.bind(card)
        self.assertEqual(review_proof.check(self.project, card, self.current_id)["reason"], "STALE_RUN")

    def test_recorded_session_must_match_target_and_bundle(self):
        card = self.capture()
        self.record(self.baseline_id, passed=False)
        card["device"]["bundleId"] = "dev.apploop.sibling"
        self.assertEqual(review_proof.bind(self.project, card, self.baseline_id)["reason"], "TARGET_CHANGED")
        card["device"]["app"]["scheme"] = "Sibling"
        self.assertEqual(review_proof.bind(self.project, card, self.baseline_id)["reason"], "TARGET_CHANGED")

    def test_source_already_changed_at_capture_cannot_anchor_a_regression(self):
        self.record(self.baseline_id, passed=False)
        card = self.capture()
        card["captureSourceDigest"] = "d" * 64
        result = review_proof.bind(self.project, card, self.baseline_id)
        self.assertEqual(result["reason"], "ORIGINAL_BUILD_MISMATCH")

    def test_only_valid_named_project_smoke_scenarios_can_be_described(self):
        for name in ("ios-smoke", "offline-check", "../other", "missing"):
            with self.subTest(name=name), self.assertRaises(Fault):
                review_proof.describe(self.project, name)
        self.config.write_text('{"version": 1, "version": 1}')
        with self.assertRaises(Fault) as caught:
            review_proof.describe(self.project, self.name)
        self.assertEqual(caught.exception.code, "INVALID_SCENARIO")


if __name__ == "__main__":
    unittest.main()

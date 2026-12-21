"""Offline tests for the administrator release adapter protocol."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile

from apploop import acceptance

ADAPTER_DIR = Path(__file__).resolve().parents[1] / "tools" / "delivery-adapters"
SPEC = importlib.util.spec_from_file_location("reference_delivery_adapter", ADAPTER_DIR / "adapter.py")
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)


class DistributionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = {"kind": "app-store-connect", "bundleId": "test.example.app", "destination": "team-app",
                       "appId": "12345", "betaGroupId": "group-1", "ledger": str(self.root),
                       "certificateSha256": "a" * 64}
        adapter.ledger(self.config, initialize=True).close()
        self.artifact = self.archive("release.ipa")
        self.manifest = self.root / "request.json"
        self.calls = []
        self.preflight = {"ready": True, "storeVersionId": "app-version-1"}
        self.confirmation = {"buildId": "build-1"}
        self.lost_ack = False
        self.dispatch = mock.patch.object(adapter, "store_worker", self.store_worker)
        self.dispatch.start()
        self.addCleanup(self.dispatch.stop)

    def archive(self, filename, bundle=None, version="1.0", build="12"):
        artifact = self.root / filename
        with zipfile.ZipFile(artifact, "w") as zip_file:
            zip_file.writestr("Payload/Test.app/Info.plist", plistlib.dumps({
                "CFBundleIdentifier": bundle or self.config["bundleId"],
                "CFBundleShortVersionString": version,
                "CFBundleVersion": build,
            }))
            zip_file.writestr("Payload/Test.app/data", filename)
        return artifact

    def request(self, stage, predecessor=None, artifact=None):
        digest = adapter.file_sha(artifact or self.artifact)
        # Independent encoding of the release engine's protocol key.
        mode, platform = "production", "ios"
        scope = [mode, platform, self.config["destination"], self.config["bundleId"], digest]
        request = {"mode": mode, "platform": platform, "sha256": digest,
                   "certificateSha256": self.config["certificateSha256"],
                   "destination": self.config["destination"], "bundleId": self.config["bundleId"],
                   "stage": stage, "key": adapter.sha(json.dumps(scope + [stage], separators=(",", ":")).encode()),
                   "prerequisite": digest}
        if predecessor:
            request["previousKey"] = predecessor["key"]
            request["prerequisite"] = adapter.sha(predecessor["receipt"].encode())
        self.manifest.write_text(json.dumps(request), encoding="utf-8")
        return request

    def store_worker(self, config, root, command, context, artifact=None):
        self.calls.append((command, context["request"]["stage"], artifact))
        if command == "preflight":
            return self.preflight
        if command == "submit":
            if self.lost_ack:
                raise subprocess.TimeoutExpired("fixture", 1)
            return {"acknowledged": True}
        return self.confirmation

    def run_stage(self, artifact=None):
        return adapter.distribute(self.config, self.root, self.manifest, artifact)

    def test_release_waits_for_exact_remote_build_group_and_public_version(self):
        self.request("upload")
        self.assertEqual(self.run_stage()["state"], "absent")
        self.confirmation = {}
        self.assertEqual(self.run_stage(self.artifact)["state"], "pending")
        self.confirmation = {"buildId": "build-1"}
        upload = self.run_stage()
        self.assertEqual(upload["state"], "succeeded")
        self.assertEqual(self.run_stage(self.artifact), upload)

        self.request("beta", upload)
        self.confirmation = {"buildId": "another-build", "groupId": "group-1"}
        self.assertEqual(self.run_stage(self.artifact)["state"], "pending")
        self.confirmation = {"buildId": "build-1", "groupId": "another-group"}
        self.assertEqual(self.run_stage()["state"], "pending")
        self.confirmation = {"buildId": "build-1", "groupId": "group-1"}
        beta = self.run_stage()
        self.assertEqual(beta["state"], "succeeded")

        request = self.request("publish", beta)
        with self.assertRaises(adapter.Rejected):
            self.run_stage(self.artifact)
        target = adapter.publish_target(self.config, self.manifest)["target"]
        self.assertEqual((target["version"], target["build"], target["buildId"], target["groupId"]),
                         ("1.0", "12", "build-1", "group-1"))
        evidence = {"sha256": "f" * 64, "expiresAt": int(time.time()) + 60, "target": target,
                    "storeVersionId": "app-version-1"}
        for changed in ({"storeVersionId": "other-version"}, {"expiresAt": 0},
                        {"target": {**target, "buildId": "old-build"}}):
            self.manifest.write_text(json.dumps({**request, "publishEvidence": {**evidence, **changed}}))
            with self.assertRaises(adapter.Rejected):
                self.run_stage(self.artifact)
        self.manifest.write_text(json.dumps({**request, "publishEvidence": evidence}))
        self.confirmation = {"buildId": "build-1", "storeVersionId": "app-version-1"}
        self.assertEqual(self.run_stage(self.artifact)["state"], "pending")
        self.confirmation["released"] = True
        self.confirmation["storeVersionId"] = "different-version"
        self.assertEqual(self.run_stage()["state"], "pending")
        self.confirmation["storeVersionId"] = "app-version-1"
        public = self.run_stage()
        self.assertEqual(public["state"], "succeeded")
        self.assertEqual(self.run_stage(), public)

        self.assertEqual([item for item in self.calls if item[0] == "submit"],
                         [("submit", "upload", self.artifact), ("submit", "beta", None),
                          ("submit", "publish", None)])

    def test_lost_upload_ack_cannot_adopt_or_submit_again(self):
        self.request("upload")
        self.lost_ack = True
        self.assertEqual(self.run_stage(self.artifact)["state"], "pending")
        self.lost_ack = False
        self.assertEqual(self.run_stage()["state"], "pending")
        self.assertEqual(self.run_stage(self.artifact)["state"], "pending")
        self.assertEqual([item[0] for item in self.calls], ["preflight", "submit"])

    def test_conflicting_artifact_build_number_cannot_send(self):
        self.request("upload")
        self.assertEqual(self.run_stage(self.artifact)["state"], "succeeded")
        other = self.archive("other.ipa", version="1.0.0")
        self.request("upload", artifact=other)
        with self.assertRaises(adapter.Rejected):
            self.run_stage(other)
        self.assertEqual(sum(item[0] == "submit" for item in self.calls), 1)

    def test_parallel_submissions_reserve_a_single_dispatch(self):
        self.request("upload")
        rendezvous = threading.Barrier(2, timeout=5)

        def dispatch(config, root, command, context, artifact=None):
            if command == "preflight":
                rendezvous.wait()
            return self.store_worker(config, root, command, context, artifact)

        with mock.patch.object(adapter, "store_worker", dispatch):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.run_stage, self.artifact)
                second = pool.submit(self.run_stage, self.artifact)
                self.assertIn(first.result()["state"], ("pending", "succeeded"))
                self.assertIn(second.result()["state"], ("pending", "succeeded"))
        self.assertEqual(self.run_stage()["state"], "succeeded")
        self.assertEqual(sum(item[0] == "submit" for item in self.calls), 1)

    def test_wrong_artifact_bundle_or_stage_prerequisite_cannot_send(self):
        self.request("upload")
        other = self.archive("other.ipa", bundle="test.example.other")
        with self.assertRaises(adapter.Rejected):
            self.run_stage(other)
        self.request("upload", artifact=other)
        with self.assertRaises(adapter.Rejected):
            self.run_stage(other)
        self.assertEqual(self.calls, [])

        self.request("upload")
        upload = self.run_stage(self.artifact)
        bad_receipt = {**upload, "receipt": "not-the-ledger-receipt"}
        self.request("beta", bad_receipt)
        with self.assertRaises(adapter.Rejected):
            self.run_stage(self.artifact)
        self.assertEqual(sum(item[0] == "submit" for item in self.calls), 1)

    def test_store_admission_rejects_an_existing_target(self):
        self.request("upload")
        self.preflight = {"ready": False}
        with self.assertRaises(adapter.Rejected):
            self.run_stage(self.artifact)
        self.assertEqual(self.run_stage()["state"], "absent")
        self.assertEqual([item[0] for item in self.calls], ["preflight"])

    def test_missing_existing_authoritative_ledger_fails_closed(self):
        self.request("upload")
        (self.root / "operations.sqlite3").unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_stage(self.artifact)
        self.assertEqual(self.calls, [])


class AppStoreWorkerTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ruby"), "Ruby is required for the offline worker fixture")
    def test_worker_confirms_through_pinned_app_build_and_released_version(self):
        script = """
require ARGV.fetch(0)
require "ostruct"
module FakeAPI
  class App
    def self.get(app_id:, includes:)
      raise unless app_id == "12345" && includes.nil?
      self
    end

    def self.id
      "12345"
    end

    def self.bundle_id
      "test.example.app"
    end

    def self.get_app_store_versions(filter:, includes:)
      raise unless filter == {platform: "IOS", versionString: "1.0"} && includes.include?("build")
      [$candidate]
    end
  end

  class Build
    def self.all(app_id:, version:, build_number:, platform:)
      raise unless [app_id, version, build_number, platform] == ["12345", "1.0", "12", "IOS"]
      [$build]
    end
  end
end

$build = OpenStruct.new(id: "build-1", app_id: "12345", app_version: "1.0", version: "12",
                        platform: "IOS", processing_state: "VALID", expired: false)
$candidate = OpenStruct.new(id: "store-1", platform: "IOS", version_string: "1.0",
                            release_type: "AFTER_APPROVAL", app_version_state: "IN_REVIEW", build: $build)
policy = {"kind" => "app-store-connect", "bundleId" => "test.example.app", "destination" => "test",
          "certificateSha256" => "certificate", "appId" => "12345"}
request = {"mode" => "production", "platform" => "ios", "stage" => "publish",
           "bundleId" => "test.example.app", "destination" => "test", "certificateSha256" => "certificate"}
context = {"request" => request, "version" => "1.0", "build" => "12",
           "buildId" => "build-1", "storeVersionId" => "store-1"}
session = AppLoopStore::Session.new(FakeAPI, policy, context)
raise unless session.confirm == {}
$candidate.app_version_state = "READY_FOR_DISTRIBUTION"
raise unless session.confirm == {buildId: "build-1", storeVersionId: "store-1", released: true}
$candidate.build = OpenStruct.new(id: "wrong-build")
raise unless session.confirm == {}
"""
        result = subprocess.run(["ruby", "-e", script, str(ADAPTER_DIR / "app_store.rb")],
                                check=False, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


class VerifierTest(unittest.TestCase):
    def test_verifier_runs_fixed_scenario_and_checks_required_assertions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "snapshot"
            source.mkdir()
            (source / "app.txt").write_text("release code", encoding="utf-8")
            evidence = root / "evidence"
            evidence.mkdir(mode=0o700)
            manifest = root / "review.json"
            review = {"mode": "production", "platform": "ios", "bundleId": "test.example.app",
                      "commit": "a" * 40, "tree": "b" * 40, "profileDigest": "c" * 64}
            manifest.write_text(json.dumps(review), encoding="utf-8")
            executable = root / "apploop-fixture"
            executable.write_text("""#!/usr/bin/python3
import json, os, pathlib, sys
options = sys.argv[1:]
assert options[0] == "--project"
assert (pathlib.Path(options[1]) / "app.txt").read_text() == "release code"
assert options[2:] == ["scenario", "run", "release-ui", "--fresh", "--json"]
assert pathlib.Path(os.environ["APPLOOP_HOME"]).parent != pathlib.Path(options[1])
print(json.dumps({"scenario": "release-ui", "outcome": "passed", "exitCode": 0,
                  "cleanup": "complete", "failure": None,
                  "assertions": [{"name": "login succeeds", "passed": True}]}))
""", encoding="utf-8")
            executable.chmod(0o700)
            config = {"kind": "verifier", "platform": "ios", "bundleId": "test.example.app",
                      "apploop": str(executable), "scenarioTimeout": 10, "evidence": str(evidence),
                      "scenarios": {"release-ui": ["login succeeds"]}}
            with mock.patch.object(adapter, "trusted_file", side_effect=Path):
                result = adapter.verify(config, source, manifest)
                self.assertEqual(result["tests"], 1)
                self.assertEqual(result["commit"], review["commit"])
                raw = (evidence / (result["reportSha256"] + ".json")).read_bytes()
                self.assertEqual(adapter.sha(raw), result["reportSha256"])
                self.assertEqual(json.loads(raw)["review"], review)
                config["scenarios"] = {"release-ui": ["missing assertion"]}
                with self.assertRaises(adapter.Rejected):
                    adapter.verify(config, source, manifest)

    def test_project_smoke_requires_independent_pins_and_complete_evidence(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        source = root / "snapshot"
        smoke_dir = source / ".apploop" / "smoke"
        smoke_dir.mkdir(parents=True)
        (smoke_dir / "lesson-retry.json").write_text("{}", encoding="utf-8")
        evidence = root / "evidence"
        evidence.mkdir(mode=0o700)
        manifest = root / "review.json"
        review = {"mode": "production", "platform": "ios", "bundleId": "test.example.app",
                  "commit": "a" * 40, "tree": "b" * 40, "profileDigest": "c" * 64}
        manifest.write_text(json.dumps(review), encoding="utf-8")
        fixture = root / "apploop-fixture"
        fixture.write_text("""#!/usr/bin/python3
import pathlib, sys
assert sys.argv[1] == "--project"
assert sys.argv[3:5] == ["scenario", "run"]
assert sys.argv[6:] == ["--fresh", "--json"]
print((pathlib.Path(sys.argv[2]) / (sys.argv[5] + "-report.json")).read_text())
""", encoding="utf-8")
        fixture.chmod(0o700)
        config = {"kind": "verifier", "platform": "ios", "bundleId": review["bundleId"],
                  "apploop": str(fixture), "evidence": str(evidence), "scenarioTimeout": 10,
                  "scenarios": {"lesson-retry": ["step 2 visible"]}}

        app = {"path": "Demo.xcodeproj", "scheme": "Demo"}

        def smoke_report(target):
            spec = acceptance.smoke_spec(
                source, app, [("tap", "lesson-retry"), ("visible", target)], "xcuitest", False
            )
            names = ("foreground UI", "step 1 tap", "step 2 visible")
            return {
                "scenario": "lesson-retry", "acceptance": spec, "outcome": "passed",
                "fresh": True, "replayed": False,
                "provenance": {"version": 1, "status": "measured", "configuration": "Debug-iphonesimulator",
                               "dataBaseline": "disposable-empty", "sourceDigest": "a"*64,
                               "appDigest": "b"*64, "envFingerprint": "c"*64},
                "cleanup": "complete", "exitCode": 0, "failure": None,
                "assertions": [
                    {"name": name, "passed": True, "driver": "xcuitest", "step": step,
                     "assertionId": acceptance.assertion_id(spec["specDigest"], step)}
                    for step, name in enumerate(names)
                ],
            }

        def run(report):
            (source / "lesson-retry-report.json").write_text(json.dumps(report), encoding="utf-8")
            with mock.patch.object(adapter, "trusted_file", side_effect=Path):
                return adapter.verify(config, source, manifest)

        reviewed = smoke_report("reading-food")
        weakened = smoke_report("question")
        with self.assertRaises(adapter.Rejected):
            run(reviewed)
        config["specDigests"] = {"lesson-retry": "f" * 64}
        with self.assertRaises(adapter.Rejected):
            run(reviewed)
        config["specDigests"]["lesson-retry"] = reviewed["acceptance"]["specDigest"]
        with self.assertRaises(adapter.Rejected):
            run(weakened)
        self.assertEqual(run(reviewed)["tests"], 1)
        for change in ({"fresh": False}, {"replayed": True}, {"provenance": {}},
                       {"provenance": {**reviewed["provenance"], "appDigest": ""}}):
            with self.subTest(change=change), self.assertRaises(adapter.Rejected):
                run({**reviewed, **change})

        # The required release label is still present when another result is omitted.
        truncated = {**reviewed, "assertions": [reviewed["assertions"][0], reviewed["assertions"][2]]}
        with self.assertRaises(adapter.Rejected):
            run(truncated)
        with self.assertRaises(adapter.Rejected):
            run({**truncated, "acceptance": {**reviewed["acceptance"], "expectedAssertions": 2}})
        tampered = json.loads(json.dumps(reviewed))
        tampered["assertions"][2]["assertionId"] = tampered["assertions"][1]["assertionId"]
        with self.assertRaises(adapter.Rejected):
            run(tampered)
        with self.assertRaises(adapter.Rejected):
            run({field: value for field, value in reviewed.items() if field != "acceptance"})

        legacy = {"scenario": "scan-login", "outcome": "passed", "cleanup": "complete",
                  "exitCode": 0, "failure": None,
                  "assertions": [{"name": "login succeeds", "passed": True}]}
        (source / "scan-login-report.json").write_text(json.dumps(legacy), encoding="utf-8")
        config["scenarios"]["scan-login"] = ["login succeeds"]
        self.assertEqual(run(reviewed)["tests"], 2)
        config["specDigests"]["unconfigured"] = "b" * 64
        with self.assertRaises(adapter.Rejected):
            run(reviewed)

    def test_unconfigured_checkout_cannot_dispatch(self):
        completed = subprocess.run([os.sys.executable, str(ADAPTER_DIR / "adapter.py"), "init-ledger"],
                                   capture_output=True, check=False)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b"")


if __name__ == "__main__":
    unittest.main()

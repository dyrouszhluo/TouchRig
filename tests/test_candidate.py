import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apploop import acceptance, delivery, mac_runner, mac_runner_receiver, project_state
from apploop.extension_api import Fault

ADAPTER = Path(__file__).resolve().parents[1] / "tools" / "delivery-adapters" / "adapter.py"
SPEC = importlib.util.spec_from_file_location("candidate_adapter", ADAPTER)
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)


class CandidateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / "checkout"
        self.project.mkdir(mode=0o700)
        probe = self.root / "probe"
        probe.touch()
        evidence = self.root / "evidence"
        evidence.mkdir(mode=0o700)
        self.evidence = evidence
        self.now = 1760000000
        self.commit = "a" * 40
        self.tree = "b" * 40
        self.bundle = "dev.touchrig.westieclass"
        self.app = {"path": "WestieClass.xcodeproj", "scheme": "WestieClass"}
        self.spec = acceptance.smoke_spec(self.project, self.app, [("visible", "homeTitle")], "xcuitest", False)
        self.config = {
            "kind": "verifier", "platform": "ios", "bundleId": self.bundle,
            "apploop": str(probe), "evidence": str(evidence), "scenarioTimeout": 10,
            "scenarios": {"ios-smoke": ["foreground UI", "step 1 visible"]},
            "specDigests": {"ios-smoke": self.spec["specDigest"]},
            "candidate": {"maxAgeSeconds": 60, **{
                kind: {"executable": str(probe), "executableSha256": adapter.file_sha(probe), "check": kind,
                       "checks": ["startup" if kind == "release" else "lesson"], "timeoutSeconds": 10,
                       "settings": {"project": self.app["path"], "scheme": self.app["scheme"]}}
                for kind in adapter.PROBE_KINDS
            }},
        }
        self.profile = {"mode": "production", "platform": "ios", "fingerprint": "c" * 64,
                        "candidatePolicySha256": adapter.sha(adapter.encode(self.config)),
                        "destination": "store", "bundleId": self.bundle, "verifier": str(probe),
                        "xcodeProject": self.app["path"], "scheme": self.app["scheme"]}
        self.calls = []
        self.change = {}
        for obj, name, value in (
            (delivery, "load_profile", lambda *_: self.profile),
            (delivery, "clean_commit", lambda *_: self.tree),
            (delivery, "snapshot", lambda _project, _commit, source: source.mkdir()),
            (delivery, "adapter_command", self.command),
            (delivery.time, "time", lambda: self.now),
            (adapter, "trusted_file", Path),
            (adapter, "run_json", self.run_json),
        ):
            replacement = patch.object(obj, name, new=value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.sign = patch.object(delivery, "_sign", side_effect=AssertionError("Unexpected signing invocation"))
        self.signer = self.sign.start()
        self.addCleanup(self.sign.stop)
        self.delivery_id = self.call("plan", profile="westie", commit=self.commit)["deliveryId"]

    def call(self, command, **args):
        if command != "plan":
            args = {"deliveryId": self.delivery_id, **args}
        return delivery.handle("delivery_" + command, args, self.project, self.root / "home")

    def command(self, _profile, args, _work, _code, **_kwargs):
        try:
            return adapter.encode(adapter.verify(self.config, Path(args[2]), Path(args[3])))
        except adapter.Rejected:
            raise Fault("DELIVERY_TEST_FAILED", "Verifier rejected candidate policy.", 1) from None

    def scenario(self):
        names = ("foreground UI", "step 1 visible")
        return {"scenario": "ios-smoke", "outcome": "passed", "exitCode": 0, "cleanup": "complete",
                "failure": None, "runId": "d" * 32, "fresh": True, "replayed": False, "variant": "fixed",
                "acceptance": self.spec,
                "provenance": {"version": 1, "status": "measured", "configuration": "Debug-iphonesimulator",
                               "dataBaseline": "disposable-empty", "sourceDigest": "d" * 64,
                               "appDigest": "e" * 64, "envFingerprint": "f" * 64},
                "assertions": [{"name": name, "passed": True, "step": step, "driver": "xcuitest",
                                "assertionId": acceptance.assertion_id(self.spec["specDigest"], step)}
                               for step, name in enumerate(names)]}

    def run_json(self, args, _cwd, _work, _env, _timeout, **_kwargs):
        if args[1] == "--project":
            self.calls.append(("scenario", args[2]))
            return {**self.scenario(), **self.change.get("scenario", {})}
        request = json.loads(Path(args[3]).read_bytes())
        kind = request["kind"]
        self.calls.append((kind, args[2], request["requestId"]))
        self.assertEqual(request["review"]["commit"], self.commit)
        configuration, layer = {
            "release": ("Release-iphonesimulator", "simulator"),
            "physical": ("Release-iphoneos", "physical"),
            "journey": ("Debug-iphonesimulator", "simulator"),
        }[kind]
        name = "startup" if kind == "release" else "lesson"
        return {"requestId": request["requestId"], "outcome": "passed", "exitCode": 0, "cleanup": "complete",
                "configuration": configuration, "layer": layer, "fresh": True, "replayed": False,
                "appDigest": "1" * 64, "environmentDigest": "2" * 64, "debugBridge": False,
                "checks": [{"name": name, "passed": True}],
                "failure": None, **self.change.get(kind, {})}

    def assert_fault(self, code, fn, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def approve(self, digest):
        with patch.object(delivery, "_confirm_terminal", return_value=True):
            return delivery.local_approve(self.project, self.root / "home", self.delivery_id, "sign", digest)

    def test_release_startup_failure_blocks_signing_after_green_debug_and_recovers_fresh(self):
        self.change["release"] = {"outcome": "failed", "exitCode": 1, "failure": {"code": "APP_CRASHED",
                                                                                  "message": "private path"}}
        self.assert_fault("DELIVERY_TEST_FAILED", self.call, "verify")
        self.assertEqual([call[0] for call in self.calls], ["scenario", "release"])
        status = self.call("status")
        self.assertEqual(status["verificationFailure"], {"kind": "release", "code": "APP_CRASHED"})
        self.assertFalse(status["releaseEligible"])
        self.assertIsNone(status["stages"]["sign"]["reviewDigest"])
        self.assert_fault("DELIVERY_VERIFICATION_REQUIRED", self.call, "execute", stage="sign")
        self.change.clear()
        status = self.call("verify")
        self.assertTrue(status["releaseEligible"])
        candidate = status["verification"]["candidate"]
        self.assertEqual(set(candidate["proofs"]), {"scenario", "journey", "physical", "release"})
        self.assertEqual(len({call[1] for call in self.calls}), len(self.calls))
        self.assertNotEqual(self.calls[1][2], self.calls[3][2])
        stored = self.evidence / (status["verification"]["reportSha256"] + ".json")
        self.assertEqual(json.loads(stored.read_bytes())["candidate"], candidate)
        self.signer.assert_not_called()

    def test_expiry_blocks_existing_approval_and_new_evidence_changes_digest(self):
        status = self.call("verify")
        old_digest = status["stages"]["sign"]["reviewDigest"]
        self.assertEqual(self.approve(old_digest)["stages"]["sign"]["status"], "approved")
        self.assertEqual(self.call("verify")["stages"]["sign"]["reviewDigest"], old_digest)
        self.assertEqual(len(self.calls), 4)
        self.now = status["verification"]["candidate"]["expiresAt"]
        self.assertEqual(self.call("status")["stages"]["sign"]["status"], "blocked")
        folder = self.root / "home" / "delivery" / self.delivery_id
        projection = project_state._delivery(folder, self.delivery_id, json.loads((folder / "state.json").read_bytes()),
                                             self.now)
        self.assertFalse(projection["releaseEligible"])
        self.assertEqual(projection["nextAction"]["kind"], "verify_delivery")
        self.assert_fault("DELIVERY_VERIFICATION_REQUIRED", self.call, "execute", stage="sign")
        self.assert_fault("DELIVERY_APPROVAL_STALE", self.approve, old_digest)
        status = self.call("verify")
        self.assertNotEqual(status["stages"]["sign"]["reviewDigest"], old_digest)
        self.assertEqual(status["stages"]["sign"]["status"], "awaiting-approval")

    def test_incomplete_wrong_layer_and_replayed_proofs_are_blocked(self):
        for change in ({"cleanup": "incomplete"}, {"layer": "simulator"}, {"replayed": True},
                       {"checks": []}, {"requestId": "wrong-request"}):
            with self.subTest(change=change):
                self.change["physical"] = change
                self.assert_fault("DELIVERY_TEST_FAILED", self.call, "verify")
                self.assertFalse(self.call("status")["releaseEligible"])
        self.config["candidate"].pop("journey")
        self.profile["candidatePolicySha256"] = adapter.sha(adapter.encode(self.config))
        self.profile["fingerprint"] = "d" * 64
        self.delivery_id = self.call("plan", profile="westie", commit=self.commit)["deliveryId"]
        self.assert_fault("DELIVERY_TEST_FAILED", self.call, "verify")

    def test_delivery_rejects_legacy_and_missing_or_unbound_candidate_manifest(self):
        successful = json.loads(self.command(self.profile, ["", "", str(self.project), str(self.review_file())],
                                             None, None))
        for change in ({"version": True}, {"verificationId": "a" * 64}, {"tree": "c" * 40},
                       {"policySha256": "d" * 64}, {"expiresAt": self.now}, {"proofs": {}}):
            def tampered(_profile, args, _work, _code, **_kwargs):
                review = json.loads(Path(args[3]).read_bytes())
                candidate = {**successful["candidate"], "verificationId": review["verificationId"], **change}
                return adapter.encode({**successful, "candidate": candidate})

            with self.subTest(change=change):
                with patch.object(delivery, "adapter_command", side_effect=tampered):
                    self.assert_fault("DELIVERY_TEST_FAILED", self.call, "verify")
        successful.pop("candidate")
        with patch.object(delivery, "adapter_command", return_value=adapter.encode(successful)):
            self.assert_fault("DELIVERY_TEST_FAILED", self.call, "verify")

    def review_file(self):
        status = self.call("status")
        path = self.root / "review.json"
        path.write_bytes(adapter.encode({**delivery._review(status), "verificationId": "e" * 64,
                                       "candidatePolicySha256": self.profile["candidatePolicySha256"],
                                       "buildConfiguration": delivery._build_configuration(self.profile)}))
        return path

    def test_runner_proof_uses_same_spec_and_actual_driver_sequence(self):
        scenario = self.scenario()
        proof = mac_runner_receiver._candidate_evidence(scenario)
        self.assertEqual(proof["specDigest"], self.spec["specDigest"])
        scenario["assertions"][1]["assertionId"] = "0" * 64
        self.assertIsNone(mac_runner_receiver._candidate_evidence(scenario))
        result = mac_runner.sanitize_evidence({"outcome": "passed", "exitCode": 0, "cleanup": "complete",
                                              "assertions": [{"index": 1, "passed": True}],
                                              "candidate": {**proof, "path": "/private/source"}})
        self.assertEqual(result["candidate"], proof)
        runner = {"checkout": str(self.project), "clientHome": str(self.project), "projectId": "westie",
                  "profile": "mobile", "scenario": "ios-smoke", "timeoutSeconds": 10}
        work = self.root / "work"
        work.mkdir()
        identity = {"projectId": "westie", "profile": "mobile", "scenario": "ios-smoke", "commit": self.commit,
                    "jobId": "d" * 32}
        replies = [{**identity, "replayed": False}, {**identity, "state": "passed", "evidence": {
            "outcome": "passed", "exitCode": 0, "cleanup": "complete", "failureCode": None, "truncated": False,
            "assertionCount": 2, "assertions": [{"index": 1, "passed": True}, {"index": 2, "passed": True}],
            "candidate": proof,
        }}]

        def run(args, *_args, **_kwargs):
            reply = replies.pop(0)
            if "submit" in args:
                identity["requestId"] = args[-1]
            return {**reply, "requestId": identity["requestId"]}

        with patch.object(adapter, "run_json", side_effect=run):
            result = adapter.run_runner(runner, Path("/admin/apploop"), work, {"commit": self.commit},
                                        {"ios-smoke": self.scenario()}, self.config["specDigests"])
        self.assertEqual(result["jobId"], identity["jobId"])

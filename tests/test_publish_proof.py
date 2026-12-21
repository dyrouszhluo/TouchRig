"""Production publish evidence is independent, fresh, and bound to the approved beta."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from apploop import delivery, project_state, publish_proof
from apploop.extension_api import Fault


class PublishProofTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.delivery_id = "a" * 64
        self.folder = self.home / "delivery" / self.delivery_id
        self.folder.mkdir(parents=True, mode=0o700)
        self.folder.parent.chmod(0o700)
        self.now = 1000
        artifact = self.folder / "release.ipa"
        artifact.write_bytes(b"local artifact fixture")
        verifier = self.home / "verifier"
        verifier.write_bytes(b"independent verifier")
        self.profile = {"mode": "production", "distributor": "distributor", "publishVerifier": str(verifier)}
        self.state = {
            "deliveryId": self.delivery_id, "profile": "release", "profileDigest": "p" * 64,
            "commit": "c" * 40, "tree": "d" * 40, "mode": "production", "platform": "ios",
            "bundleId": "test.app", "destination": "test-store", "verification": {"evidenceSha256": "e" * 64},
            "approvals": {}, "completed": {
                "sign": {"artifact": artifact.name, "sha256": delivery.file_sha(artifact),
                         "certificateSha256": "f" * 64},
                "upload": {"receiptSha256": "1" * 64},
                "beta": {"receiptSha256": "2" * 64, "completedAt": 900},
            },
        }
        delivery.write_json(self.folder / "state.json", self.state)
        bound = publish_proof.binding(self.state)
        self.target = {key: bound[key] for key in publish_proof.COMMON_TARGET} | {
            "version": "2.0", "build": "2", "buildId": "new-build", "groupId": "beta-group"}
        fields = {"outcome": "passed", "layer": "physical", "source": "testflight", "target": self.target,
                  "observedAt": 990, "checks": dict.fromkeys(publish_proof.CHECKS, True)}
        self.proof = {"version": 1, "bindingSha256": delivery.sha(delivery.encode(bound)), "target": self.target,
                      "expiresAt": 1060, "install": {**fields, "reportSha256": "3" * 64, "cleanInstall": True},
                      "upgrade": {**fields, "reportSha256": "4" * 64, "progressPreserved": True,
                                  "previous": {"version": "1.0", "build": "1"}},
                      "materials": {"observedAt": 995, "responsibleConfirmationSha256": "5" * 64,
                                    "storeVersionId": "public-version",
                                    "items": dict.fromkeys(publish_proof.MATERIALS, "6" * 64)}}
        self.calls = []
        self.submitted = None
        self.replay = False
        for target, attr, replacement in (
            (delivery.time, "time", lambda: self.now),
            (delivery, "_profile", lambda *_: self.profile),
            (delivery, "_confirm_terminal", lambda *_: True),
            (delivery, "adapter_command", self.command),
        ):
            patcher = patch.object(target, attr, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def command(self, _profile, args, *_args, **_options):
        action = args[1]
        manifest = json.loads(Path(args[2]).read_bytes())
        self.calls.append(action)
        if action == "publish-target":
            return delivery.encode({"target": self.target})
        if action == "verify-publish":
            self.assertEqual(manifest["target"], self.target)
            return delivery.encode({"outcome": "verified", "requestId": "0" * 64 if self.replay
                                    else manifest["requestId"], "proof": self.proof})
        if action == "submit":
            self.submitted = manifest
            return delivery.encode({"key": manifest["key"], "state": "succeeded", "receipt": "fixture"})
        raise AssertionError(action)

    def call(self, action, **args):
        return delivery.handle("delivery_" + action, {"deliveryId": self.delivery_id, **args}, self.home, self.home)

    def stage(self, action="status"):
        return self.call(action)["stages"]["publish"]

    def approve(self):
        digest = self.stage()["reviewDigest"]
        return delivery.local_approve(self.home, self.home, self.delivery_id, "publish", digest)

    def test_exact_receipt_and_proof_are_rechecked_and_durably_bound(self):
        stage = self.stage()
        self.assertEqual((stage["status"], stage["reviewDigest"], stage["evidence"]["status"]),
                         ("blocked", None, "unknown"))
        projected = project_state._delivery(self.folder, self.delivery_id, self.state, self.now)
        self.assertEqual(projected["nextAction"]["kind"], "verify_publish_evidence")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stage("verify_publish")["status"], "awaiting-approval")
        self.approve()
        self.assertEqual(self.stage()["status"], "approved")
        self.assertEqual(self.calls, ["publish-target", "verify-publish"])
        done = self.call("execute", stage="publish")["stages"]["publish"]
        self.assertEqual(done["target"], self.target)
        self.assertEqual(done["publishProofSha256"], self.submitted["publishEvidence"]["sha256"])
        self.assertEqual(self.calls, ["publish-target", "verify-publish", "publish-target", "verify-publish", "submit"])
        self.now = 1100
        self.assertEqual(self.stage()["reviewDigest"], done["reviewDigest"])

    def test_refresh_changes_digest_and_a_change_at_dispatch_invalidates_approval(self):
        original = self.stage("verify_publish")["reviewDigest"]
        self.approve()
        self.proof["materials"]["items"]["screenshots"] = "7" * 64
        with self.assertRaisesRegex(Fault, "Approve the current publish review digest"):
            self.call("execute", stage="publish")
        stage = self.stage()
        self.assertNotEqual(stage["reviewDigest"], original)
        self.assertEqual(stage["status"], "awaiting-approval")
        self.assertIsNone(self.submitted)

    def test_old_missing_replayed_or_unverified_evidence_stays_unknown(self):
        original = self.proof
        for changed in (
            {"expiresAt": 1000},
            {"install": {**original["install"], "observedAt": 899}},
            {"install": {**original["install"], "target": {**self.target, "buildId": "old-build"}}},
            {"install": {**original["install"], "source": "local"}},
            {"upgrade": {**original["upgrade"], "progressPreserved": False}},
            {"materials": {**original["materials"], "items": {}}},
            {"bindingSha256": "0" * 64},
        ):
            with self.subTest(change=changed):
                self.proof = {**original, **changed}
                self.assertEqual(self.stage("verify_publish")["evidence"]["status"], "unknown")
        self.proof = original
        self.replay = True
        self.assertEqual(self.stage("verify_publish")["status"], "blocked")

    def test_separately_expired_proof_blocks_approval_and_submit(self):
        self.stage("verify_publish")
        self.approve()
        self.now = self.proof["expiresAt"]
        self.assertIsNone(self.stage()["reviewDigest"])
        with self.assertRaises(Fault):
            self.call("execute", stage="publish")
        self.assertIsNone(self.submitted)


if __name__ == "__main__":
    unittest.main()

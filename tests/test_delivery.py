import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

from apploop import delivery, delivery_build, delivery_support
from apploop.extension_api import Fault


class DeliveryProcessTests(unittest.TestCase):
    def test_finished_git_and_adapter_cleanup_preserve_process_status(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            env = delivery_support.environment(cwd)
            with patch.object(delivery_support.os, "killpg", side_effect=PermissionError) as signal_group:
                result = delivery_support.git(cwd, "--version")
                self.assertIn(b"git version", result)
                signal_group.assert_not_called()
                actual = delivery_support.command(["/bin/echo", "receipt"], cwd, 10, "PROBE",
                                                  env=env, limit=64)
                self.assertEqual(actual, b"receipt\n")
                with self.assertRaises(Fault) as caught:
                    delivery_support.command(["/usr/bin/false"], cwd, 10, "PROBE", env=env)
                self.assertEqual(caught.exception.code, "PROBE")
                self.assertEqual(signal_group.call_count, 2)

    def test_live_command_timeout_still_terminates_its_child(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            with patch.object(delivery_support.os, "killpg", side_effect=PermissionError):
                with self.assertRaises(Fault) as caught:
                    delivery_support.command(["/bin/sleep", "10"], cwd, 0.1, "PROBE",
                                             env=delivery_support.environment(cwd))
            self.assertEqual(caught.exception.code, "PROBE")
            self.assertIn("time limit", caught.exception.message)


@unittest.skipUnless(Path("/usr/bin/sandbox-exec").is_file(), "macOS sandbox adapter required")
class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.home = self.root / "home"
        self.admin = self.root / "admin"
        for path in (self.project, self.home, self.admin):
            path.mkdir()
        (self.admin / "ledger").mkdir()
        adapter = self.admin / "adapter"
        shutil.copy2(Path(__file__).resolve().parents[1] / "integration/delivery/adapter.py", adapter)
        self.config = self.admin / "config.json"
        self.profile = {
            "destination": "test-ledger", "bundleId": "dev.apploop.releasefixture",
            "mode": "sandbox", "platform": "ios", "project": str(self.project),
            "signer": str(adapter), "distributor": str(adapter), "verifier": str(adapter),
            "certificateSha256": hashlib.sha256(b"AppLoop fixture signing key, sandbox only").hexdigest(),
            "timeout": 20,
        }
        self.configure()
        path_patch = patch.object(delivery_support, "ADMIN_CONFIG", self.config)
        trusted_patch = patch.object(delivery_support, "trusted_file", lambda value, **kwargs: Path(value))
        path_patch.start()
        trusted_patch.start()
        self.addCleanup(path_patch.stop)
        self.addCleanup(trusted_patch.stop)
        self.git("init", "-q")
        self.commit("stable application")

    def git(self, *args):
        return subprocess.check_output(["/usr/bin/git", "-C", str(self.project), *args], text=True).strip()

    def configure(self):
        self.config.write_text(json.dumps({"profiles": {"fixture": self.profile}}))

    def commit(self, content):
        (self.project / "app.txt").write_text(content)
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "-qm", "Release fixture")
        self.commit_id = self.git("rev-parse", "HEAD")

    def call(self, name, **args):
        return delivery.handle("delivery_" + name, args, self.project, self.home)

    def plan(self):
        return self.call("plan", profile="fixture", commit=self.commit_id)["deliveryId"]

    def approve(self, delivery_id, stage, *, accepted=True):
        digest = self.call("status", deliveryId=delivery_id)["stages"][stage]["reviewDigest"]
        with patch.object(delivery, "_confirm_terminal", return_value=accepted):
            return delivery.local_approve(self.project, self.home, delivery_id, stage, digest)

    def complete_signing(self):
        delivery_id = self.plan()
        self.call("verify", deliveryId=delivery_id)
        self.approve(delivery_id, "sign")
        self.call("execute", deliveryId=delivery_id, stage="sign")
        return delivery_id

    def assert_fault(self, code, callable, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            callable(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_signed_release_and_ambiguous_upload_only_submitted_once(self):
        delivery_id = self.plan()
        self.assertEqual(delivery_id, self.plan())
        self.assert_fault("DELIVERY_APPROVAL_REQUIRED", self.call, "execute", deliveryId=delivery_id, stage="sign")
        result = self.call("verify", deliveryId=delivery_id)
        self.assertEqual(result["verification"]["outcome"], "passed")
        sign_digest = result["stages"]["sign"]["reviewDigest"]
        self.assert_fault("DELIVERY_APPROVAL_DECLINED", self.approve, delivery_id, "sign", accepted=False)
        self.approve(delivery_id, "sign")
        signed = self.call("execute", deliveryId=delivery_id, stage="sign")
        self.assertEqual(signed["mode"], "sandbox")
        upload_digest = signed["stages"]["upload"]["reviewDigest"]
        self.assertNotEqual(sign_digest, upload_digest)
        self.assert_fault("DELIVERY_APPROVAL_STALE", delivery.local_approve,
                          self.project, self.home, delivery_id, "upload", sign_digest)
        self.assert_fault("DELIVERY_APPROVAL_REQUIRED", self.call, "execute", deliveryId=delivery_id, stage="upload")
        self.approve(delivery_id, "upload")
        (self.admin / "ambiguous-upload").touch()
        self.assert_fault("DELIVERY_RECONCILE", self.call, "execute", deliveryId=delivery_id, stage="upload")
        result = self.call("status", deliveryId=delivery_id)
        self.assertEqual(result["stages"]["upload"]["status"], "reconcile")
        expired = delivery.time.time() + delivery._APPROVAL_TTL
        with patch.object(delivery.time, "time", return_value=expired):
            result = self.call("reconcile", deliveryId=delivery_id, stage="upload")
            self.assertEqual(result["stages"]["upload"]["status"], "complete")
        self.assertEqual(self.call("execute", deliveryId=delivery_id, stage="upload"), result)
        for stage in ("beta", "publish"):
            self.assert_fault("DELIVERY_APPROVAL_REQUIRED", self.call, "execute", deliveryId=delivery_id, stage=stage)
            self.approve(delivery_id, stage)
            result = self.call("execute", deliveryId=delivery_id, stage=stage)
            self.assertEqual(result["stages"][stage]["status"], "complete")
        self.assertEqual((self.admin / "ledger" / "submissions").read_text(), "upload\nbeta\npublish\n")
        report = json.dumps(result)
        self.assertNotIn("local-fixture-", report)
        self.assertNotIn("ghp_", report)
        self.assertNotIn(str(self.root), report)

    def test_absence_requires_fresh_approval_and_explicit_same_key_retry(self):
        delivery_id = self.complete_signing()
        args = {"deliveryId": delivery_id, "stage": "upload"}
        marker = self.admin / "undispatched-upload"
        ledger = self.admin / "ledger"
        self.approve(delivery_id, "upload")
        self.assert_fault("DELIVERY_RECONCILE", self.call, "execute", **args, retry=True)
        marker.touch()
        self.assert_fault("DELIVERY_RECONCILE", self.call, "execute", **args)
        marker.unlink()
        stage = self.call("execute", **args)["stages"]["upload"]
        key = stage["operationKey"]
        self.assertEqual((stage["observation"], stage["nextAction"]), ("absent", "execute-retry"))
        self.assertEqual(list(ledger.iterdir()), [])

        # A stale absence offer cannot authorize a write if the current answer is pending.
        pending = delivery_support.encode({"key": key, "state": "pending"})
        with patch.object(delivery, "adapter_command", return_value=pending) as adapter:
            stage = self.call("execute", **args, retry=True)["stages"]["upload"]
            self.assertEqual(stage["observation"], "pending")
            self.assertEqual([call.args[1][1] for call in adapter.call_args_list], ["observe"])

        expired = delivery.time.time() + delivery._APPROVAL_TTL
        with patch.object(delivery.time, "time", return_value=expired):
            stage = self.call("reconcile", **args)["stages"]["upload"]
            self.assertFalse(stage["approvalCurrent"])
            self.assert_fault("DELIVERY_APPROVAL_REQUIRED", self.call, "execute", **args, retry=True)
        self.assertEqual(list(ledger.iterdir()), [])
        self.approve(delivery_id, "upload")
        for _ in range(2):
            stage = self.call("execute", **args, retry=True)["stages"]["upload"]
            self.assertEqual((stage["operationKey"], stage["status"]), (key, "complete"))
        self.assertEqual((ledger / "submissions").read_text(), "upload\n")
        attempt = json.loads((self.home / "delivery" / "operations" / (key + ".json")).read_bytes())
        self.assertEqual(attempt["dispatches"], 2)

    def test_provider_write_requires_an_explicit_approved_reconciliation(self):
        delivery_id = self.complete_signing()
        args = {"deliveryId": delivery_id, "stage": "upload"}
        self.approve(delivery_id, "upload")
        (self.admin / "undispatched-upload").touch()
        self.assert_fault("DELIVERY_RECONCILE", self.call, "execute", **args)
        key = self.call("status", deliveryId=delivery_id)["stages"]["upload"]["operationKey"]
        pending = delivery_support.encode({"key": key, "state": "pending", "reason": "provider-write-required"})
        receipt = delivery_support.encode({"key": key, "state": "succeeded", "receipt": "fixture-remote"})
        with patch.object(delivery, "adapter_command", side_effect=[pending, pending, pending, receipt]) as adapter:
            stage = self.call("reconcile", **args)["stages"]["upload"]
            self.assertEqual(stage["nextAction"], "reconcile-with-provider-write")
            expired = delivery.time.time() + delivery._APPROVAL_TTL
            with patch.object(delivery.time, "time", return_value=expired):
                self.assert_fault("DELIVERY_APPROVAL_REQUIRED", self.call, "reconcile", **args, allowProviderWrite=True)
            stage = self.call("reconcile", **args, allowProviderWrite=True)["stages"]["upload"]
            self.assertEqual(stage["status"], "complete")
            self.assertEqual([call.args[1][1] for call in adapter.call_args_list],
                             ["observe", "observe", "observe", "reconcile"])

    def test_dirty_source_failed_tests_and_wrong_head_rejected(self):
        (self.project / "untracked.txt").touch()
        self.assert_fault("DELIVERY_DIRTY", self.plan)
        (self.project / "untracked.txt").unlink()
        self.assert_fault("DELIVERY_COMMIT", self.call, "plan", profile="fixture", commit="f" * 40)
        self.commit("FAIL TEST")
        delivery_id = self.plan()
        self.assert_fault("DELIVERY_TEST_FAILED", self.call, "verify", deliveryId=delivery_id)
        self.assertIsNone(self.call("status", deliveryId=delivery_id)["verification"])

    def test_git_export_ignore_and_hidden_files_fail_closed(self):
        (self.project / ".gitattributes").write_text("app.txt export-ignore\n")
        self.commit("app")
        delivery_id = self.plan()
        self.assert_fault("DELIVERY_SNAPSHOT", self.call, "verify", deliveryId=delivery_id)
        self.git("update-index", "--assume-unchanged", "app.txt")
        self.assert_fault("DELIVERY_DIRTY", self.plan)

    def test_bundle_with_secret_or_bridge_fails_before_distribution(self):
        for payload, error in (
            ("weak AppLoopUIBridge build", "DELIVERY_DEBUG_CONTENT"),
            ("Ldev/apploop/runtime/android/AndroidRuntimeBridge;", "DELIVERY_DEBUG_CONTENT"),
            ("APPLOOP_RUNTIME", "DELIVERY_DEBUG_CONTENT"),
            ("AppLoopGATTPeripheral", "DELIVERY_DEBUG_CONTENT"),
            ("-----BEGIN PRIVATE KEY-----", "DELIVERY_SECRET_CONTENT"),
        ):
            with self.subTest(payload=payload):
                self.commit(payload)
                delivery_id = self.plan()
                self.call("verify", deliveryId=delivery_id)
                self.approve(delivery_id, "sign")
                self.assert_fault(error, self.call, "execute", deliveryId=delivery_id, stage="sign")
                self.assertIsNone(self.call("status", deliveryId=delivery_id)["stages"]["upload"]["reviewDigest"])

    def test_android_release_artifact_in_sandbox(self):
        for kind in ("aab", "apk"):
            with self.subTest(kind=kind):
                self.profile["platform"] = "android"
                self.profile["artifactKind"] = kind
                self.configure()
                delivery_id = self.complete_signing()
                signed = self.call("status", deliveryId=delivery_id)["stages"]["sign"]
                self.assertEqual(signed["artifact"], "release." + kind)
                self.assertEqual(signed["certificateSha256"], self.profile["certificateSha256"])

    def test_artifact_changes_and_profile_changes_are_rejected(self):
        delivery_id = self.complete_signing()
        artifact = self.home / "delivery" / delivery_id / "release.ipa"
        artifact.chmod(0o600)
        artifact.write_text("different")
        self.assert_fault("DELIVERY_ARTIFACT", self.call, "status", deliveryId=delivery_id)
        self.profile["destination"] = "another-ledger"
        self.configure()
        self.assert_fault("DELIVERY_PROFILE_CHANGED", self.call, "execute", deliveryId=delivery_id, stage="upload")

    def test_approval_private_and_package_inspection(self):
        self.assertFalse(any("approve" in definition["name"] for definition in delivery.TOOLS))
        with patch("apploop.delivery.os.open", side_effect=OSError):
            self.assert_fault("DELIVERY_TTY", delivery._confirm_terminal, "sign", "a" * 64, {
                "mode": "sandbox", "bundleId": "dev.apploop.fixture", "destination": "ledger", "commit": "f" * 40,
            })
        archive = self.root / "unsafe.ipa"
        with zipfile.ZipFile(archive, "w") as out:
            out.writestr("../escape.txt", "unsafe")
        self.assert_fault("DELIVERY_CONFIG", delivery_build.scan_zip, archive, self.root / "unzip")
        self.assertFalse((self.root / "escape.txt").exists())


if __name__ == "__main__":
    unittest.main()

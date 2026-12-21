import copy
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "delivery-adapters" / "google_play.py"
SPEC = importlib.util.spec_from_file_location("google_play", SCRIPT)
play = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(play)


class FakePlay:
    def __init__(self):
        self.log = []
        self.store = {"bundles": [], "tracks": {}}
        self.edits = {}
        self.lost_upload = False
        self.lost_commit = False
        self.commit_pending = False
        self.reject_commit = False
        self.wrong_sha = False
        self.fail_insert = False
        self.read_track_override = None

    def close(self):
        pass

    def insert(self):
        self.log.append(("insert",))
        if self.fail_insert:
            raise play.PlayError(None)
        edit = str(len(self.log))
        # Play invalidates the account's previous edit upon insertion.
        self.edits = {edit: copy.deepcopy(self.store)}
        return edit

    def edit_exists(self, edit):
        return edit in self.edits

    def delete(self, edit):
        self.log.append(("delete", edit))
        del self.edits[edit]

    def upload(self, edit, stream):
        self.log.append(("upload",))
        data = {"sha256": play.sha(stream.read()), "versionCode": 123}
        self.edits[edit]["bundles"].append(data)
        if self.lost_upload:
            raise play.PlayError(None)
        if self.wrong_sha:
            return {**data, "sha256": "f" * 64, "untrusted": "DO_NOT_PRINT"}
        return data

    def bundles(self, edit):
        if edit not in self.edits:
            raise play.PlayError(404)
        return self.edits[edit]["bundles"]

    def track(self, edit, track):
        if self.read_track_override is not None:
            return self.read_track_override
        return self.edits[edit]["tracks"].get(track, {"track": track, "releases": []})

    def update(self, edit, track, release):
        self.log.append(("update", track))
        value = {"track": track, "releases": [release]}
        self.edits[edit]["tracks"][track] = value
        return value

    def commit(self, edit, *, send_for_review):
        self.log.append(("commit", send_for_review))
        if self.reject_commit:
            raise play.PlayError(400)
        if not self.commit_pending:
            self.store = self.edits.pop(edit)
        if self.lost_commit:
            raise play.PlayError(None)
        if self.commit_pending:
            self.edits.pop(edit)


class GooglePlayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.artifact = self.root / "release.aab"
        self.artifact.write_bytes(b"synthetic, pre-verified AAB")
        self.digest = play.sha(self.artifact.read_bytes())
        self.config = {"kind": "google-play", "bundleId": "example.app", "destination": "example-play",
                       "internalTrack": "internal", "certificateSha256": "a" * 64, "ledger": str(self.root),
                       "apiTimeout": 120, "serviceAccount": "fixture@example.invalid",
                       "installedCertificateSha256": "c" * 64}
        with play.ledger(self.config, initialize=True):
            pass
        self.manifest = self.root / "request.json"
        self.api = FakePlay()
        self.policy = "b" * 64

    def request(self, stage, previous=None, digest=None):
        digest = digest or self.digest
        request = {key: self.config[key] for key in ("bundleId", "destination", "certificateSha256")}
        request.update({"mode": "production", "platform": "android", "stage": stage, "sha256": digest,
                        "key": play.operation_key(self.config, digest, stage),
                        "prerequisite": play.sha(previous["receipt"].encode()) if previous else digest})
        if previous:
            request["previousKey"] = previous["key"]
        return request

    def publish_request(self, beta):
        request = self.request("publish", beta)
        self.manifest.write_text(json.dumps(request))
        log = self.api.log[:]
        target = play.publish_target(self.config, self.policy, self.manifest)["target"]
        self.assertEqual(self.api.log, log)
        self.assertEqual((target["versionCode"], target["certificateSha256"], target["installedCertificateSha256"]),
                         (123, "a" * 64, "c" * 64))
        return {**request, "publishEvidence": {"sha256": "d" * 64, "target": target,
                                               "expiresAt": int(time.time()) + 60}}

    def run_adapter(self, request, submit=True, *, reconcile=False):
        self.manifest.write_text(json.dumps(request))
        result = play.distribute(self.config, self.policy, self.manifest, self.artifact if submit else None,
                                 api_factory=lambda config: self.api, reconcile=reconcile)
        self.assertEqual(result["key"], request["key"])
        return result

    def writes(self):
        return [step for step in self.api.log if step[0] in ("upload", "update", "commit")]

    def test_each_approved_stage_writes_only_its_target_and_reuses_bundle(self):
        upload = self.request("upload")
        self.assertEqual(self.run_adapter(upload, submit=False)["state"], "absent")
        self.assertEqual(self.api.log, [])
        uploaded = self.run_adapter(upload)
        self.assertEqual(uploaded["state"], "succeeded")
        self.assertEqual(self.writes(), [("upload",)])
        self.assertEqual(self.api.store["tracks"], {})
        self.assertEqual(self.run_adapter(upload, submit=False), uploaded)

        beta = self.request("beta", uploaded)
        tested = self.run_adapter(beta)
        self.assertEqual(tested["state"], "succeeded")
        self.assertEqual(self.writes(), [("upload",), ("update", "internal"), ("commit", False)])
        self.assertEqual(set(self.api.store["tracks"]), {"internal"})
        self.assertEqual(self.run_adapter(beta), tested)

        with self.assertRaises(play.Rejected):
            self.run_adapter(self.request("publish", tested))
        publish = self.publish_request(tested)
        target = publish["publishEvidence"]["target"]
        log = self.api.log[:]
        with self.assertRaises(play.Rejected):
            self.run_adapter({**publish, "publishEvidence": {**publish["publishEvidence"],
                             "target": {**target, "installedCertificateSha256": "e" * 64}}})
        self.assertEqual(self.api.log, log)
        result = self.run_adapter(publish)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(self.writes(), [("upload",), ("update", "internal"), ("commit", False),
                                         ("update", "production"), ("commit", True)])
        self.assertEqual(set(self.api.store["tracks"]), {"internal", "production"})
        self.assertEqual(self.run_adapter(publish, submit=False), result)
        receipt = json.loads(result["receipt"])
        self.assertEqual((receipt["sha256"], receipt["versionCode"], receipt["previousKey"]),
                         (self.digest, 123, tested["key"]))

    def test_lost_upload_and_commit_responses_reconcile_once(self):
        self.api.lost_upload = self.api.lost_commit = True
        upload = self.request("upload")
        self.assertEqual(self.run_adapter(upload)["state"], "pending")
        uploaded = self.run_adapter(upload, submit=False)
        self.assertEqual(uploaded["state"], "succeeded")
        beta = self.request("beta", uploaded)
        self.assertEqual(self.run_adapter(beta)["state"], "pending")
        log = self.api.log[:]
        self.assertEqual(self.run_adapter(beta, submit=False),
                         {"key": beta["key"], "state": "pending", "reason": "provider-write-required"})
        self.assertEqual(self.run_adapter(beta)["state"], "pending")
        self.assertEqual(self.api.log, log)
        self.assertEqual(self.run_adapter(beta, submit=False, reconcile=True)["state"], "succeeded")
        self.assertEqual([event[0] for event in self.api.log[len(log):]], ["insert", "delete"])
        self.assertEqual(self.writes(), [("upload",), ("update", "internal"), ("commit", False)])

    def test_unknown_commit_with_open_edit_never_reads_uncommitted_as_released(self):
        self.api.reject_commit = True
        uploaded = self.run_adapter(self.request("upload"))
        beta = self.request("beta", uploaded)
        self.assertEqual(self.run_adapter(beta)["state"], "pending")
        log = self.api.log[:]
        self.assertEqual(self.run_adapter(beta, submit=False)["state"], "pending")
        self.assertEqual(self.run_adapter(beta, submit=False, reconcile=True)["state"], "pending")
        self.assertEqual(self.run_adapter(beta)["state"], "pending")
        self.assertEqual(self.api.log, log)
        self.assertEqual(self.api.store["tracks"], {})

    def test_commit_acknowledgment_is_insufficient_until_exact_track_and_bytes_observed(self):
        uploaded = self.run_adapter(self.request("upload"))
        self.api.commit_pending = True
        beta = self.request("beta", uploaded)
        staged = {"status": "draft", "name": play.release_for(beta["key"], 123)["name"],
                  "versionCodes": ["123"]}
        self.assertEqual(self.run_adapter(beta)["state"], "pending")
        self.api.store = {"bundles": [{"sha256": self.digest, "versionCode": 123}],
                          "tracks": {"internal": {"track": "internal", "releases": [staged]}}}
        self.assertEqual(self.run_adapter(beta, submit=False, reconcile=True)["state"], "pending")
        staged["status"] = "completed"
        self.api.store["bundles"][0]["sha256"] = "f" * 64
        self.assertEqual(self.run_adapter(beta, submit=False, reconcile=True)["state"], "pending")
        self.api.store["bundles"][0]["sha256"] = self.digest
        self.assertEqual(self.run_adapter(beta, submit=False, reconcile=True)["state"], "succeeded")
        self.assertEqual(self.writes(), [("upload",), ("update", "internal"), ("commit", False)])

    def test_mismatched_upload_acknowledgment_remains_blocked(self):
        self.api.wrong_sha = True
        upload = self.request("upload")
        result = self.run_adapter(upload)
        self.assertEqual(result, {"state": "pending", "key": upload["key"]})
        self.assertEqual(self.run_adapter(upload, submit=False), result)
        self.assertEqual(self.writes(), [("upload",)])

    def test_lost_insert_and_different_artifact_remain_pending(self):
        self.api.fail_insert = True
        upload = self.request("upload")
        self.assertEqual(self.run_adapter(upload)["state"], "pending")
        self.assertEqual(self.run_adapter(upload, submit=False)["state"], "pending")
        self.assertEqual(self.run_adapter(upload)["state"], "pending")
        self.assertEqual(self.run_adapter(self.request("upload", digest="e" * 64), submit=False)["state"], "pending")
        self.assertEqual(self.api.log, [("insert",)])

    def test_reentrant_release_is_blocked_until_the_current_process_finishes(self):
        upload = self.request("upload")
        with play.ledger(self.config):
            with self.assertRaises(BlockingIOError):
                self.run_adapter(upload)
        self.assertEqual(self.api.log, [])
        self.assertEqual(self.run_adapter(upload)["state"], "succeeded")
        self.assertEqual(self.writes(), [("upload",)])

    def test_publish_does_not_update_a_track_when_the_exact_beta_has_disappeared(self):
        uploaded = self.run_adapter(self.request("upload"))
        tested = self.run_adapter(self.request("beta", uploaded))
        self.api.store["tracks"].clear()
        self.assertEqual(self.run_adapter(self.publish_request(tested))["state"], "pending")
        self.assertEqual(self.writes(), [("upload",), ("update", "internal"), ("commit", False)])

    def test_rejects_tampering_sandbox_and_wrong_prior_stage(self):
        upload = self.request("upload")
        for change in ({"mode": "sandbox"}, {"platform": "ios"}, {"destination": "other"},
                       {"bundleId": "other.app"}, {"certificateSha256": "f" * 64}, {"key": "f" * 64}):
            with self.subTest(change=change), self.assertRaises(play.Rejected):
                self.run_adapter({**upload, **change})
        self.assertEqual(self.api.log, [])
        uploaded = self.run_adapter(upload)
        beta = self.request("beta", uploaded)
        for change in ({"previousKey": "f" * 64}, {"prerequisite": "f" * 64}):
            with self.assertRaises(play.Rejected):
                self.run_adapter({**beta, **change})
        self.artifact.write_bytes(b"changed")
        with self.assertRaises(play.Rejected):
            self.run_adapter(beta)
        self.assertEqual(self.writes(), [("upload",)])

    def test_play_commit_fails_if_already_in_review_and_requests_do_not_redirect(self):
        client = play.Play.__new__(play.Play)
        client.session = MagicMock()
        client.edits = "/androidpublisher/v3/applications/example.app/edits"
        response = client.session.request.return_value.__enter__.return_value
        response.status_code = 302
        with self.assertRaises(play.PlayError) as raised:
            client.commit("987", send_for_review=True)
        self.assertEqual(raised.exception.status, 302)
        client.session.request.assert_called_once_with(
            "POST", play.API + client.edits + "/987:commit", timeout=30, allow_redirects=False, stream=True,
            params={"changesNotSentForReview": "false", "changesInReviewBehavior": "ERROR_IF_IN_REVIEW"},
        )
        client.session.request.side_effect = RuntimeError("DO_NOT_PRINT")
        with self.assertRaises(play.PlayError) as transport_error:
            client.commit("987", send_for_review=True)
        self.assertNotIn("DO_NOT_PRINT", str(transport_error.exception))

    def test_unconfigured_executable_rejects_with_fixed_error(self):
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), "submit", "DO_NOT_PRINT", "DO_NOT_PRINT"],
                                capture_output=True, text=True, env={"PATH": os.defpath})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "AppLoop Google Play adapter rejected the operation.\n")


if __name__ == "__main__":
    unittest.main()

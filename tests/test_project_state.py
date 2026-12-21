import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from apploop import project_state as state


class ProjectStateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.home = self.base / "home"
        self.root = self.home / hashlib.sha256(os.fsencode(self.project)).hexdigest()

    def write(self, relative, record):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def run_record(self, run_id, outcome, **changes):
        report = {"outcome": outcome, "cleanup": "complete", "exitCode": int(outcome != "passed"),
                  "scenario": "westie-lesson", "runId": run_id, **changes}
        return self.write(f"{run_id}/state.json", {
            "runId": run_id, "state": outcome, "params": {"scenario": "westie-lesson"}, "report": report,
        })

    def snapshot(self, profile="core"):
        return state.project_state(self.project, self.home, profile)

    def test_empty_workspace_is_read_only(self):
        value = self.snapshot()
        self.assertEqual(value, self.snapshot())
        self.assertEqual(value["scope"], "tool_only")
        self.assertEqual(value["nextAction"]["kind"], "initialize_project")
        self.assertFalse(self.home.exists())
        self.assertEqual(list(self.project.iterdir()), [])

    def test_handoff_keeps_original_coordinates_and_filters_raw_evidence(self):
        baseline = "a" * 32
        file = self.run_record(
            baseline, "failed", failure={"code": "ui_assertion", "step": 11, "message": "private log"},
            assertions=[
                *({"passed": True} for _ in range(11)),
                {"passed": False, "message": "/private/internal/log"},
            ],
            unverified=["physical_device", "offline_persistence", "/private/internal/path"],
            artifacts=[{"id": "secret-approval-token"}],
        )
        report = self.snapshot()
        item, = report["open"]
        self.assertEqual(item["runId"], baseline)
        self.assertEqual(item["scenario"], "westie-lesson")
        self.assertEqual(item["failure"], {"code": "UI_ASSERTION", "step": 11, "assertionIndex": 12})
        self.assertEqual(item["nextAction"], {"kind": "inspect_failure", "actor": "agent"})
        self.assertEqual(item["unverified"], ["offline_persistence", "physical_device"])
        serialized = json.dumps(report)
        for private in ("private log", "/private", "secret-approval-token"):
            self.assertNotIn(private, serialized)
        self.assertEqual(report, self.snapshot())
        self.assertEqual([entry.name for entry in file.parent.iterdir()], ["state.json"])

    def test_only_clean_comparable_pass_closes_linked_failure(self):
        baseline = "a" * 32
        self.run_record(baseline, "failed", failure={"code": "SECRET_TOKEN", "step": 3})
        self.run_record("b" * 32, "passed", parentRun=baseline)
        self.assertEqual(self.snapshot()["open"][0]["failure"]["code"], "UNKNOWN_FAILURE")
        self.run_record("c" * 32, "passed", parentRun=baseline, fixCheck={
            "regressionCleared": False, "reason": "RERUN_PASSED",
        })
        self.assertEqual([item["runId"] for item in self.snapshot()["open"]], [baseline])
        self.run_record("d" * 32, "passed", parentRun=baseline, cleanup="failed", fixCheck={
            "regressionCleared": True, "reason": "REGRESSION_CLEARED",
        })
        self.assertIn(baseline, [item["runId"] for item in self.snapshot()["open"]])
        self.run_record("e" * 32, "passed", parentRun=baseline, fixCheck={
            "regressionCleared": True, "reason": "REGRESSION_CLEARED",
        })
        result = self.snapshot()
        # A verdict alone cannot conceal a failure when its supporting inputs are absent.
        self.assertIn(baseline, [item["runId"] for item in result["open"]])
        accepted = next(item for item in result["recent"] if item["runId"] == "e" * 32)
        self.assertTrue(accepted["scenarioPassed"])
        self.assertFalse(accepted["fixCheck"]["regressionCleared"])
        self.assertEqual(accepted["fixCheck"]["reason"], "INCOMPLETE_EVIDENCE")

    def test_config_alone_is_not_an_application(self):
        smoke = self.project / ".apploop" / "smoke"
        smoke.mkdir(parents=True)
        (smoke / "demo.json").write_text("{}")
        self.assertEqual(self.snapshot()["nextAction"]["kind"], "initialize_project")

    def test_profile_restricts_reads_before_opening_source(self):
        session, job, delivery = "b" * 32, "c" * 32, "d" * 64
        self.write(f"sessions/{session}/state.json", {
            "session": {"id": session, "state": "running", "cleanup": "pending",
                        "expiresAt": time.time() - 1, "name": "private session name"},
        })
        self.write(f"runner-routes/{job}.json", {"projectId": "private-project", "profile": "private-route"})
        self.write(f"delivery/{delivery}/state.json", {
            "deliveryId": delivery, "verification": {"outcome": "passed", "report": "private-report"},
            "completed": {}, "approvals": {"sign": {"approvedAt": 1, "digest": "private-digest"}},
        })
        with patch.object(state, "_source", side_effect=AssertionError("unavailable source was read")):
            core = self.snapshot("core")
        for hidden_source in ("sessions", "runnerJobs", "deliveries"):
            self.assertNotIn(hidden_source, core)
        visible = self.snapshot("all")
        self.assertEqual(visible["sessions"][0]["status"], "stale")
        self.assertEqual(visible["runnerJobs"][0]["status"], "unknown")
        self.assertEqual(visible["deliveries"][0]["approvalStatus"], "expired")
        self.assertNotIn("private-", json.dumps(visible))
        self.assertNotIn("private session", json.dumps(visible))
        self.assertNotIn("runnerJobs", self.snapshot("ios"))
        self.assertNotIn("sessions", self.snapshot("runner"))

    def test_pending_delivery_never_calls_adapter_or_implies_approval(self):
        from apploop.delivery import _operation_key
        delivery_id = "f" * 64
        record = {"deliveryId": delivery_id, "verification": {"outcome": "passed"},
                  "mode": "production", "platform": "ios", "destination": "private",
                  "bundleId": "app.example", "completed": {"sign": {"sha256": "d" * 64}},
                  "approvals": {"upload": {"approvedAt": 1}}}
        self.write(f"delivery/{delivery_id}/state.json", record)
        key = _operation_key(record, "upload")
        journal = self.write(f"delivery/operations/{key}.json", {"attempted": True})
        before = journal.read_bytes()
        with patch("apploop.delivery.adapter_command", side_effect=AssertionError("provider contacted")):
            reply = self.snapshot("delivery")
        self.assertEqual(reply["deliveries"][0]["status"], "reconcile")
        self.assertEqual(reply["deliveries"][0]["approvalStatus"], "expired")
        self.assertEqual(reply["nextAction"]["actor"], "operator")
        self.assertEqual(before, journal.read_bytes())
        self.assertNotIn("private", json.dumps(reply))

    def test_busy_and_interrupted_workers_are_observed_without_recovery(self):
        run_id = "a" * 32
        record = self.write(f"{run_id}/state.json", {
            "runId": run_id, "state": "running", "params": {"scenario": "westie-lesson"},
        })
        lock = record.parent / "worker.lock"
        engine_lock = self.root / ".lock"
        initial = record.read_bytes()
        with lock.open("w") as worker, engine_lock.open("w") as engine:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(engine, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.snapshot()
            self.assertEqual(result["active"][0]["status"], "active")
            self.assertEqual(result["blockers"][0]["status"], "busy")
        self.assertEqual(self.snapshot()["active"][0]["status"], "stale")
        self.assertEqual(initial, record.read_bytes())

    def test_corrupt_oversized_and_symlink_records_are_bounded(self):
        outside = self.base / "outside"
        outside.mkdir()
        self.root.mkdir(parents=True)
        (self.root / ("a" * 32)).symlink_to(outside, target_is_directory=True)
        target = self.write("b" * 32 + "/state.json", {"runId": "b" * 32})
        target.write_bytes(b" " * (state._FILE_LIMIT + 1))
        self.write("c" * 32 + "/state.json", None)
        fifo = target.parent / "pipe"
        os.mkfifo(fifo)
        target = self.write("d" * 32 + "/state.json", {})
        target.unlink()
        target.symlink_to(fifo)
        result = self.snapshot()
        self.assertEqual(result["recent"], [])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["blockers"], [{
            "source": "runs", "status": "corrupt", "nextAction": {"kind": "inspect_local_state", "actor": "agent"},
        }])

    def test_scan_and_output_limits_are_reported(self):
        for number in range(25):
            self.run_record(f"{number:032x}", "failed")
        result = self.snapshot()
        self.assertEqual(len(result["open"]), 20)
        self.assertEqual(len(result["recent"]), 20)
        self.assertTrue(result["truncated"])
        with patch.object(state, "_SCAN_LIMIT", 2):
            partial = self.snapshot()
        self.assertLessEqual(len(partial["recent"]), 2)
        self.assertTrue(partial["truncated"])

    def test_multiple_schemes_require_explicit_selection(self):
        schemes = self.project / "Westie.xcodeproj" / "xcshareddata" / "xcschemes"
        schemes.mkdir(parents=True)
        (schemes / "App.xcscheme").touch()
        self.assertEqual(self.snapshot()["scope"], "project")
        (schemes / "Tests.xcscheme").touch()
        result = self.snapshot()
        self.assertEqual(result["readiness"]["develop"], "selection_required")
        self.assertEqual(result["nextAction"]["kind"], "select_target")


if __name__ == "__main__":
    unittest.main()

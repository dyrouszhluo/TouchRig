import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apploop.extension_api import Fault
from apploop.mac_runner import (
    _send,
    admin_root,
    handle,
    map_failure_code,
    sanitize_evidence,
    sanitize_failure,
    write_json,
)
from apploop.mac_runner_receiver import _dispatch, _evidence, _summary


FIXTURE = Path(__file__).resolve().parents[1] / "integration/mac_runner/receiver-fixture"
VALID_ASSERTION_ID = "a" * 64


class MacRunnerSummaryTests(unittest.TestCase):
    def test_real_smoke_ui_assertion_failure_mapping_and_index(self):
        assertions = [{"name": "foreground UI", "passed": True, "message": "ok"}]
        for step in range(1, 11):
            assertions.append({"name": f"step {step} visible", "passed": True, "message": "ok"})
        assertions.append({
            "name": "step 11 visible",
            "passed": False,
            "message": "Secret /Users/dev/private/file.swift",
            "details": {"path": "/Users/dev/private"},
        })
        report = {
            "exitCode": 1,
            "cleanup": "complete",
            "failure": {
                "code": "ui_assertion",
                "step": 11,
                "message": "Configured UI condition was not met at /Users/dev/private",
            },
            "assertions": assertions,
        }
        outcome, code, cleanup, reason, kept, count, truncated, failure = _evidence(report)
        self.assertEqual((outcome, code, cleanup), ("failed", 1, "complete"))
        self.assertEqual(reason, "UI_ASSERTION")
        self.assertEqual(len(kept), 12)
        self.assertEqual(kept[-1], {"index": 12, "passed": False})
        self.assertEqual(count, 12)
        self.assertFalse(truncated)
        self.assertEqual(failure, {"code": "UI_ASSERTION", "step": 11, "assertionIndex": 12})
        serialized = json.dumps({"reason": reason, "kept": kept, "failure": failure})
        self.assertNotIn("/Users/dev", serialized)
        self.assertNotIn("Configured UI condition", serialized)

    def test_closed_safe_code_mapping_rejects_unknown_reasons(self):
        self.assertEqual(map_failure_code("ui_assertion"), "UI_ASSERTION")
        self.assertEqual(map_failure_code("build_failed"), "BUILD_FAILED")
        self.assertEqual(map_failure_code("APP_CRASHED"), "APP_CRASHED")
        self.assertEqual(map_failure_code("APP_EXITED"), "APP_EXITED")
        self.assertEqual(map_failure_code("RUNNER_SLOT_BUSY"), "RUNNER_SLOT_BUSY")
        self.assertEqual(map_failure_code("ASSERTION_FAILED"), "ASSERTION_FAILED")
        for unknown in ("UNKNOWN_CUSTOM_CODE", "arbitrary_text", "/tmp/secret", "", None, 42):
            self.assertIsNone(map_failure_code(unknown))

    def test_first_failing_index_beyond_100_and_assertion_id_validation(self):
        assertions = [{"passed": True} for _ in range(111)]
        assertions.append({"passed": False, "assertionId": VALID_ASSERTION_ID, "message": "secret"})
        assertions.extend({"passed": True} for _ in range(13))
        report = {
            "exitCode": 1,
            "cleanup": "complete",
            "failure": {"code": "ui_assertion", "step": 111},
            "assertions": assertions,
        }
        _, _, _, reason, kept, count, truncated, failure = _evidence(report)
        self.assertEqual(reason, "UI_ASSERTION")
        self.assertEqual(len(kept), 100)
        self.assertEqual(count, 125)
        self.assertTrue(truncated)
        self.assertEqual(failure, {
            "code": "UI_ASSERTION",
            "step": 111,
            "assertionIndex": 112,
            "assertionId": VALID_ASSERTION_ID,
        })

        for bad_id in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, "/path/to/id", 123, None):
            sanitized = sanitize_failure({"code": "ui_assertion", "assertionId": bad_id})
            self.assertEqual(sanitized, {"code": "UI_ASSERTION"})

    def test_crash_details_preserved_safely_without_paths_or_messages(self):
        report = {
            "exitCode": 4,
            "cleanup": "complete",
            "failure": {
                "code": "APP_CRASHED",
                "step": 3,
                "message": "Simulator app crashed at /Users/dev/App.swift:42",
                "crash": {
                    "signal": "SIGABRT",
                    "exception": "EXC_CRASH",
                    "architecture": "arm64",
                    "symbolication": "matched",
                    "frames": [{"file": "/Users/dev/App.swift", "line": 42, "symbol": "secretFn"}],
                    "rawPath": "/Library/Logs/DiagnosticReports/App.ips",
                },
            },
            "assertions": [{"passed": True}],
        }
        _, _, _, reason, _, _, _, failure = _evidence(report)
        self.assertEqual(reason, "APP_CRASHED")
        self.assertEqual(failure, {
            "code": "APP_CRASHED",
            "step": 3,
            "crash": {
                "signal": "SIGABRT",
                "exception": "EXC_CRASH",
                "architecture": "arm64",
                "symbolication": "matched",
                "frameCount": 1,
            },
        })
        serialized = json.dumps(failure)
        self.assertNotIn("App.swift", serialized)
        self.assertNotIn("secretFn", serialized)
        self.assertNotIn("DiagnosticReports", serialized)

        # Non-crash failure codes must not attach crash details.
        non_crash = sanitize_failure({"code": "APP_EXITED", "crash": {"signal": "SIGABRT"}})
        self.assertEqual(non_crash, {"code": "APP_EXITED"})

    def test_client_sanitizes_malformed_and_legacy_peer_evidence(self):
        job_id = "0" * 32
        # Malformed / leaky peer payload
        leaky_payload = {
            "version": 1,
            "result": {
                "jobId": job_id,
                "state": "failed",
                "exitCode": 1,
                "rawLog": "/Users/private/not-for-client",
                "evidence": {
                    "outcome": "failed",
                    "exitCode": 1,
                    "cleanup": "complete",
                    "failureCode": "CUSTOM_SECRET_LEAK",
                    "assertions": [
                        {"index": 1, "passed": True, "message": "/secret/path"},
                        {"index": True, "passed": False, "assertionId": "INVALID"},
                        "not-a-dict",
                    ],
                    "assertionCount": True,
                    "truncated": "yes",
                    "failure": {
                        "code": "ui_assertion",
                        "step": True,
                        "assertionIndex": -1,
                        "assertionId": VALID_ASSERTION_ID,
                        "message": "raw secret message",
                        "path": "/Users/secret",
                    },
                    "extra": "should-be-dropped",
                },
            },
        }
        raw = json.dumps(leaky_payload).encode("utf-8")
        with patch("apploop.mac_runner.bounded_command", return_value=(0, raw)):
            result = _send(["/unused"], Path("/tmp"), "runner_report", {"jobId": job_id})
        self.assertNotIn("rawLog", result)
        evidence = result["evidence"]
        self.assertEqual(evidence["failureCode"], "UI_ASSERTION")
        self.assertEqual(evidence["assertions"], [
            {"index": 1, "passed": True},
            {"index": 2, "passed": False},
        ])
        self.assertEqual(evidence["assertionCount"], 2)
        self.assertFalse(evidence["truncated"])
        self.assertEqual(evidence["failure"], {
            "code": "UI_ASSERTION",
            "assertionIndex": 2,
            "assertionId": VALID_ASSERTION_ID,
        })
        serialized = json.dumps(evidence)
        self.assertNotIn("CUSTOM_SECRET_LEAK", serialized)
        self.assertNotIn("/secret/path", serialized)
        self.assertNotIn("raw secret message", serialized)
        self.assertNotIn("should-be-dropped", serialized)

        # Legacy peer payload without failure / assertionCount / truncated
        legacy_payload = {
            "version": 1,
            "result": {
                "jobId": job_id,
                "state": "passed",
                "exitCode": 0,
                "evidence": {
                    "outcome": "passed",
                    "exitCode": 0,
                    "cleanup": "complete",
                    "failureCode": None,
                    "assertions": [{"index": 1, "passed": True}],
                },
            },
        }
        raw_legacy = json.dumps(legacy_payload).encode("utf-8")
        with patch("apploop.mac_runner.bounded_command", return_value=(0, raw_legacy)):
            legacy_result = _send(["/unused"], Path("/tmp"), "runner_report", {"jobId": job_id})
        self.assertEqual(legacy_result["evidence"], {
            "outcome": "passed",
            "exitCode": 0,
            "cleanup": "complete",
            "failureCode": None,
            "assertions": [{"index": 1, "passed": True}],
            "assertionCount": 1,
            "truncated": False,
        })

        # Non-dict evidence must be rejected with generic transport fault
        bad_payload = json.dumps({
            "version": 1,
            "result": {"jobId": job_id, "evidence": "not-a-dict"},
        }).encode("utf-8")
        with patch("apploop.mac_runner.bounded_command", return_value=(0, bad_payload)):
            with self.assertRaises(Fault) as fault:
                _send(["/unused"], Path("/tmp"), "runner_report", {"jobId": job_id})
        self.assertEqual(fault.exception.code, "RUNNER_TRANSPORT_UNAVAILABLE")

    def test_closed_diagnostics_and_inconsistent_success(self):
        self.assertEqual(sanitize_failure({"code": "APP_CRASHED", "crash": {
            "signal": "SIGPRIVATE", "exception": "EXC_SECRET"}}), {"code": "APP_CRASHED"})
        raw = {"outcome": "passed", "exitCode": 0, "cleanup": "complete", "assertions": [{"passed": True}]}
        for patch_fields in ({"exitCode": False}, {"outcome": []}, {"assertions": [{"passed": False}]},
                             {"assertions": []}, {"cleanup": "incomplete"}):
            with self.subTest(patch_fields=patch_fields):
                self.assertEqual(sanitize_evidence({**raw, **patch_fields})["exitCode"], 4)
        self.assertEqual(_evidence({"exitCode": []})[1], 4)

    def test_legacy_job_json_summary_backwards_compatible(self):
        legacy_job = {
            "jobId": "1" * 32,
            "submission": {
                "projectId": "demo",
                "profile": "preview",
                "commit": "a" * 40,
                "scenario": "offline-check",
                "requestId": "req-1",
            },
            "state": "failed",
            "updatedAt": 1234.5,
            "cancelRequested": False,
            "evidence": {
                "outcome": "failed",
                "exitCode": 1,
                "cleanup": "complete",
                "failureCode": "ui_assertion",
                "assertions": [{"index": 1, "passed": True}, {"index": 2, "passed": False}],
            },
        }
        summary = _summary(legacy_job, report=True)
        self.assertEqual(summary["evidence"]["failureCode"], "UI_ASSERTION")
        self.assertEqual(summary["evidence"]["assertionCount"], 2)
        self.assertFalse(summary["evidence"]["truncated"])
        self.assertEqual(summary["evidence"]["failure"], {
            "code": "UI_ASSERTION",
            "assertionIndex": 2,
        })

    def test_end_to_end_receiver_and_client_smoke_failure_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            with patch.dict(os.environ, HOME=str(directory)):
                project = directory / "project"
                project.mkdir()
                subprocess.check_call(["/usr/bin/git", "init", "--quiet"], cwd=project)
                (project / "code.txt").write_text("reviewed\n")
                subprocess.check_call(["/usr/bin/git", "add", "code.txt"], cwd=project)
                subprocess.check_call(
                    ["/usr/bin/git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                     "commit", "--quiet", "-m", "Reviewed"],
                    cwd=project,
                )
                commit = subprocess.check_output(
                    ["/usr/bin/git", "rev-parse", "HEAD"], cwd=project, text=True
                ).strip()
                bare = directory / "approved.git"
                subprocess.check_call(
                    ["/usr/bin/git", "clone", "--quiet", "--bare", str(project), str(bare)],
                    cwd=project,
                )
                root = admin_root()
                home = directory / "app-home"
                receiver_cfg = {"version": 1, "projects": {"demo": {
                    "repository": str(bare),
                    "profiles": {"preview": {
                        "scenarios": ["ios-smoke"], "resources": ["runner"], "commits": [commit],
                    }},
                }}}
                write_json(root / "receiver.json", receiver_cfg)
                write_json(root / "client.json", {"version": 1, "projects": {"demo": {
                    "path": str(project),
                    "profiles": {"preview": {
                        "transport": "local", "trust": "local-only", "launcher": str(FIXTURE),
                    }},
                }}})
                args = {
                    "projectId": "demo", "profile": "preview", "commit": commit,
                    "scenario": "ios-smoke", "requestId": "smoke-fail-1",
                }
                original_popen = subprocess.Popen
                workers = []

                def start(command, **kwargs):
                    injected = (
                        "from apploop import runner\n"
                        "def fake_smoke(*_a, **_kw):\n"
                        "    assertions = [{'name': 'foreground UI', 'passed': True}]\n"
                        "    assertions += [{'name': f'step {i}', 'passed': True} for i in range(1, 11)]\n"
                        f"    assertions.append({{'name': 'step 11', 'passed': False, 'assertionId': {VALID_ASSERTION_ID!r}, 'message': '/secret/path'}})\n"
                        "    return {\n"
                        "        'exitCode': 1,\n"
                        "        'cleanup': 'complete',\n"
                        "        'failure': {'code': 'ui_assertion', 'step': 11, 'message': 'raw /secret/path'},\n"
                        "        'assertions': assertions,\n"
                        "    }\n"
                        "runner.execute = fake_smoke\n"
                    )
                    command = list(command)
                    before, worker = command[3].split("from apploop.mac_runner_receiver", maxsplit=1)
                    command[3] = before + "\n" + injected + "from apploop.mac_runner_receiver" + worker
                    proc = original_popen(command, **kwargs)
                    workers.append(proc)
                    return proc

                with patch("apploop.mac_runner_receiver.subprocess.Popen", side_effect=start):
                    submitted = _dispatch(root, receiver_cfg, "runner_submit", args)
                job_id = submitted["jobId"]
                write_json(home / "runner-routes" / (job_id + ".json"), {
                    "projectId": "demo", "profile": "preview",
                })
                try:
                    deadline = time.monotonic() + 10
                    report = None
                    while time.monotonic() < deadline:
                        res = handle("runner_report", {"jobId": job_id}, project, home)
                        if res["evidence"] is not None:
                            report = res
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(report, "Worker did not finish")
                    self.assertEqual((report["state"], report["exitCode"], report["cleanup"]), ("failed", 1, "complete"))
                    ev = report["evidence"]
                    self.assertEqual(ev["failureCode"], "UI_ASSERTION")
                    self.assertEqual(ev["assertionCount"], 12)
                    self.assertFalse(ev["truncated"])
                    self.assertEqual(ev["failure"], {
                        "code": "UI_ASSERTION",
                        "step": 11,
                        "assertionIndex": 12,
                        "assertionId": VALID_ASSERTION_ID,
                    })
                    self.assertNotIn("/secret/path", json.dumps(report))
                finally:
                    for proc in workers:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait(timeout=5)

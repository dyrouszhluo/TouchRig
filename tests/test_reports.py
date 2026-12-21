"""Unit tests for apploop.reports."""

from __future__ import annotations

import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from apploop.reports import junit, redact, write_events


class TestRedact(unittest.TestCase):
    def test_redacts_sensitive_strings_recursively(self) -> None:
        sample = {
            "path": "/Users/alice/projects/AppLoop/App.swift:42:10: error: missing return",
            "linux_path": "/home/bob/work/main.py",
            "win_path": r"C:\Users\carol\src\app.swift",
            "tmp_path": "/private/var/folders/ab/cdef123456/T/run.log",
            "auth": "Authorization: Bearer supersecret_token_12345",
            "basic": "Basic dXNlcjpwYXNzMTIzNDU=",
            "url": "https://admin:hunter2@127.0.0.1:8080/login",
            "kv": "api_key=abc123456789 password='mySecretPassword!'",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            "gh": "ghp_1234567890abcdef1234567890abcdef1234",
            "sk": "sk-live_1234567890abcdef1234",
            "pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
            "email": "Contact alice.dev+ci@example.org for access",
            "nested": [
                {"password": "raw-password-value", "token": "tok-xyz"},
                ("bearer another_secret_token_999",),
            ],
        }
        out = redact(sample)
        self.assertIsInstance(out, dict)
        self.assertEqual(
            out["path"],
            "/Users/[REDACTED]/projects/AppLoop/App.swift:42:10: error: missing return",
        )
        self.assertEqual(out["linux_path"], "/home/[REDACTED]/work/main.py")
        self.assertEqual(out["win_path"], r"C:\Users\[REDACTED]\src\app.swift")
        self.assertEqual(out["tmp_path"], "[REDACTED_TMP]/T/run.log")
        self.assertNotIn("supersecret_token_12345", out["auth"])
        self.assertNotIn("dXNlcjpwYXNzMTIzNDU=", out["basic"])
        self.assertEqual(out["url"], "https://[REDACTED]@127.0.0.1:8080/login")
        self.assertNotIn("abc123456789", out["kv"])
        self.assertNotIn("mySecretPassword!", out["kv"])
        self.assertEqual(out["jwt"], "[REDACTED_JWT]")
        self.assertEqual(out["gh"], "[REDACTED_SECRET]")
        self.assertEqual(out["sk"], "[REDACTED_SECRET]")
        self.assertEqual(out["pem"], "[REDACTED_KEY]")
        self.assertEqual(out["email"], "Contact [REDACTED_EMAIL] for access")
        self.assertEqual(out["nested"][0]["password"], "[REDACTED]")
        self.assertEqual(out["nested"][0]["token"], "[REDACTED]")
        self.assertIsInstance(out["nested"][1], tuple)
        self.assertNotIn("another_secret_token_999", out["nested"][1][0])

    def test_preserves_build_errors_identifiers_hashes_and_types(self) -> None:
        sha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        report = {
            "scenario": "scan-login",
            "tool": "apploop_scenario_run",
            "bundleId": "dev.apploop.scanlogin",
            "commit": "fa061de",
            "digest": sha256,
            "exitCode": 1,
            "passed": False,
            "duration": 1.25,
            "failure": None,
            "buildError": "Sources/LoginView.swift:42:15: error: value of type 'String' has no member 'foo'",
            "tags": {"ios", "sim"},
        }
        out = redact(report)
        self.assertEqual(out, report)
        self.assertIs(type(out["exitCode"]), int)
        self.assertIs(type(out["passed"]), bool)
        self.assertIs(type(out["duration"]), float)
        self.assertIsNone(out["failure"])
        self.assertIsInstance(out["tags"], set)


class TestJUnit(unittest.TestCase):
    def test_passed_report(self) -> None:
        xml_str = junit(
            {
                "scenario": "scan-success",
                "outcome": "passed",
                "exitCode": 0,
                "cleanup": "complete",
                "failure": None,
                "assertions": [
                    {"name": "logged-in-visible", "passed": True, "message": "ok"}
                ],
                "runId": "run-1",
            }
        )
        root = ET.fromstring(xml_str)
        self.assertEqual(root.tag, "testsuite")
        self.assertEqual(root.attrib["name"], "scan-success")
        self.assertEqual(root.attrib["tests"], "1")
        self.assertEqual(root.attrib["failures"], "0")
        self.assertEqual(root.attrib["errors"], "0")
        self.assertEqual(root.attrib["skipped"], "0")

    def test_outcome_and_exit_code_mapping(self) -> None:
        cases = [
            (
                {
                    "scenario": "scan-login",
                    "outcome": "failed",
                    "exitCode": 1,
                    "cleanup": "complete",
                    "failure": {"code": "ASSERT", "message": "stuck loading", "step": 3},
                    "assertions": [
                        {"name": "retry-visible", "passed": False, "message": "missing retryButton"}
                    ],
                },
                ("1", "0", "0"),
                "failure",
            ),
            (
                {
                    "scenario": "bad-config",
                    "outcome": "error",
                    "exitCode": 2,
                    "cleanup": "complete",
                    "failure": {"code": "CONFIG", "message": "invalid scheme", "step": 0},
                    "assertions": [],
                },
                ("0", "1", "0"),
                "error",
            ),
            (
                {
                    "scenario": "no-sim",
                    "outcome": "error",
                    "exitCode": 3,
                    "cleanup": "complete",
                    "failure": {"code": "CAPABILITY", "message": "simctl unavailable", "step": 0},
                    "assertions": [],
                },
                ("0", "1", "0"),
                "error",
            ),
            (
                {
                    "scenario": "cleanup-fail",
                    "outcome": "error",
                    "exitCode": 4,
                    "cleanup": "failed",
                    "failure": {"code": "EXEC", "message": "crash", "step": 2},
                    "assertions": [],
                },
                ("0", "1", "0"),
                "error",
            ),
            (
                {
                    "scenario": "scan-blank",
                    "outcome": "cancelled",
                    "exitCode": 5,
                    "cleanup": "complete",
                    "failure": None,
                    "assertions": [],
                },
                ("0", "0", "1"),
                "skipped",
            ),
        ]
        for report, (exp_fail, exp_err, exp_skip), child_tag in cases:
            root = ET.fromstring(junit(report))
            self.assertEqual(
                (root.attrib["failures"], root.attrib["errors"], root.attrib["skipped"]),
                (exp_fail, exp_err, exp_skip),
            )
            self.assertIsNotNone(root.find(f"testcase/{child_tag}"))

    def test_valid_xml_with_bad_strings_and_redaction(self) -> None:
        bad = "bad\x00\x07\x0b\x1f<>&\"']]> /Users/alice/secret.txt user@example.com Bearer tok_1234567890"
        xml_str = junit(
            {
                "scenario": "bad\x00name",
                "outcome": "failed",
                "exitCode": 1,
                "cleanup": "complete",
                "failure": {"code": "ERR\x07", "message": bad, "step": 1},
                "assertions": [{"name": "a\x0b1", "passed": False, "message": bad}],
            }
        )
        root = ET.fromstring(xml_str)
        self.assertEqual(root.attrib["name"], "badname")
        self.assertNotIn("alice", xml_str)
        self.assertNotIn("user@example.com", xml_str)
        self.assertNotIn("tok_1234567890", xml_str)


class TestWriteEvents(unittest.TestCase):
    def test_write_events_jsonl_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "events.jsonl"
            write_events(
                out_path,
                [
                    {"step": 1, "msg": "opened /Users/alice/App.swift", "ok": True},
                    {"step": 2, "authorization": "Bearer secret_token_abcdef", "email": "a@b.com"},
                ],
            )
            lines = out_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            ev1 = json.loads(lines[0])
            ev2 = json.loads(lines[1])
            self.assertEqual(ev1["step"], 1)
            self.assertTrue(ev1["ok"])
            self.assertEqual(ev1["msg"], "opened /Users/[REDACTED]/App.swift")
            self.assertEqual(ev2["authorization"], "[REDACTED]")
            self.assertEqual(ev2["email"], "[REDACTED_EMAIL]")

    def test_write_events_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "empty.jsonl"
            write_events(out_path, [])
            self.assertEqual(out_path.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()

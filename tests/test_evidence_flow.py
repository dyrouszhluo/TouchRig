"""A new host has only the workspace and APPLOOP_HOME, never a previous conversation."""

import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from apploop import acceptance, core, provenance
from apploop.profiles import ProfileEngine

TOOL = Path(__file__).resolve().parents[1] / "bin" / "apploop"


class EvidenceFlow(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()
        self.project = self.base / "App"
        (self.project / "Study.xcodeproj").mkdir(parents=True)
        self.home = self.base / "private"
        env = patch.dict(os.environ, APPLOOP_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.engine = core.Engine(self.project)

    def command(self, *args, code=0):
        result = subprocess.run([TOOL, "--project", self.project, "--json", *args],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def mcp(self, calls, profile="core"):
        msgs = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
        ] + [{"id": index + 2, "method": "tools/call", "params": {"name": "apploop_" + name, "arguments": args}}
             for index, (name, args) in enumerate(calls)]
        wire = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in msgs)
        res = subprocess.run([TOOL, "--project", self.project, "mcp", "serve", "--profile", profile],
                             text=True, capture_output=True, input=wire, timeout=10, check=True)
        return [json.loads(line)["result"]["structuredContent"] for line in res.stdout.splitlines()[1:]]

    def record(self, ident, target, *, parent=None, fixed=False, failed=False, parent_complete=True):
        spec = acceptance.smoke_spec(self.project, {"path": "Study.xcodeproj", "scheme": "Study"},
                                     [("tap", "continue"), ("visible", target)], "auto", False)
        params = {"scenario": "next", "requestId": "request-" + ident, "variant": "fixed", "fresh": True}
        if parent:
            params["parentRun"] = parent
        run = {"runId": ident * 32, "params": params, "state": "running",
               "parentCompleteAtSubmit": parent_complete, "cancelRequests": []}
        (self.engine.root / run["runId"] / "work").mkdir(parents=True)
        report = {
            "outcome": "failed" if failed else "passed", "exitCode": int(failed), "cleanup": "complete",
            "failure": {"code": "ui_assertion", "message": "sensitive log", "step": 2} if failed else None,
            "assertions": [{"name": "step", "step": i, "driver": "in-process", "passed": i != 2 or not failed,
                            "assertionId": acceptance.assertion_id(spec["specDigest"], i)} for i in range(3)],
            "acceptance": spec, "provenance": {
                "version": 1, "status": "measured", "dataBaseline": "disposable-empty",
                "configuration": "Debug-iphonesimulator", "sourceDigest": ("b" if fixed else "a") * 64,
                "appDigest": ident * 64, "envFingerprint": "e" * 64,
            },
        }
        self.engine._finish(run, report)
        return run["report"]

    def test_no_access_side_effects_or_profile_override(self):
        cli = self.command("project", "state", "--profile", "core")
        remote, invalid = self.mcp([("project_state", {}), ("project_state", {"profile": "delivery"})])
        self.assertEqual(cli, remote)
        self.assertEqual(invalid["error"]["code"], "INVALID_ARGUMENTS")
        self.assertNotIn("deliveries", cli)
        self.assertFalse(self.home.exists())
        for profile in ("ios", "android", "runner", "delivery", "all"):
            result = ProfileEngine(self.engine, profile).call("apploop_project_state", {})
            self.assertEqual("deliveries" in result, profile in ("all", "delivery"))
            self.assertEqual("runnerJobs" in result, profile in ("all", "runner"))
        self.assertFalse(self.home.exists())

    def test_weak_pass_fix_replay_and_tampered_record(self):
        a = self.record("a", "meal", failed=True)
        b = self.record("b", "question", parent=a["runId"])
        self.assertEqual(b["fixCheck"]["reason"], "SPEC_CHANGED")
        state, = self.mcp([("project_state", {})])
        self.assertEqual(state["open"][0]["runId"], a["runId"])
        self.assertEqual(state["open"][0]["failure"]["assertionIndex"], 3)
        self.assertNotIn("sensitive log", json.dumps(state))
        self.assertNotIn("meal", json.dumps(state))
        c = self.record("c", "meal", fixed=True, parent=a["runId"])
        self.assertTrue(c["fixCheck"]["regressionCleared"])
        self.assertFalse(self.command("project", "state")["open"])
        params = {"scenario": "next", "variant": "fixed", "requestId": "request-c",
                  "fresh": True, "parentRun": a["runId"]}
        submit, historical = self.mcp([("scenario_run", params), ("run_report", {"runId": c["runId"]})])
        self.assertTrue(submit["replayed"])
        self.assertFalse(submit["fixCheck"]["regressionCleared"])
        self.assertEqual(historical, c)
        junit = self.base / "result.xml"
        retry = self.command("scenario", "run", "next", "--fresh", "--parent-run", a["runId"],
                             "--request-id", params["requestId"], "--require-fix", "--junit", junit, code=1)
        self.assertEqual(retry["fixCheck"]["reason"], "REPLAYED")
        self.assertEqual(ET.parse(junit).getroot().get("failures"), "1")
        self.assertEqual(self.command("run", "report", c["runId"]), c)
        # Corrupt only the stored child assertion, leaving its prior success bit set.
        path = self.engine.root / c["runId"] / "state.json"
        damaged = json.loads(path.read_text())
        damaged["report"]["assertions"][-1]["assertionId"] = "9" * 64
        path.write_text(json.dumps(damaged))
        state = self.command("project", "state")
        self.assertEqual(state["open"][0]["runId"], a["runId"])
        self.assertEqual(state["blockers"][0]["status"], "corrupt")

    def test_refuse_incomplete_parent_and_invalid_gate_before_start(self):
        for args in ([], ["--fresh"], ["--fresh", "--async", "--parent-run", "1" * 32]):
            self.command("scenario", "run", "next", "--require-fix", *args, code=2)
            self.assertFalse(self.home.exists())
        a = self.record("a", "meal", failed=True)
        c = self.record("c", "meal", fixed=True, parent=a["runId"], parent_complete=False)
        self.assertEqual(c["fixCheck"]["reason"], "PARENT_NOT_COMPLETE")

    def test_code_and_product_measurements_are_distinct_from_test_metadata(self):
        cancelled = lambda: False
        source = self.project / "Course.swift"
        source.write_text("let lesson = 1")
        def code():
            return provenance.tree_digest(self.project, source=True, cancelled=cancelled)
        before = code()
        self.assertRegex(before, r"^[0-9a-f]{64}$")
        (self.project / ".apploop").mkdir()
        (self.project / ".apploop" / "check.swift").write_text("test")
        (self.project / "README.md").write_text("abc")
        self.assertEqual(before, code())
        app = self.base / "Course.app"
        app.mkdir()
        (app / "Course").write_bytes(b"binary")
        (app / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "example.apple", "DTXcodeBuild": "build", "DTSDKBuild": "sdk"}))
        device = SimpleNamespace(runtime_id="ios", runtime_build="A", device_type_id="iphone")
        def measure():
            return provenance.measure(self.project, app, device, before, "fixed", cancelled)
        first = measure()
        self.assertEqual(first["status"], "measured")
        device.runtime_build = "B"
        self.assertNotEqual(first["envFingerprint"], measure()["envFingerprint"])
        (app / "Course").write_bytes(b"new")
        self.assertNotEqual(first["appDigest"], measure()["appDigest"])
        source.write_text("let lesson = 2")
        self.assertEqual(measure()["status"], "source_changed")
        self.assertNotEqual(code(), before)
        (self.project / "outside.swift").symlink_to(app / "Course")
        self.assertIsNone(code())
        self.assertIsNone(provenance.tree_digest(app, source=False, cancelled=lambda: True))
        self.assertEqual(provenance.build_locations([
            {"file": str(source), "line": 7, "message": "private"},
            {"file": str(self.base / "External.swift"), "line": 2},
            {"file": "Course.swift", "line": True}], self.project), [{"file": "Course.swift", "line": 7}])


if __name__ == "__main__":
    unittest.main()

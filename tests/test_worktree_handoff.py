"""Only trusted local worktrees at the same snapshot may exchange UI failure facts."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from apploop import acceptance, core, provenance


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.source, self.target = self.base / "source", self.base / "target"
        self.source.mkdir()
        env = patch.dict(os.environ, APPLOOP_HOME=str(self.base / "home"),
                         GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "--quiet", "--template=")
        project = self.source / "Demo.xcodeproj"
        project.mkdir()
        (project / "project.pbxproj").write_text("demo")
        (self.source / "Root.swift").write_text("// app")
        self.scenario = "next"
        smoke = self.source / ".apploop" / "smoke"
        smoke.mkdir(parents=True)
        app = {"path": "Demo.xcodeproj", "scheme": "Demo"}
        (smoke / "next.json").write_text(json.dumps({
            "version": 1, "app": app, "steps": [{"expect": {"visible": "meal"}}]
        }))
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "fixture")
        self.git("worktree", "add", "--detach", "--quiet", str(self.target), "HEAD")
        engine = core.Engine(self.source)
        spec = acceptance.smoke_spec(self.source, app, [("visible", "meal")], "auto", True)
        self.run_id = "7" * 32
        (engine.root / self.run_id / "work").mkdir(parents=True)
        run = {"runId": self.run_id, "params": {"scenario": self.scenario, "variant": "fixed",
               "requestId": "sensitive-request", "fresh": True}, "cancelRequests": []}
        engine._finish(run, {
            "outcome": "failed", "exitCode": 1, "cleanup": "complete", "acceptance": spec,
            "failure": {"code": "ui_assertion", "message": "private", "step": 1},
            "provenance": {"status": "measured", "sourceDigest": self.source_digest()},
            "assertions": [{"step": n, "driver": "in-process", "passed": not n,
                            "assertionId": acceptance.assertion_id(spec["specDigest"], n)} for n in (0, 1)]
        })
        self.file = self.base / "handoff.json"

    def git(self, *args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=QA",
                        "-c", "user.email=qa@example.invalid", *args], cwd=self.source, check=True)

    def source_digest(self):
        return provenance.tree_digest(self.source, source=True, cancelled=lambda: False)

    def invoke(self, project, *args, code=0):
        result = subprocess.run([Path(__file__).resolve().parents[1] / "bin/apploop", "--json",
                                "--project", project, "project", "handoff", *args],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def export(self, code=0):
        return self.invoke(self.source, "export", "--run-id", self.run_id, "--output", self.file, code=code)

    def inspect(self, digest, code=0, project=None):
        return self.invoke(project or self.target, "inspect", "--file", self.file, "--sha256", digest, code=code)

    def test_linked_worktree_gets_only_historical_facts(self):
        digest = self.export()["sha256"]
        self.export(code=2)
        raw = self.file.read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), digest)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        for field in (b"private", b"request", b"approval", b"token", b"lease", b"meal", b"/"):
            self.assertNotIn(field, raw)
        checked = self.inspect(digest)
        self.assertTrue(checked["historicalOnly"])
        self.assertEqual(checked["facts"]["step"], 1)
        self.assertEqual(checked["nextAction"]["kind"], "reproduce_in_this_checkout")
        self.assertFalse(core.Engine(self.target).root.exists())

    def test_reject_bad_pins_dirty_targets_and_extra_fields(self):
        digest = self.export()["sha256"]
        self.inspect("a" * 64, code=2)
        target_source = self.target / "Root.swift"
        target_source.write_text("changed")
        self.inspect(digest, code=2)
        target_source.write_text("// app")
        clone = self.base / "clone"
        self.git("clone", "--quiet", "--local", str(self.source), str(clone))
        self.inspect(digest, code=2, project=clone)
        fields = json.loads(self.file.read_text())
        fields["approval"] = "untrusted"
        self.file.write_text(json.dumps(fields))
        self.inspect(sha256(self.file.read_bytes()).hexdigest(), code=2)
        self.file.unlink()
        self.file.symlink_to(target_source)
        self.inspect(digest, code=2)

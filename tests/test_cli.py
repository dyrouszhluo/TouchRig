from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from apploop import cli
from apploop.build import failure_exit_code


class FakeEngine:
    def __init__(self, project: Path):
        self.project = project
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[str, list[dict]] = {}

    def queue(self, name: str, *resps: dict) -> None:
        self.responses.setdefault(name, []).extend(resps)

    def call(self, name: str, args: dict) -> dict:
        self.calls.append((name, dict(args)))
        q = self.responses.get(name)
        if not q:
            return {"ok": True, "tool": name, "exitCode": 0}
        return q.pop(0) if len(q) > 1 else q[0]


def _fake_reports_module() -> types.ModuleType:
    mod = types.ModuleType("apploop.reports")
    mod.junit = lambda report: f"<testsuite name=\"{report.get('scenario', 'x')}\"/>\n"
    return mod


class TestCLI(unittest.TestCase):
    def _run(self, argv: list[str], engine: FakeEngine | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        eng = engine or FakeEngine(Path.cwd())
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv, engine_factory=lambda p: eng, poll_interval=0.0)
        return code, out.getvalue(), err.getvalue()

    def test_help(self) -> None:
        code, out, _ = self._run(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("apploop", out)

    def test_global_opts_anywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen: list[Path] = []
            eng = FakeEngine(Path(tmp))
            eng.queue("apploop_doctor", {"ok": True, "exitCode": 0})
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(
                    ["doctor", "--json", "--project", tmp],
                    engine_factory=lambda p: (seen.append(p) or eng),
                    poll_interval=0.0,
                )
            self.assertEqual(code, 0)
            self.assertEqual(seen[0], Path(tmp).resolve())
            self.assertEqual(json.loads(out.getvalue())["ok"], True)

    def test_basic_commands(self) -> None:
        eng = FakeEngine(Path.cwd())
        eng.queue("apploop_describe", {"protocol": "1.0", "exitCode": 0})
        code, out, _ = self._run(["--json", "describe"], eng)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["protocol"], "1.0")

        eng.queue("apploop_scenario_list", {"scenarios": [{"name": "offline-check"}], "exitCode": 0})
        code, out, _ = self._run(["scenario", "list"], eng)
        self.assertEqual(code, 0)
        self.assertIn("offline-check", out)

        eng.queue("apploop_run_status", {"runId": "r1", "state": "running", "done": False, "exitCode": None})
        code, out, _ = self._run(["run", "status", "r1", "--json"], eng)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "running")

        eng.queue("apploop_run_cancel", {"runId": "r1", "state": "cancelled", "done": True, "exitCode": 5})
        code, _, _ = self._run(["run", "cancel", "r1", "--request-id", "req1"], eng)
        self.assertEqual(code, 5)

        code, _, _ = self._run(["artifact", "read", "r1", "a.txt", "--offset", "-1"], eng)
        self.assertEqual(code, 2)

    def test_scenario_run_async_and_sync_export(self) -> None:
        eng = FakeEngine(Path.cwd())
        eng.queue("apploop_scenario_run", {"runId": "r1", "state": "queued", "done": False, "exitCode": None})
        code, out, _ = self._run(["scenario", "run", "scan-login", "--async", "--json"], eng)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["runId"], "r1")

        with tempfile.TemporaryDirectory() as tmp:
            export_dir = Path(tmp) / "out"
            junit_path = Path(tmp) / "j.xml"
            eng2 = FakeEngine(Path.cwd())
            eng2.queue("apploop_scenario_run", {"runId": "r2", "state": "running", "done": False, "exitCode": None})
            eng2.queue(
                "apploop_run_status",
                {"runId": "r2", "state": "running", "done": False, "exitCode": None},
                {"runId": "r2", "state": "done", "done": True, "exitCode": 1},
            )
            eng2.queue(
                "apploop_run_report",
                {
                    "runId": "r2",
                    "scenario": "scan-login",
                    "outcome": "failed",
                    "exitCode": 1,
                    "artifacts": [{"id": "shot.bin", "size": 6}],
                },
            )
            eng2.queue(
                "apploop_artifact_read",
                {"runId": "r2", "artifactId": "shot.bin", "offset": 0, "size": 3, "data": base64.b64encode(b"abc").decode(), "encoding": "base64", "eof": False},
                {"runId": "r2", "artifactId": "shot.bin", "offset": 3, "size": 3, "data": base64.b64encode(b"def").decode(), "encoding": "base64", "eof": True},
            )
            with mock.patch.dict(sys.modules, {"apploop.reports": _fake_reports_module()}):
                code, out, _ = self._run(
                    ["scenario", "run", "scan-login", "--variant", "buggy", "--junit", str(junit_path), "--export", str(export_dir), "--json"],
                    eng2,
                )
            self.assertEqual(code, 1)
            self.assertEqual(json.loads((export_dir / "report.json").read_text())["runId"], "r2")
            self.assertIn("scan-login", (export_dir / "junit.xml").read_text())
            self.assertIn("scan-login", junit_path.read_text())
            self.assertEqual((export_dir / "shot.bin").read_bytes(), b"abcdef")

            # Refuses to overwrite existing export files
            with mock.patch.dict(sys.modules, {"apploop.reports": _fake_reports_module()}):
                code2, _, _ = self._run(
                    ["scenario", "run", "scan-login", "--export", str(export_dir), "--json"],
                    eng2,
                )
            self.assertEqual(code2, 2)

    def test_export_rejects_escape_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            eng = FakeEngine(base)
            eng.queue("apploop_scenario_run", {"runId": "r3", "state": "done", "done": True, "exitCode": 0})
            eng.queue(
                "apploop_run_report",
                {"runId": "r3", "scenario": "s", "outcome": "passed", "exitCode": 0, "artifacts": [{"id": "../evil.txt", "size": 1}]},
            )
            with mock.patch.dict(sys.modules, {"apploop.reports": _fake_reports_module()}):
                code, out, _ = self._run(["scenario", "run", "s", "--export", str(base / "exp1"), "--json"], eng)
            self.assertEqual(code, 2)
            self.assertIn("Unsafe artifact filename", out)

            real_dir = base / "real"
            real_dir.mkdir()
            sym = base / "sym"
            os.symlink(real_dir, sym)
            with mock.patch.dict(sys.modules, {"apploop.reports": _fake_reports_module()}):
                code, out, _ = self._run(["scenario", "run", "s", "--export", str(sym), "--json"], eng)
            self.assertEqual(code, 2)
            self.assertIn("symlink", out)

    def test_mcp_serve_lazy(self) -> None:
        called: list[object] = []
        mcp_mod = types.ModuleType("apploop.mcp")
        mcp_mod.serve = lambda eng: called.append(eng)
        eng = FakeEngine(Path.cwd())
        with mock.patch.dict(sys.modules, {"apploop.mcp": mcp_mod}):
            code, _, _ = self._run(["mcp", "serve"], eng)
        self.assertEqual(code, 0)
        self.assertEqual(called, [eng])

    def test_build_command(self) -> None:
        build_mod = types.ModuleType("apploop.build")
        build_calls: list[tuple] = []
        build_mod.discover = lambda proj: [
            {"path": "A.xcodeproj", "scheme": "AppA"},
            {"path": "B.xcodeproj", "scheme": "AppB"},
        ]

        def _fake_build(project, path, scheme, derived, variant, cancelled):
            build_calls.append((path, scheme, variant, derived))
            app = derived / "AppA.app"
            app.mkdir()
            (app / "Info.plist").write_text("bundle")
            return {"ok": True, "app": str(app), "bundleId": "dev.a", "diagnostics": [], "exitCode": 0}

        build_mod.build = _fake_build
        build_mod.failure_exit_code = failure_exit_code
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"APPLOOP_HOME": tmp}), \
                mock.patch.dict(sys.modules, {"apploop.build": build_mod}):
            # Ambiguous without filters
            code, out, _ = self._run(["build", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("AMBIGUOUS_PROJECT", out)

            # Disambiguated with --scheme
            code, out, _ = self._run(["build", "--scheme", "AppA", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(len(build_calls), 1)
            self.assertEqual(build_calls[0][:3], ("A.xcodeproj", "AppA", "fixed"))
            self.assertFalse(build_calls[0][3].exists())
            app = Path(json.loads(out)["app"])
            self.assertTrue(app.is_relative_to(Path(tmp).resolve() / "builds"))
            self.assertEqual((app / "Info.plist").read_text(), "bundle")

            build_mod.build = lambda *args: {
                "ok": False, "exitCode": 65, "processExitCode": 65, "diagnostics": [],
            }
            code, out, _ = self._run(["build", "--scheme", "AppA", "--json"])
            self.assertEqual(code, 4)
            self.assertEqual(json.loads(out)["processExitCode"], 65)

            # Path traversal rejected
            code, out, _ = self._run(["build", "--path", "../escape.xcodeproj", "--json"])
            self.assertEqual(code, 2)
            self.assertIn("INVALID_PATH", out)

    def test_wait_interrupt_requests_cancel_and_preserves_run_id(self):
        engine = FakeEngine(Path.cwd())
        engine.queue("apploop_scenario_run", {"runId": "r1", "done": False})
        engine.queue("apploop_run_cancel", {"runId": "r1", "state": "cancelling", "done": False})
        original = engine.call

        def call(name, args):
            if name == "apploop_run_status":
                raise KeyboardInterrupt
            return original(name, args)

        with mock.patch.object(engine, "call", side_effect=call):
            code, out, err = self._run(["scenario", "run", "scan-login", "--json"], engine)
        self.assertEqual((code, err), (5, ""))
        self.assertEqual(json.loads(out)["runId"], "r1")
        self.assertEqual(engine.calls[-1][0], "apploop_run_cancel")
        self.assertEqual(engine.calls[-1][1]["runId"], "r1")
        self.assertTrue(engine.calls[-1][1]["requestId"])

    def test_bin_launcher_direct_and_symlink(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        bin_path = repo_root / "bin" / "apploop"
        res = subprocess.run([str(bin_path), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0)
        self.assertIn("apploop", res.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "apploop"
            os.symlink(bin_path, link)
            res2 = subprocess.run([str(link), "--help"], capture_output=True, text=True, check=False, cwd=tmp)
            self.assertEqual(res2.returncode, 0)
            self.assertIn("apploop", res2.stdout)


if __name__ == "__main__":
    unittest.main()

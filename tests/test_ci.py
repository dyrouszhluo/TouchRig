import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_SH = REPO_ROOT / "ci" / "check.sh"

STUB_CLI_SOURCE = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = os.environ.get("STUB_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

# Parse flags
junit_path = None
export_dir = None
project = None
variant = None
positionals = []
i = 0
while i < len(args):
    a = args[i]
    if a == "--json":
        i += 1
    elif a in ("--project", "--variant", "--junit", "--export"):
        val = args[i + 1]
        if a == "--junit":
            junit_path = val
        elif a == "--export":
            export_dir = val
        elif a == "--project":
            project = val
        elif a == "--variant":
            variant = val
        i += 2
    else:
        positionals.append(a)
        i += 1

if positionals[:1] == ["doctor"]:
    rc = int(os.environ.get("STUB_DOCTOR_RC", "0"))
    blocked = os.environ.get("STUB_BLOCK_SCENARIO_DIR")
    if blocked:
        Path(blocked).write_text("blocked")
    print(json.dumps({"ok": rc == 0, "project": project, "exitCode": rc}))
    sys.exit(rc)

if positionals[:2] == ["scenario", "run"] and len(positionals) >= 3:
    scenario = positionals[2]
    rc_map = json.loads(os.environ.get("STUB_SCENARIO_RCS", "{}"))
    rc = int(rc_map.get(scenario, 0))
    outcome = "passed" if rc == 0 else "failed"
    if junit_path:
        Path(junit_path).parent.mkdir(parents=True, exist_ok=True)
        Path(junit_path).write_text(
            f'<testsuite name="{scenario}" tests="1" failures="{0 if rc == 0 else 1}"/>\\n',
            encoding="utf-8",
        )
    if export_dir:
        Path(export_dir).mkdir(parents=True, exist_ok=True)
        (Path(export_dir) / f"{scenario}.txt").write_text(
            f"artifact:{scenario}:{variant or 'fixed'}\\n",
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "scenario": scenario,
                "outcome": outcome,
                "exitCode": rc,
                "project": project,
                "variant": variant,
            }
        )
    )
    sys.exit(rc)

print(json.dumps({"error": {"code": "bad_args", "message": " ".join(args)}, "exitCode": 2}))
sys.exit(2)
"""


class TestCIScript(unittest.TestCase):
    def _make_stub_cli(self, tmp: Path) -> Path:
        stub = tmp / "stub-apploop"
        stub.write_text(STUB_CLI_SOURCE, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return stub

    def _run_check(self, args, env_extra=None):
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [str(CHECK_SH), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_default_scenarios_produce_json_junit_and_exports(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out_dir = tmp / "out"
            log_file = tmp / "calls.jsonl"

            res = self._run_check(
                ["--apploop", str(stub), str(out_dir)],
                env_extra={"STUB_LOG": str(log_file)},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("running the bundled scan demo", res.stdout)

            doctor_data = json.loads((out_dir / "doctor.json").read_text(encoding="utf-8"))
            self.assertTrue(doctor_data["ok"])

            for scenario in ("scan-login", "scan-success", "scan-blank"):
                sdir = out_dir / scenario
                report = json.loads((sdir / "report.json").read_text(encoding="utf-8"))
                self.assertEqual(report["scenario"], scenario)
                self.assertEqual(report["outcome"], "passed")
                self.assertIn(f'name="{scenario}"', (sdir / "junit.xml").read_text(encoding="utf-8"))
                self.assertTrue((sdir / "export" / f"{scenario}.txt").is_file())

    def test_offline_check_custom_scenario_and_flags(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out_dir = tmp / "out"
            proj_dir = tmp / "proj"
            proj_dir.mkdir()

            res = self._run_check(
                [
                    "--apploop",
                    str(stub),
                    "--project",
                    str(proj_dir),
                    "--variant",
                    "buggy",
                    str(out_dir),
                    "offline-check",
                ]
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            report = json.loads((out_dir / "offline-check" / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["scenario"], "offline-check")
            self.assertEqual(report["project"], str(proj_dir))
            self.assertEqual(report["variant"], "buggy")
            self.assertFalse((out_dir / "scan-login").exists())

    def test_preserves_failing_scenario_exit_code_and_runs_all(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out_dir = tmp / "out"

            res = self._run_check(
                ["--apploop", str(stub), str(out_dir), "scan-login", "scan-success"],
                env_extra={"STUB_SCENARIO_RCS": json.dumps({"scan-login": 1, "scan-success": 0})},
            )
            self.assertEqual(res.returncode, 1)
            self.assertTrue((out_dir / "scan-login" / "junit.xml").is_file())
            self.assertTrue((out_dir / "scan-login" / "export" / "scan-login.txt").is_file())
            self.assertTrue((out_dir / "scan-success" / "report.json").is_file())

    def test_explicit_project_defaults_to_ios_smoke(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            project = tmp / "app"
            project.mkdir()
            for project_flag, env in (
                (["--project", str(project)], {}),
                ([], {"APPLOOP_PROJECT": str(project)}),
            ):
                out = Path(tempfile.mkdtemp(dir=tmp))
                result = self._run_check(["--apploop", str(stub), *project_flag, str(out)], env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((out / "scan-login").exists())
                report = json.loads((out / "ios-smoke" / "report.json").read_text())
                self.assertEqual(report["project"], str(project))

    def test_project_scan_requires_local_definition_and_rejects_sample_target(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            project = tmp / "app"
            configs = project / ".apploop" / "scenarios"
            configs.mkdir(parents=True)
            (project / "App.xcodeproj").mkdir()
            demo = REPO_ROOT / "examples" / "scan-login"
            fixture = json.loads((demo / "scenarios" / "scan-success.json").read_text())
            (configs / "scan-success.json").write_text(json.dumps(fixture))
            blank = json.loads((demo / "scenarios" / "scan-blank.json").read_text())
            blank["app"] = {"path": "App.xcodeproj", "scheme": "App"}
            (configs / "scan-blank.json").write_text(json.dumps(blank))
            (configs / "custom_scan.json").write_text(json.dumps({
                **fixture, "name": "custom_scan", "app": {"path": "App.xcodeproj", "scheme": "App"},
            }))
            out = tmp / "out"
            log = tmp / "calls"
            result = self._run_check([
                "--apploop", str(stub), "--project", str(project), str(out),
                "scan-login", "scan-success", "scan-blank", "custom_scan",
            ], {"STUB_LOG": str(log)})
            self.assertEqual(result.returncode, 2)
            calls = log.read_text()
            self.assertNotIn("scan-login", calls)
            self.assertNotIn("scan-success", calls)
            self.assertIn("custom_scan", calls)
            self.assertTrue((out / "scan-blank" / "junit.xml").is_file())
            self.assertTrue((out / "custom_scan" / "junit.xml").is_file())
            for name in ("scan-login", "scan-success"):
                report = json.loads((out / name / "report.json").read_text())
                self.assertEqual(report["error"]["code"], "CI_PROJECT_SCENARIO")

            sample_out = tmp / "sample-output"
            result = self._run_check([
                "--apploop", str(stub), "--project", str(demo), str(sample_out), "scan-login",
            ])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((sample_out / "scan-login" / "junit.xml").is_file())

    def test_invalid_arguments_create_no_output(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out = tmp / "out"
            log = tmp / "calls"
            args = ["--apploop", str(stub)]
            for tail in (
                [str(out), "../escaped"], [str(out), "/absolute"],
                [str(out), "valid", "valid"], [str(out), "a" * 65],
                ["--variant", "wrong", str(out)],
                ["--variant", "--project", str(out)],
                ["--project", "", str(out)], ["--apploop"], [""],
            ):
                with self.subTest(tail=tail):
                    res = self._run_check(args + tail, {"STUB_LOG": str(log)})
                    self.assertEqual(res.returncode, 2, res.stderr)
                    self.assertFalse(out.exists())
                    self.assertFalse(log.exists())

    def test_output_requires_new_or_empty_real_directory(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out = tmp / "out"
            out.mkdir()
            args = ["--apploop", str(stub)]
            log = tmp / "calls"
            env = {"STUB_LOG": str(log)}
            unrelated = tmp / "unrelated"
            unrelated.write_text("untouched")
            symlink = tmp / "linked-output"
            symlink.symlink_to(out, target_is_directory=True)

            for dest in (str(symlink) + "/.", str(unrelated / "out")):
                with self.subTest(dest=dest):
                    self.assertEqual(self._run_check(args + [dest], env).returncode, 2)
                    self.assertFalse(log.exists())

            # Existing doctor symlinks and hidden files are both stale output.
            (out / "doctor.json").symlink_to(unrelated)
            self.assertEqual(self._run_check(args + [str(out)], env).returncode, 2)
            self.assertEqual(unrelated.read_text(), "untouched")
            (out / "doctor.json").unlink()
            (out / ".stale").touch()
            self.assertEqual(self._run_check(args + [str(out)], env).returncode, 2)
            self.assertFalse(log.exists())
            (out / ".stale").unlink()

            self.assertEqual(self._run_check(args + [str(out), "offline-check"], env).returncode, 0)
            self.assertTrue((out / "offline-check" / "report.json").is_file())

    def test_destination_failure_continues_batch_and_preserves_first_failure(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out = tmp / "out"
            blocked = out / "scan-login"
            result = self._run_check(
                ["--apploop", str(stub), str(out), "scan-login", "scan-success"],
                {"STUB_BLOCK_SCENARIO_DIR": str(blocked),
                 "STUB_SCENARIO_RCS": json.dumps({"scan-success": 1})},
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(blocked.read_text(), "blocked")
            self.assertTrue((out / "scan-success" / "report.json").is_file())

    def test_preserves_doctor_failure_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub = self._make_stub_cli(tmp)
            out_dir = tmp / "out"

            res = self._run_check(
                ["--apploop", str(stub), str(out_dir)],
                env_extra={"STUB_DOCTOR_RC": "3"},
            )
            self.assertEqual(res.returncode, 3)
            doctor_data = json.loads((out_dir / "doctor.json").read_text(encoding="utf-8"))
            self.assertFalse(doctor_data["ok"])
            self.assertFalse((out_dir / "scan-login").exists())


if __name__ == "__main__":
    unittest.main()

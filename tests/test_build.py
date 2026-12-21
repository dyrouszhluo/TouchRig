"""Unit tests for apploop.build using mocked subprocess and temporary directories."""

from __future__ import annotations

import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apploop import build as build_mod


class _FakePopen:
    def __init__(self, cmd, *, returncode=0, stdout="", stderr="", on_poll=None):
        self.cmd = cmd
        self._rc = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._on_poll = on_poll
        self._polls = 0
        self.terminated = False
        self.killed = False

    def __call__(self, cmd, cwd=None, stdout=None, stderr=None, start_new_session=False):
        self.called_cmd = cmd
        self.called_cwd = cwd
        if stdout is not None and self._stdout:
            stdout.write(self._stdout.encode("utf-8"))
            stdout.flush()
        if stderr is not None and self._stderr:
            stderr.write(self._stderr.encode("utf-8"))
            stderr.flush()
        return self

    def poll(self):
        self._polls += 1
        if self._on_poll is not None:
            return self._on_poll(self._polls)
        return self._rc

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return self._rc


class TestBuild(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _create_xcodeproj(self, rel: str, schemes: list[str]) -> Path:
        proj = self.root / rel
        schemes_dir = proj / "xcshareddata" / "xcschemes"
        schemes_dir.mkdir(parents=True, exist_ok=True)
        for s in schemes:
            (schemes_dir / f"{s}.xcscheme").write_text("<Scheme/>", encoding="utf-8")
        return proj

    def _create_built_app(self, derived: Path, name: str, bundle_id: str) -> Path:
        app = derived / "Build" / "Products" / "Debug-iphonesimulator" / f"{name}.app"
        app.mkdir(parents=True, exist_ok=True)
        with (app / "Info.plist").open("wb") as f:
            plistlib.dump({"CFBundleIdentifier": bundle_id}, f)
        return app

    def test_discover_finds_shared_schemes_and_skips_ignored_dirs(self):
        self._create_xcodeproj("examples/scan-login/ScanLogin.xcodeproj", ["ScanLogin"])
        self._create_xcodeproj("DerivedData/Ignored.xcodeproj", ["Ignored"])
        self._create_xcodeproj(".git/Hidden.xcodeproj", ["Hidden"])

        found = build_mod.discover(self.root)
        self.assertEqual(
            found,
            [{"path": "examples/scan-login/ScanLogin.xcodeproj", "scheme": "ScanLogin"}],
        )

    def test_discover_falls_back_to_xcodebuild_list_json(self):
        proj = self.root / "App.xcodeproj"
        proj.mkdir(parents=True, exist_ok=True)
        fake = _FakePopen(
            [],
            returncode=0,
            stdout=json.dumps({"project": {"schemes": ["AppScheme"]}}),
        )
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake):
            found = build_mod.discover(self.root)
        self.assertEqual(found, [{"path": "App.xcodeproj", "scheme": "AppScheme"}])

    def test_discover_skips_project_and_scheme_links_outside_root(self):
        with tempfile.TemporaryDirectory() as external:
            outside = Path(external)
            (outside / "Other.xcodeproj").mkdir()
            (self.root / "External.xcodeproj").symlink_to(outside / "Other.xcodeproj")
            (self.root / "Nested.xcodeproj").mkdir()
            (self.root / "Nested.xcodeproj" / "xcshareddata").symlink_to(outside)
            project = self._create_xcodeproj("FileLink.xcodeproj", [])
            external_scheme = outside / "External.xcscheme"
            external_scheme.write_text("<Scheme/>")
            (project / "xcshareddata" / "xcschemes" / "External.xcscheme").symlink_to(external_scheme)
            with mock.patch("apploop.build.subprocess.Popen") as popen:
                self.assertEqual(build_mod.discover(self.root), [])
            popen.assert_not_called()

    def test_build_fixed_and_buggy_variants(self):
        self._create_xcodeproj("ScanLogin.xcodeproj", ["ScanLogin"])
        derived = self.root / "derived"
        app = self._create_built_app(derived, "ScanLogin", "dev.apploop.scanlogin")

        fake_fixed = _FakePopen([], returncode=0, stdout="BUILD SUCCEEDED\n")
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake_fixed):
            res = build_mod.build(
                self.root,
                "ScanLogin.xcodeproj",
                "ScanLogin",
                derived,
                "fixed",
                lambda: False,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["app"], str(app.resolve()))
        self.assertEqual(res["bundleId"], "dev.apploop.scanlogin")
        self.assertEqual(res["exitCode"], 0)
        self.assertNotIn("SWIFT_ACTIVE_COMPILATION_CONDITIONS=APPLOOP_BUGGY", fake_fixed.called_cmd)
        self.assertIn("CODE_SIGNING_ALLOWED=NO", fake_fixed.called_cmd)
        self.assertIn("DEBUG_INFORMATION_FORMAT=dwarf-with-dsym", fake_fixed.called_cmd)

        fake_buggy = _FakePopen([], returncode=0, stdout="BUILD SUCCEEDED\n")
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake_buggy):
            res_buggy = build_mod.build(
                self.root,
                "ScanLogin.xcodeproj",
                "ScanLogin",
                derived,
                "buggy",
                lambda: False,
            )
        self.assertTrue(res_buggy["ok"])
        self.assertIn("SWIFT_ACTIVE_COMPILATION_CONDITIONS=APPLOOP_BUGGY", fake_buggy.called_cmd)

    def test_build_parses_compiler_diagnostics_on_failure(self):
        self._create_xcodeproj("ScanLogin.xcodeproj", ["ScanLogin"])
        derived = self.root / "derived"
        stderr = (
            "/tmp/ScanLogin/App.swift:42:10: error: cannot find 'foo' in scope\n"
            "xcodebuild: error: Unable to find a destination\n"
        )
        fake = _FakePopen([], returncode=65, stderr=stderr)
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake):
            res = build_mod.build(
                self.root,
                "ScanLogin.xcodeproj",
                "ScanLogin",
                derived,
                "fixed",
                lambda: False,
            )
        self.assertFalse(res["ok"])
        self.assertIsNone(res["app"])
        self.assertIsNone(res["bundleId"])
        self.assertEqual(res["exitCode"], 65)
        self.assertEqual(res["processExitCode"], 65)
        self.assertEqual(
            res["diagnostics"],
            [
                {"file": "/tmp/ScanLogin/App.swift", "line": 42, "message": "cannot find 'foo' in scope"},
                {"file": "", "line": 0, "message": "Unable to find a destination"},
            ],
        )

    def test_build_rejects_path_traversal_and_bad_scheme_and_variant(self):
        derived = self.root / "derived"
        res_escape = build_mod.build(self.root, "../outside.xcodeproj", "App", derived, "fixed", lambda: False)
        self.assertFalse(res_escape["ok"])
        self.assertEqual(res_escape["exitCode"], 2)

        self._create_xcodeproj("ScanLogin.xcodeproj", ["ScanLogin"])
        res_scheme = build_mod.build(self.root, "ScanLogin.xcodeproj", "-bad", derived, "fixed", lambda: False)
        self.assertFalse(res_scheme["ok"])
        self.assertEqual(res_scheme["exitCode"], 2)

        res_variant = build_mod.build(self.root, "ScanLogin.xcodeproj", "ScanLogin", derived, "unknown", lambda: False)
        self.assertFalse(res_variant["ok"])
        self.assertEqual(res_variant["exitCode"], 2)

    def test_build_cancellation_terminates_process_and_raises(self):
        self._create_xcodeproj("ScanLogin.xcodeproj", ["ScanLogin"])
        derived = self.root / "derived"
        calls = {"n": 0}

        def cancelled():
            calls["n"] += 1
            return calls["n"] >= 3

        fake = _FakePopen([], on_poll=lambda _: None)
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake), mock.patch(
            "apploop.build.POLL_INTERVAL", 0.001
        ):
            with self.assertRaises(InterruptedError):
                build_mod.build(self.root, "ScanLogin.xcodeproj", "ScanLogin", derived, "fixed", cancelled)
        self.assertTrue(fake.terminated)

    def test_build_timeout_returns_exit_code_4(self):
        self._create_xcodeproj("ScanLogin.xcodeproj", ["ScanLogin"])
        derived = self.root / "derived"
        fake = _FakePopen([], on_poll=lambda _: None)
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake), mock.patch(
            "apploop.build.POLL_INTERVAL", 0.001
        ):
            res = build_mod.build(
                self.root,
                "ScanLogin.xcodeproj",
                "ScanLogin",
                derived,
                "fixed",
                lambda: False,
                timeout=0.01,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["exitCode"], 4)
        self.assertTrue(fake.terminated)


if __name__ == "__main__":
    unittest.main()

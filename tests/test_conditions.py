"""Unit tests for apploop.conditions and build simulator bridge opt-in."""

from __future__ import annotations

import json
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apploop import build as build_mod
from apploop import conditions
from apploop.extension_api import Fault


class _FakePopen:
    def __init__(self, *, returncode=0, stdout="", stderr=""):
        self._rc = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.called_cmd = None

    def __call__(self, cmd, cwd=None, stdout=None, stderr=None, start_new_session=False):
        self.called_cmd = cmd
        if stdout is not None and self._stdout:
            stdout.write(self._stdout.encode("utf-8"))
            stdout.flush()
        if stderr is not None and self._stderr:
            stderr.write(self._stderr.encode("utf-8"))
            stderr.flush()
        return self

    def poll(self):
        return self._rc

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return self._rc


class TestConditions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / ".home"
        self.home.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_config(self, payload):
        cfg = self.root / "apploop" / "simulator.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, str):
            cfg.write_text(payload, encoding="utf-8")
        else:
            cfg.write_text(json.dumps(payload), encoding="utf-8")
        return cfg

    def _create_project_and_app(self, derived: Path):
        schemes = self.root / "Demo.xcodeproj" / "xcshareddata" / "xcschemes"
        schemes.mkdir(parents=True, exist_ok=True)
        (schemes / "Demo.xcscheme").write_text("<Scheme/>", encoding="utf-8")
        app = derived / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True, exist_ok=True)
        with (app / "Info.plist").open("wb") as f:
            plistlib.dump({"CFBundleIdentifier": "dev.apploop.demo"}, f)

    def test_tool_schema_and_handle_dispatch(self):
        self.assertEqual([t["name"] for t in conditions.TOOLS], ["apploop_conditions_scan"])
        res = conditions.handle("conditions_scan", {}, self.root, self.home)
        self.assertEqual(res["filesScanned"], 0)
        self.assertEqual(res["findings"], [])
        with self.assertRaises(Fault) as ctx:
            conditions.handle("conditions_unknown", {}, self.root, self.home)
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_scan_classifies_swift_and_objc_without_raw_code(self):
        src = self.root / "Sources"
        src.mkdir()
        (src / "Camera.swift").write_text(
            "// #if !targetEnvironment(simulator)\n"
            "#if targetEnvironment(simulator)\n"
            "let secretSwift = \"DO_NOT_LEAK_SWIFT\"\n"
            "#elseif !targetEnvironment(simulator) || APPLOOP_SIMULATOR_BRIDGE\n"
            "let liveCamera = true\n"
            "#endif\n"
            "#if !targetEnvironment(simulator)\n"
            "let unbridged = true\n"
            "#endif\n",
            encoding="utf-8",
        )
        (src / "Bridge.m").write_text(
            "#if TARGET_OS_SIMULATOR\n"
            "static const char *secretObjC = \"DO_NOT_LEAK_OBJC\";\n"
            "#elif TARGET_OS_SIMULATOR == 0\n"
            "#endif\n"
            "#if !TARGET_IPHONE_SIMULATOR || defined(APPLOOP_SIMULATOR_BRIDGE)\n"
            "#endif\n"
            "#ifndef TARGET_OS_SIMULATOR\n"
            "#endif\n",
            encoding="utf-8",
        )

        res = conditions.handle("conditions_scan", {"path": "Sources"}, self.root, self.home)
        raw_json = json.dumps(res)
        self.assertNotIn("DO_NOT_LEAK_SWIFT", raw_json)
        self.assertNotIn("DO_NOT_LEAK_OBJC", raw_json)
        self.assertNotIn(str(self.root), raw_json)

        self.assertEqual(res["filesScanned"], 2)
        self.assertEqual(
            res["summary"],
            {"total": 7, "positive": 2, "negated": 5, "bridged": 2, "unbridgedNegated": 3},
        )
        self.assertEqual(
            res["findings"],
            [
                {
                    "file": "Sources/Bridge.m",
                    "line": 1,
                    "language": "objc",
                    "directive": "if",
                    "kind": "TARGET_OS_SIMULATOR",
                    "polarity": "positive",
                    "hasBridge": False,
                },
                {
                    "file": "Sources/Bridge.m",
                    "line": 3,
                    "language": "objc",
                    "directive": "elif",
                    "kind": "TARGET_OS_SIMULATOR",
                    "polarity": "negated",
                    "hasBridge": False,
                },
                {
                    "file": "Sources/Bridge.m",
                    "line": 5,
                    "language": "objc",
                    "directive": "if",
                    "kind": "TARGET_IPHONE_SIMULATOR",
                    "polarity": "negated",
                    "hasBridge": True,
                },
                {
                    "file": "Sources/Bridge.m",
                    "line": 7,
                    "language": "objc",
                    "directive": "ifndef",
                    "kind": "TARGET_OS_SIMULATOR",
                    "polarity": "negated",
                    "hasBridge": False,
                },
                {
                    "file": "Sources/Camera.swift",
                    "line": 2,
                    "language": "swift",
                    "directive": "if",
                    "kind": "targetEnvironment_simulator",
                    "polarity": "positive",
                    "hasBridge": False,
                },
                {
                    "file": "Sources/Camera.swift",
                    "line": 4,
                    "language": "swift",
                    "directive": "elseif",
                    "kind": "targetEnvironment_simulator",
                    "polarity": "negated",
                    "hasBridge": True,
                },
                {
                    "file": "Sources/Camera.swift",
                    "line": 7,
                    "language": "swift",
                    "directive": "if",
                    "kind": "targetEnvironment_simulator",
                    "polarity": "negated",
                    "hasBridge": False,
                },
            ],
        )

    def test_scan_rejects_bad_paths_and_skips_symlinks_and_caps(self):
        with tempfile.TemporaryDirectory() as external:
            ext_file = Path(external) / "Outside.swift"
            ext_file.write_text("#if !targetEnvironment(simulator)\n#endif\n", encoding="utf-8")
            (self.root / "Linked.swift").symlink_to(ext_file)
            (self.root / "LinkedDir").symlink_to(Path(external))

            res = conditions.scan_conditions(self.root)
            self.assertEqual(res["filesScanned"], 0)
            self.assertEqual(res["findings"], [])

            for bad in ("../outside", "/tmp", "LinkedDir", "missing"):
                with self.assertRaises(Fault) as ctx:
                    conditions.scan_conditions(self.root, bad)
                self.assertEqual(ctx.exception.exit_code, 2)
                self.assertNotIn(str(self.root), ctx.exception.message)

        big = self.root / "Big.swift"
        big.write_text("#if !targetEnvironment(simulator)\n" + ("a" * 200), encoding="utf-8")
        with mock.patch.object(conditions, "MAX_FILE_BYTES", 64):
            res_big = conditions.scan_conditions(self.root)
        self.assertEqual(res_big["skippedLarge"], 1)
        self.assertEqual(res_big["filesScanned"], 0)

    def test_simulator_config_validation_and_release_guard(self):
        self.assertEqual(conditions.simulator_bridge_flags(self.root), [])

        self._write_config({"version": 1, "enableBridge": False})
        self.assertEqual(conditions.simulator_bridge_flags(self.root), [])

        self._write_config({"version": 1, "enableBridge": True})
        flags = conditions.simulator_bridge_flags(self.root, configuration="Debug", sdk="iphonesimulator")
        self.assertEqual(
            flags,
            [
                "OTHER_SWIFT_FLAGS=$(inherited) -D APPLOOP_SIMULATOR_BRIDGE",
                "OTHER_CFLAGS=$(inherited) -D APPLOOP_SIMULATOR_BRIDGE",
            ],
        )
        self.assertEqual(
            conditions.simulator_bridge_flags(self.root, configuration="Release", sdk="iphonesimulator"),
            [],
        )
        self.assertEqual(
            conditions.simulator_bridge_flags(self.root, configuration="Debug", sdk="iphoneos"),
            [],
        )

        invalid_payloads = [
            "not json",
            [],
            {"version": 1, "enableBridge": "true"},
            {"version": 1, "enableBridge": 1},
            {"version": True, "enableBridge": True},
            {"version": 2, "enableBridge": True},
            {"version": 1, "enableBridge": True, "extra": False},
        ]
        for payload in invalid_payloads:
            self._write_config(payload)
            with self.assertRaises(Fault) as ctx:
                conditions.load_simulator_config(self.root)
            self.assertEqual(ctx.exception.exit_code, 2)
            self.assertNotIn(str(self.root), ctx.exception.message)

        # Symlink config is rejected
        cfg = self.root / "apploop" / "simulator.json"
        cfg.unlink()
        real_cfg = self.root / "real.json"
        real_cfg.write_text(json.dumps({"version": 1, "enableBridge": True}), encoding="utf-8")
        cfg.symlink_to(real_cfg)
        with self.assertRaises(Fault) as ctx:
            conditions.load_simulator_config(self.root)
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_build_integration_default_opt_in_and_fail_closed(self):
        derived = self.root / "derived"
        self._create_project_and_app(derived)

        fake_default = _FakePopen(returncode=0, stdout="BUILD SUCCEEDED\n")
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake_default):
            res = build_mod.build(self.root, "Demo.xcodeproj", "Demo", derived)
        self.assertTrue(res["ok"])
        self.assertFalse(any("APPLOOP_SIMULATOR_BRIDGE" in arg for arg in fake_default.called_cmd))

        self._write_config({"version": 1, "enableBridge": True})
        fake_optin = _FakePopen(returncode=0, stdout="BUILD SUCCEEDED\n")
        with mock.patch("apploop.build.subprocess.Popen", side_effect=fake_optin):
            res_opt = build_mod.build(self.root, "Demo.xcodeproj", "Demo", derived)
        self.assertTrue(res_opt["ok"])
        self.assertIn("OTHER_SWIFT_FLAGS=$(inherited) -D APPLOOP_SIMULATOR_BRIDGE", fake_optin.called_cmd)
        self.assertIn("OTHER_CFLAGS=$(inherited) -D APPLOOP_SIMULATOR_BRIDGE", fake_optin.called_cmd)

        self._write_config({"version": 1, "enableBridge": "yes"})
        with mock.patch("apploop.build.subprocess.Popen") as popen:
            res_bad = build_mod.build(self.root, "Demo.xcodeproj", "Demo", derived)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["exitCode"], 2)
        popen.assert_not_called()

    @unittest.skipUnless(shutil.which("swiftc"), "swiftc not installed")
    def test_real_swiftc_bridge_flag(self):
        src = self.root / "probe.swift"
        cache = self.root / "modcache"
        cache.mkdir()
        src.write_text(
            "struct Marker {}\n"
            "#if APPLOOP_SIMULATOR_BRIDGE\n"
            "let bridgedFeature = Marker()\n"
            "#endif\n"
            "let check = bridgedFeature\n",
            encoding="utf-8",
        )
        base_cmd = ["swiftc", "-typecheck", "-parse-stdlib", "-module-cache-path", str(cache)]
        without_flag = subprocess.run(
            base_cmd + [str(src)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(without_flag.returncode, 0)

        with_flag = subprocess.run(
            base_cmd + ["-D", "APPLOOP_SIMULATOR_BRIDGE", str(src)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(with_flag.returncode, 0, with_flag.stderr)

    @unittest.skipUnless(shutil.which("clang"), "clang not installed")
    def test_real_clang_bridge_flag(self):
        src = self.root / "probe.c"
        src.write_text(
            "#if !TARGET_OS_SIMULATOR || defined(APPLOOP_SIMULATOR_BRIDGE)\n"
            "int bridged_feature(void) { return 1; }\n"
            "#endif\n"
            "int probe(void) { return bridged_feature(); }\n",
            encoding="utf-8",
        )
        without_flag = subprocess.run(
            ["clang", "-fsyntax-only", "-DTARGET_OS_SIMULATOR=1", str(src)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(without_flag.returncode, 0)

        with_flag = subprocess.run(
            [
                "clang",
                "-fsyntax-only",
                "-DTARGET_OS_SIMULATOR=1",
                "-D",
                "APPLOOP_SIMULATOR_BRIDGE",
                str(src),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(with_flag.returncode, 0, with_flag.stderr)


if __name__ == "__main__":
    unittest.main()

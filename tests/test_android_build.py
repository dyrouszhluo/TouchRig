"""Offline deterministic unit tests for apploop.android_build."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from apploop import android_build
from apploop.extension_api import Fault


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class AndroidBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project = self.root / "project"
        self.home = self.root / "home"
        self.project.mkdir()
        self.home.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tools_declaration(self) -> None:
        names = [entry["name"] for entry in android_build.TOOLS]
        self.assertEqual(names, ["apploop_android_build", "apploop_android_doctor"])
        for entry in android_build.TOOLS:
            self.assertIn("description", entry)
            self.assertIn("inputSchema", entry)
            self.assertEqual(entry["inputSchema"]["additionalProperties"], False)

    def test_build_success_with_wrapper(self) -> None:
        apk_bytes = b"PK\x03\x04fake-debug-apk-content"
        expected_sha = hashlib.sha256(apk_bytes).hexdigest()
        gradlew = self.project / "gradlew"
        _write_executable(
            gradlew,
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import pathlib, sys
                args = sys.argv[1:]
                if "--version" in args:
                    print("------------------------------------------------------------")
                    print("Gradle 8.7")
                    print("------------------------------------------------------------")
                    sys.exit(0)
                assert "--no-daemon" in args
                assert "--rerun-tasks" in args
                assert ":app:assembleDebug" in args
                out = pathlib.Path("app/build/outputs/apk/debug/app-debug.apk")
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PK\\x03\\x04fake-debug-apk-content")
                """
            ),
        )

        result = android_build.handle("android_build", {}, self.project, self.home)
        json.dumps(result)  # must be JSON-safe
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["path"], ".")
        self.assertEqual(result["module"], ":app")
        self.assertIsNone(result["flavor"])
        self.assertEqual(result["buildType"], "debug")
        self.assertEqual(result["task"], ":app:assembleDebug")
        self.assertEqual(result["gradleSource"], "wrapper")
        self.assertEqual(result["toolVersion"], "8.7")
        self.assertEqual(result["offline"], False)
        self.assertEqual(result["apkPath"], "app/build/outputs/apk/debug/app-debug.apk")
        self.assertEqual(result["apkSizeBytes"], len(apk_bytes))
        self.assertEqual(result["apkSha256"], expected_sha)

    def test_build_nested_module_flavor_offline_and_subdir(self) -> None:
        android_dir = self.project / "android"
        android_dir.mkdir()
        gradlew = android_dir / "gradlew"
        _write_executable(
            gradlew,
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import pathlib, sys
                args = sys.argv[1:]
                if "--version" in args:
                    print("Gradle 8.9")
                    sys.exit(0)
                assert "--offline" in args
                assert ":feature:demo:assembleStagingDebug" in args
                out = pathlib.Path("feature/demo/build/outputs/apk/staging/debug/demo-staging-debug.apk")
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"staging-apk")
                """
            ),
        )

        result = android_build.handle(
            "android_build",
            {
                "path": "android",
                "module": ":feature:demo",
                "flavor": "staging",
                "offline": True,
            },
            self.project,
            self.home,
        )
        self.assertEqual(result["path"], "android")
        self.assertEqual(result["module"], ":feature:demo")
        self.assertEqual(result["flavor"], "staging")
        self.assertEqual(result["task"], ":feature:demo:assembleStagingDebug")
        self.assertEqual(result["offline"], True)
        self.assertEqual(
            result["apkPath"],
            "android/feature/demo/build/outputs/apk/staging/debug/demo-staging-debug.apk",
        )

    def test_build_fallback_to_gradle_on_path(self) -> None:
        fake_bin = self.root / "bin"
        fake_gradle = fake_bin / "gradle"
        _write_executable(
            fake_gradle,
            f"#!{sys.executable}\n"
            + textwrap.dedent(
                """\
                import pathlib, sys
                if "--version" in sys.argv[1:]:
                    print("Gradle 8.5")
                    sys.exit(0)
                out = pathlib.Path("app/build/outputs/apk/debug/app-debug.apk")
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"from-path")
                """
            ),
        )

        with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
            result = android_build.handle("android_build", {}, self.project, self.home)
        self.assertEqual(result["gradleSource"], "path")
        self.assertEqual(result["toolVersion"], "8.5")

    def test_build_non_executable_wrapper_unavailable(self) -> None:
        gradlew = self.project / "gradlew"
        gradlew.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        gradlew.chmod(0o644)

        with self.assertRaises(Fault) as ctx:
            android_build.handle("android_build", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "GRADLE_UNAVAILABLE")
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_build_timeout_cleans_up_children(self) -> None:
        child_pid_file = self.root / "child.pid"
        gradlew = self.project / "gradlew"
        _write_executable(
            gradlew,
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import pathlib, subprocess, sys, time
                if "--version" in sys.argv[1:]:
                    print("Gradle 8.7")
                    sys.exit(0)
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
                time.sleep(60)
                """
            ),
        )

        with self.assertRaises(Fault) as ctx:
            android_build.handle(
                "android_build",
                {"timeoutSeconds": 1},
                self.project,
                self.home,
            )
        self.assertEqual(ctx.exception.code, "GRADLE_TIMEOUT")
        self.assertEqual(ctx.exception.exit_code, 4)

        self.assertTrue(child_pid_file.exists())
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        # Give OS a brief moment to reap the killed child process.
        alive = True
        for _ in range(20):
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        self.assertFalse(alive, "Child process should have been terminated on timeout")

    def test_build_failure_redacts_secrets_urls_and_paths(self) -> None:
        gradlew = self.project / "gradlew"
        _write_executable(
            gradlew,
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import sys
                if "--version" in sys.argv[1:]:
                    print("Gradle 8.7")
                    sys.exit(0)
                sys.stderr.write(
                    "FAILURE: Could not resolve https://alice:s3cret@maven.example.com/repo "
                    "token=abc123xyz at {self.project}/app/build.gradle\\n"
                )
                sys.exit(1)
                """
            ),
        )

        with self.assertRaises(Fault) as ctx:
            android_build.handle("android_build", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "GRADLE_BUILD_FAILED")
        self.assertEqual(ctx.exception.exit_code, 4)
        msg = ctx.exception.message
        self.assertNotIn("https://", msg)
        self.assertNotIn("s3cret", msg)
        self.assertNotIn("abc123xyz", msg)
        self.assertNotIn(str(self.project), msg)

    def test_build_stale_apk_rejected(self) -> None:
        apk = self.project / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
        apk.parent.mkdir(parents=True, exist_ok=True)
        apk.write_bytes(b"old-apk")
        old_time = time.time() - 3600
        os.utime(apk, (old_time, old_time))

        gradlew = self.project / "gradlew"
        _write_executable(
            gradlew,
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import sys
                if "--version" in sys.argv[1:]:
                    print("Gradle 8.7")
                sys.exit(0)
                """
            ),
        )

        with self.assertRaises(Fault) as ctx:
            android_build.handle("android_build", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "STALE_ARTIFACT")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_build_symlink_apk_rejected(self) -> None:
        outside = self.root / "outside.apk"
        outside.write_bytes(b"outside")
        gradlew = self.project / "gradlew"
        _write_executable(
            gradlew,
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import os, pathlib, sys
                if "--version" in sys.argv[1:]:
                    print("Gradle 8.7")
                    sys.exit(0)
                out = pathlib.Path("app/build/outputs/apk/debug/app-debug.apk")
                out.parent.mkdir(parents=True, exist_ok=True)
                os.symlink({str(outside)!r}, out)
                """
            ),
        )

        with self.assertRaises(Fault) as ctx:
            android_build.handle("android_build", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "INVALID_ARTIFACT_PATH")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_invalid_arguments_rejected(self) -> None:
        cases = [
            {"path": "../escape"},
            {"path": "/tmp"},
            {"module": "-x"},
            {"module": "app;rm"},
            {"flavor": "release"},
            {"flavor": "freeRelease"},
            {"flavor": "bad-flavor"},
            {"offline": "yes"},
            {"timeoutSeconds": 0},
            {"timeoutSeconds": 9999},
            {"timeoutSeconds": True},
        ]
        for bad_args in cases:
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(Fault) as ctx:
                    android_build.handle("android_build", bad_args, self.project, self.home)
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
                self.assertEqual(ctx.exception.exit_code, 2)
                self.assertNotIn(str(self.project), ctx.exception.message)

    def test_unknown_tool_rejected(self) -> None:
        with self.assertRaises(Fault) as ctx:
            android_build.handle("android_release", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "UNKNOWN_TOOL")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_doctor_reports_detected_toolchain_without_paths(self) -> None:
        gradlew = self.project / "gradlew"
        _write_executable(
            gradlew,
            f"#!{sys.executable}\nprint('Gradle 8.7')\n",
        )
        fake_jdk = self.root / "jdk"
        _write_executable(
            fake_jdk / "bin" / "java",
            f"#!{sys.executable}\nimport sys\nsys.stderr.write('openjdk version \"17.0.10\"\\n')\n",
        )
        fake_sdk = self.root / "sdk"
        (fake_sdk / "build-tools").mkdir(parents=True)
        _write_executable(
            fake_sdk / "platform-tools" / "adb",
            f"#!{sys.executable}\nprint('Android Debug Bridge version 1.0.41')\n",
        )
        _write_executable(
            fake_sdk / "emulator" / "emulator",
            f"#!{sys.executable}\nprint('emulator')\n",
        )

        env = {
            "PATH": "",
            "JAVA_HOME": str(fake_jdk),
            "ANDROID_HOME": str(fake_sdk),
            "ANDROID_SDK_ROOT": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            report = android_build.handle("android_doctor", {}, self.project, self.home)

        serialized = json.dumps(report)
        self.assertNotIn(str(self.root), serialized)
        self.assertEqual(report["status"], "ok")
        self.assertTrue(report["readyForBuild"])
        self.assertTrue(report["wrapper"]["present"])
        self.assertTrue(report["wrapper"]["executable"])
        self.assertEqual(report["wrapper"]["version"], "8.7")
        self.assertTrue(report["jdk"]["available"])
        self.assertEqual(report["jdk"]["source"], "JAVA_HOME")
        self.assertEqual(report["jdk"]["version"], "17.0.10")
        self.assertTrue(report["sdk"]["detected"])
        self.assertEqual(report["sdk"]["source"], "ANDROID_HOME")
        self.assertTrue(report["sdk"]["hasPlatformTools"])
        self.assertTrue(report["sdk"]["hasEmulator"])
        self.assertTrue(report["sdk"]["hasBuildTools"])
        self.assertTrue(report["adb"]["available"])
        self.assertEqual(report["adb"]["source"], "sdk")
        self.assertEqual(report["adb"]["version"], "1.0.41")
        self.assertTrue(report["emulator"]["available"])
        self.assertEqual(report["emulator"]["source"], "sdk")

    def test_doctor_succeeds_when_optional_tools_missing(self) -> None:
        env = {
            "PATH": "",
            "JAVA_HOME": "",
            "ANDROID_HOME": "",
            "ANDROID_SDK_ROOT": "",
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            android_build.Path, "home", return_value=self.root / "no-home"
        ):
            report = android_build.handle("android_doctor", {}, self.project, self.home)

        self.assertEqual(report["status"], "ok")
        self.assertFalse(report["readyForBuild"])
        self.assertFalse(report["wrapper"]["present"])
        self.assertFalse(report["gradle"]["available"])
        self.assertFalse(report["jdk"]["available"])
        self.assertFalse(report["sdk"]["detected"])
        self.assertFalse(report["adb"]["available"])
        self.assertFalse(report["emulator"]["available"])
        self.assertGreaterEqual(len(report["notes"]), 1)


if __name__ == "__main__":
    unittest.main()

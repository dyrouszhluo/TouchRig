"""Private toolchain configuration stays local to the Android subprocesses."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apploop.android_build import _gradle_binary
from apploop.android_wire import android_env, sdk_tool


class PrivateToolchain(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / ".apploop/toolchains/android"
        self.root.mkdir(mode=0o700, parents=True)
        self.marker = self.root / "active-gradle"
        self.marker.write_text("gradle-8.11.1\n")
        self.marker.chmod(0o600)
        for name in ("gradle-8.11.1/bin/gradle", "sdk/platform-tools/adb"):
            program = self.root / name
            program.parent.mkdir(parents=True)
            program.write_text("#!/bin/sh\nexit 0\n")
            program.chmod(0o700)
        override = patch.dict(os.environ, {"HOME": str(self.home), "PATH": "", "ANDROID_SERIAL": "unused"}, clear=True)
        override.start()
        self.addCleanup(override.stop)

    def test_scopes_gradle_sdk_and_emulator(self):
        env = android_env()
        self.assertNotIn("ANDROID_HOME", os.environ)
        self.assertIn("ANDROID_SERIAL", os.environ)
        self.assertNotIn("ANDROID_SERIAL", env)
        self.assertEqual(env["ANDROID_AVD_HOME"], str(self.root / "user/avd"))
        self.assertEqual(env["GRADLE_USER_HOME"], str(self.root / "gradle-home"))
        self.assertEqual(sdk_tool("adb"), str(self.root / "sdk/platform-tools/adb"))
        self.assertEqual(_gradle_binary(), (str(self.root / "gradle-8.11.1/bin/gradle"), "GRADLE_HOME"))

    def test_respects_environment_and_system_override(self):
        for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "APPLOOP_ANDROID_TOOLCHAIN"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "system"}):
                self.assertNotIn("GRADLE_HOME", android_env())
        with patch.dict(os.environ, {"JAVA_HOME": "/explicit/jdk", "ANDROID_AVD_HOME": "/elsewhere"}):
            self.assertEqual(android_env()["JAVA_HOME"], "/explicit/jdk")
            self.assertEqual(android_env()["ANDROID_AVD_HOME"], "/elsewhere")

    def test_rejects_untrusted_or_malformed_marker(self):
        self.marker.chmod(0o666)
        self.assertNotIn("GRADLE_HOME", android_env())
        self.marker.chmod(0o600)
        for value in ("../../gradle-8.11.1", "export PATH=.", "gradle-8.x", "gradle-8.11; run", "9" * 100):
            self.marker.write_text(value)
            self.assertNotIn("GRADLE_HOME", android_env())
        self.marker.unlink()
        target = self.home / "foreign"
        target.write_text("gradle-8.11.1")
        self.marker.symlink_to(target)
        self.assertNotIn("GRADLE_HOME", android_env())

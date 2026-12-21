import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from apploop import runner


class AcceptanceContractTests(unittest.TestCase):
    def test_source_digest_tracks_source_content_and_ignores_external_links_and_caches(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "project"
            root.mkdir()
            external = base / "external.swift"
            external.write_text("external")
            files = {
                "App.swift": "a",
                "App.xcodeproj/project.pbxproj": "b",
                "Sources/Bridge.mm": "c",
                "Package.resolved": "d",
                "App.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved": "f",
                "Assets.xcassets/Foo.imageset/Contents.json": "e",
            }

            def write(name, content):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)

            def digest():
                return runner._tree_digest(root, lambda: False, sources_only=True)

            for name, value in files.items():
                write(name, value)
            baseline = digest()
            self.assertEqual(len(baseline), 64)
            for name, value in files.items():
                write(name, value + " changed")
                self.assertNotEqual(digest(), baseline, name)
                write(name, value)

            (root / "External.swift").symlink_to(external)
            (root / "Foreign").symlink_to(base, target_is_directory=True)
            write(".git/HEAD", "ref: /outside")
            write("DerivedData/Generated.swift", "ignored")
            write("Vendor/Code.swift", "ignored")
            write("App.xcodeproj/project.xcworkspace/contents.xcworkspacedata", "ignored")
            self.assertEqual(digest(), baseline)
            self.assertTrue(runner._project_source_identity("App.xcodeproj", "App", False).startswith("project:"))

    def test_app_digest_tracks_binary_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_binary = root / "Demo"
            app_binary.write_bytes(b"first app")
            initial = runner._tree_digest(root, lambda: False)
            app_binary.write_bytes(b"new app")
            self.assertNotEqual(runner._tree_digest(root, lambda: False), initial)

    def test_doctor_reports_real_probe_fields_without_local_paths(self):
        outputs = {
            ("xcode-select", "-p"): "/Private/Xcode/Developer",
            ("xcodebuild", "-version"): "Xcode 27.3\nBuild version 27C47",
            ("xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"): None,
            ("xcodebuild", "-version", "-sdk", "iphonesimulator"):
                "SDKVersion: 27.3\nProductBuildVersion: 24C60\nPath: /Private/SDK",
            ("xcrun", "--find", "simctl"): "/Private/Xcode/simctl",
            ("xcrun", "simctl", "list", "runtimes", "--json"): json.dumps({"runtimes": [
                {"platform": "iOS", "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-3",
                 "version": "27.3", "buildversion": "24C60", "isAvailable": True,
                 "bundlePath": "/Private/Runtime"},
            ]}),
        }
        with patch.object(runner, "_doctor_command", side_effect=lambda *args: outputs[args]):
            with patch.object(runner.shutil, "which", return_value="/fake/tool"):
                doctor = runner.doctor(Path.cwd())
        self.assertTrue(doctor["ok"])
        self.assertNotIn("/Private", json.dumps(doctor))
        checks = {check["name"]: check for check in doctor["checks"]}
        self.assertEqual(checks["iphoneSimulatorSDK"]["build"], "24C60")
        self.assertEqual(checks["iosSimulatorRuntimes"]["runtimes"][0]["build"], "24C60")

    def test_doctor_uses_bounded_field_queries_when_xcodebuild_is_busy(self):
        with patch.object(runner, "_doctor_command", side_effect=["27.3", "24C60"]) as probe:
            self.assertEqual(runner._simulator_sdk(), {"SDKVersion": "27.3", "ProductBuildVersion": "24C60"})
        self.assertEqual([item.args for item in probe.call_args_list], [
            ("xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"),
            ("xcrun", "--sdk", "iphonesimulator", "--show-sdk-build-version"),
        ])
        with patch.object(runner, "_doctor_command", side_effect=["27.3", None, None]):
            self.assertEqual(runner._simulator_sdk(), {"SDKVersion": "27.3", "ProductBuildVersion": None})
        with patch.object(runner, "_doctor_command", side_effect=["/Private/SDK", "bad: path", None]):
            self.assertEqual(runner._simulator_sdk(), {"SDKVersion": None, "ProductBuildVersion": None})

    def test_doctor_handles_missing_toolchain_and_probe_timeout(self):
        with patch.object(runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("xcode", 4)) as run:
            with patch.object(runner.shutil, "which", return_value=None):
                doctor = runner.doctor(Path.cwd())
        self.assertEqual(doctor["exitCode"], 3)
        self.assertTrue(doctor["offlineCheckAvailable"])
        self.assertIn("xcode-select", doctor["missing"])
        self.assertIn("simctl", doctor["missing"])
        self.assertTrue(all(call.kwargs["timeout"] == runner.DOCTOR_TIMEOUT for call in run.call_args_list))

    def test_verbose_provider_command_cannot_block_on_output_pipes(self):
        runner._run_subprocess_bounded(
            [sys.executable, "-c", "import os; os.write(1, b'x' * 1000000); os.write(2, b'y' * 1000000)"],
            2.0, lambda: False, "TEST_ERROR", "fixture",
        )


if __name__ == "__main__":
    unittest.main()

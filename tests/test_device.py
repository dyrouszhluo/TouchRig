"""Unit tests for apploop.device using mocked subprocess and temporary directories."""

from __future__ import annotations

import fcntl
import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apploop.device import Device, DeviceError, _DEVICE_INTENT, _DEVICE_JOURNAL, recover_device


_SIMCTL_LIST_SAMPLE = {
    "runtimes": [
        {
            "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-18-2",
            "version": "18.2",
            "platform": "iOS",
            "isAvailable": True,
            "supportedDeviceTypes": [
                {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16", "name": "iPhone 16"}
            ],
        },
        {
            "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-3",
            "version": "27.3",
            "platform": "iOS",
            "isAvailable": True,
            "supportedDeviceTypes": [
                {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-SE-3rd-generation", "name": "iPhone SE"},
                {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17", "name": "iPhone 17"},
            ],
        },
        {
            "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-28-0",
            "version": "28.0",
            "platform": "iOS",
            "isAvailable": False,
        },
    ],
    "devicetypes": [],
    "devices": {
        "com.apple.CoreSimulator.SimRuntime.iOS-27-3": [
            {"udid": "11111111-1111-1111-1111-111111111111", "name": "Existing iPhone", "state": "Booted"}
        ]
    },
}


class _MockSimctl:
    def __init__(self, responses: dict[str, tuple[int, str, str]]):
        self.responses = responses
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def __call__(self, cmd, stdout=None, stderr=None, env=None, start_new_session=False):
        self.calls.append((cmd, env))
        subcmd = cmd[2] if len(cmd) > 2 else ""
        rc, out, err = self.responses.get(subcmd, (0, "", ""))
        if stdout is not None and out:
            stdout.write(out.encode("utf-8"))
            stdout.flush()
        if stderr is not None and err:
            stderr.write(err.encode("utf-8"))
            stderr.flush()

        proc = mock.MagicMock()
        proc.poll.return_value = rc
        proc.wait.return_value = rc
        return proc


class TestDevice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.lock_path = self.root / "device.lock"
        self.fake_udid = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"

    def tearDown(self):
        self.tmp.cleanup()

    def _base_responses(self, container_dir: Path) -> dict[str, tuple[int, str, str]]:
        return {
            "list": (0, json.dumps(_SIMCTL_LIST_SAMPLE), ""),
            "create": (0, f"{self.fake_udid}\n", ""),
            "boot": (0, "", ""),
            "bootstatus": (0, "", ""),
            "install": (0, "", ""),
            "get_app_container": (0, f"{container_dir}\n", ""),
            "launch": (0, "dev.apploop.scanlogin: 43210\n", ""),
            "io": (0, "", ""),
            "terminate": (0, "", ""),
            "shutdown": (0, "", ""),
            "delete": (0, "", ""),
        }

    def test_full_lifecycle_creates_disposable_ios27_device_and_cleans_up(self):
        container = self.root / "container"
        container.mkdir()
        app = self.root / "ScanLogin.app"
        app.mkdir()
        (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "dev.apploop.scanlogin"}))
        dylib = self.root / "libui.dylib"
        dylib.write_bytes(b"fake")
        shot = self.root / "shots" / "s1.png"

        simctl = _MockSimctl(self._base_responses(container))
        with mock.patch("apploop.device.subprocess.Popen", side_effect=simctl):
            with Device(self.work, lambda: False, lock_path=self.lock_path) as dev:
                self.assertEqual(dev.udid, self.fake_udid)
                journal = json.loads((self.work / _DEVICE_JOURNAL).read_text())
                create = next(cmd for cmd, _ in simctl.calls if cmd[2] == "create")
                self.assertEqual(journal, {"udid": self.fake_udid, "name": create[3]})
                self.assertRegex(journal["name"], r"\Aapploop-[a-f0-9]{32}\Z")
                docs = dev.install(app, "dev.apploop.scanlogin")
                self.assertEqual(docs, container / "Documents")
                self.assertTrue(docs.is_dir())

                with mock.patch.dict(os.environ, {"SIMCTL_CHILD_UNEXPECTED": "inherited"}):
                    pid = dev.launch(
                        "dev.apploop.scanlogin",
                        {"APPLOOP_LOGIN_URL": "http://127.0.0.1:9999/login"},
                        [dylib],
                    )
                with self.assertRaises(DeviceError):
                    dev.launch("com.apple.Preferences", {}, [])
                self.assertEqual(pid, 43210)

                dev.screenshot(shot)
                dev.terminate("dev.apploop.scanlogin")

        self.assertEqual(dev.cleanup, "complete")
        self.assertFalse((self.work / _DEVICE_JOURNAL).exists())
        self.assertEqual(dev.udid, "")
        with self.assertRaises(DeviceError):
            dev.screenshot(shot)

        # Verify create selected iOS 27.3 + iPhone 17 (not existing simulator)
        create_cmd = next(cmd for cmd, _ in simctl.calls if cmd[2] == "create")
        self.assertIn("com.apple.CoreSimulator.SimDeviceType.iPhone-17", create_cmd)
        self.assertIn("com.apple.CoreSimulator.SimRuntime.iOS-27-3", create_cmd)

        # Verify launch passed SIMCTL_CHILD_* env and DYLD_INSERT_LIBRARIES
        _, launch_env = next((cmd, env) for cmd, env in simctl.calls if cmd[2] == "launch")
        self.assertEqual(launch_env["SIMCTL_CHILD_APPLOOP_LOGIN_URL"], "http://127.0.0.1:9999/login")
        self.assertEqual(launch_env["SIMCTL_CHILD_DYLD_INSERT_LIBRARIES"], str(dylib.resolve()))
        self.assertNotIn("SIMCTL_CHILD_UNEXPECTED", launch_env)

        # Verify shutdown and delete were called on disposable UDID
        subcmds = [cmd[2] for cmd, _ in simctl.calls]
        self.assertIn("shutdown", subcmds)
        self.assertIn("delete", subcmds)

    def test_flock_serializes_concurrent_instances(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch("apploop.device.POLL_INTERVAL", 0.005):
                with self.assertRaises(DeviceError):
                    with Device(self.work, lambda: False, lock_path=self.lock_path, lock_timeout=0.02):
                        pass
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_boot_failure_triggers_cleanup_and_releases_lock(self):
        responses = self._base_responses(self.root / "c")
        responses["bootstatus"] = (1, "", "boot failed")
        simctl = _MockSimctl(responses)
        dev = Device(self.work, lambda: False, lock_path=self.lock_path)
        with mock.patch("apploop.device.subprocess.Popen", side_effect=simctl):
            with self.assertRaises(DeviceError):
                dev.__enter__()
        self.assertEqual(dev.cleanup, "complete")
        subcmds = [cmd[2] for cmd, _ in simctl.calls]
        self.assertIn("delete", subcmds)

        # Lock must be released so we can acquire it non-blocking
        fd = os.open(str(self.lock_path), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_cancellation_during_create_deletes_the_returned_udid(self):
        cancelled = False
        simctl = _MockSimctl(self._base_responses(self.root / "c"))

        def popen(cmd, **kwargs):
            nonlocal cancelled
            if cmd[2] == "create":
                cancelled = True
            return simctl(cmd, **kwargs)

        dev = Device(self.work, lambda: cancelled, lock_path=self.lock_path)
        with mock.patch("apploop.device.subprocess.Popen", side_effect=popen):
            with self.assertRaises(InterruptedError):
                dev.__enter__()
        self.assertEqual([cmd[2] for cmd, _ in simctl.calls], ["list", "create", "shutdown", "delete"])
        self.assertEqual(simctl.calls[-1][0][-1], self.fake_udid)
        self.assertEqual(dev.udid, "")
        self.assertEqual(dev.cleanup, "complete")

    def test_cleanup_marks_failed_when_delete_fails(self):
        responses = self._base_responses(self.root / "c")
        responses["delete"] = (1, "", "delete failed")
        simctl = _MockSimctl(responses)
        with mock.patch("apploop.device.subprocess.Popen", side_effect=simctl):
            with Device(self.work, lambda: False, lock_path=self.lock_path) as dev:
                pass
        self.assertEqual(dev.cleanup, "failed")
        self.assertTrue((self.work / _DEVICE_JOURNAL).is_file())

    def test_recovery_rejects_corrupt_journal(self):
        self.work.mkdir(mode=0o700)
        journal = self.work / _DEVICE_JOURNAL
        journal.touch(mode=0o600)
        with mock.patch("apploop.device._run_simctl") as simctl:
            for content in ("{", 'null', '{"udid": "-all", "name": "apploop-personal"}'):
                with self.subTest(content=content):
                    journal.write_text(content)
                    self.assertFalse(recover_device(self.work))
            journal.rename(self.work / "target")
            journal.symlink_to("target")
            self.assertFalse(recover_device(self.work))
            simctl.assert_not_called()

    def test_recovery_requires_unique_udid_and_name_match(self):
        self.work.mkdir(mode=0o700)
        journal = self.work / _DEVICE_JOURNAL
        journal.touch(mode=0o600)
        owned = {"udid": self.fake_udid, "name": "apploop-0123456789abcdef0123456789abcdef"}
        journal.write_text(json.dumps(owned))
        for devices in ([], [{**owned, "name": "Personal iPhone"}],
                        [{**owned, "udid": "11111111-1111-1111-1111-111111111111"}],
                        [owned, owned]):
            with self.subTest(devices=devices), mock.patch("apploop.device._run_simctl", return_value=(
                0, json.dumps({"devices": {"iOS": devices}}), "",
            )) as simctl:
                self.assertFalse(recover_device(self.work))
                simctl.assert_called_once()
                self.assertEqual(simctl.call_args.args[0], ["list", "devices", "-j"])
                self.assertTrue(journal.exists())

    def test_recovery_retains_journal_when_delete_fails(self):
        self.work.mkdir(mode=0o700)
        journal = self.work / _DEVICE_JOURNAL
        journal.touch(mode=0o600)
        owned = {"udid": self.fake_udid, "name": "apploop-0123456789abcdef0123456789abcdef"}
        journal.write_text(json.dumps(owned))
        with mock.patch("apploop.device._run_simctl", side_effect=[
            (0, json.dumps({"devices": {"iOS": [owned]}}), ""), (0, "", ""), (1, "", "delete failed"),
        ]):
            self.assertFalse(recover_device(self.work))
        self.assertTrue(journal.exists())

    def test_ipad_boot_lock_release_preserves_preview_ownership_and_cleanup(self):
        responses = self._base_responses(self.root / "container")
        listing = json.loads(responses["list"][1])
        ipad = "com.apple.CoreSimulator.SimDeviceType.iPad-Pro"
        listing["runtimes"][1]["supportedDeviceTypes"].append({"identifier": ipad})
        responses["list"] = (0, json.dumps(listing), "")
        simctl = _MockSimctl(responses)
        with mock.patch("apploop.device.subprocess.Popen", side_effect=simctl):
            with Device(self.work, lock_path=self.lock_path, model="ipad") as device:
                device.release_boot_lock()
                with self.lock_path.open("rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                device.verify_ownership()
                (self.work / _DEVICE_JOURNAL).write_text("{}")
                with self.assertRaises(DeviceError):
                    device.verify_ownership()
        self.assertEqual(device.cleanup, "complete")
        self.assertIn(ipad, next(cmd for cmd, _ in simctl.calls if cmd[2] == "create"))

    def test_session_recovery_resolves_a_verified_creation_intent(self):
        self.work.mkdir(mode=0o700)
        intent = self.work / _DEVICE_INTENT
        intent.touch(mode=0o600)
        owned = {"udid": self.fake_udid, "name": "apploop-0123456789abcdef0123456789abcdef"}
        intent.write_text(json.dumps({"name": owned["name"]}))
        with mock.patch("apploop.device._run_simctl", side_effect=[
            (0, json.dumps({"devices": {"iOS": [owned]}}), ""), (0, "", ""), (0, "", ""),
        ]) as simctl:
            self.assertFalse(recover_device(self.work))
            simctl.assert_not_called()
            self.assertTrue(recover_device(self.work, allow_intent=True))
        self.assertFalse(intent.exists())

    def test_recovery_refuses_symlink_in_place_of_scratch_root(self):
        self.work.mkdir(mode=0o700)
        journal = self.work / _DEVICE_JOURNAL
        journal.touch(mode=0o600)
        owned = {"udid": self.fake_udid, "name": "apploop-0123456789abcdef0123456789abcdef"}
        journal.write_text(json.dumps(owned))
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "contents").write_text("data")
        (self.work / "derived").symlink_to(outside, target_is_directory=True)
        (self.work / "tmp").mkdir()
        with mock.patch("apploop.device._run_simctl", side_effect=[
            (0, json.dumps({"devices": {"iOS": [owned]}}), ""), (0, "", ""), (0, "", ""),
        ]):
            self.assertFalse(recover_device(self.work))
        self.assertFalse(journal.exists())
        self.assertFalse((self.work / "tmp").exists())
        self.assertTrue((self.work / "derived").is_symlink())
        self.assertEqual((outside / "contents").read_text(), "data")

    def test_validation_and_cancellation(self):
        with self.assertRaises(InterruptedError):
            with Device(self.work, lambda: True, lock_path=self.lock_path):
                pass

        responses = self._base_responses(self.root / "c")
        simctl = _MockSimctl(responses)
        with mock.patch("apploop.device.subprocess.Popen", side_effect=simctl):
            with Device(self.work, lambda: False, lock_path=self.lock_path) as dev:
                with self.assertRaises(ValueError):
                    dev.install(self.root / "not_an_app", "dev.apploop.scanlogin")
                with self.assertRaises(ValueError):
                    dev.launch("-bad-bundle", {}, [])
                with self.assertRaises(ValueError):
                    dev.launch("dev.apploop.scanlogin", {"BAD-KEY": "1"}, [])
                with self.assertRaises(ValueError):
                    dev.launch("dev.apploop.scanlogin", {}, [self.root / "missing.dylib"])


if __name__ == "__main__":
    unittest.main()

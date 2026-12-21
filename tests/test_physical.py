"""Offline deterministic unit tests for apploop.physical."""

from __future__ import annotations

import json
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest import mock

from apploop import physical
from apploop.extension_api import Fault

_IPHONE_UUID = "11111111-2222-3333-4444-555555555555"
_IPAD_UUID = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
_SIM_UUID = "99999999-8888-7777-6666-555555555555"
_MAC_UUID = "12345678-1234-1234-1234-1234567890AB"


def _make_devicectl_list_payload() -> dict:
    return {
        "info": {"outcome": "success", "jsonVersion": 6},
        "result": {
            "devices": [
                {
                    "identifier": _IPHONE_UUID,
                    "hardwareProperties": {
                        "reality": "physical",
                        "platform": "iOS",
                        "productType": "iPhone16,1",
                        "serialNumber": "SECRET_SERIAL_123",
                        "udid": "00008130-0011223344556677",
                        "ecid": 987654321,
                    },
                    "deviceProperties": {
                        "name": "Alice's Private iPhone",
                        "osVersionNumber": "18.2",
                        "developerModeStatus": "enabled",
                    },
                    "connectionProperties": {
                        "pairingState": "paired",
                        "tunnelState": "connected",
                        "localHostnames": ["alices-iphone.local"],
                    },
                },
                {
                    "identifier": _IPAD_UUID,
                    "properties": {
                        "hardware": {
                            "reality": "physical",
                            "platform": "iPadOS",
                            "productType": "iPad14,1",
                            "serialNumber": "SECRET_IPAD_SERIAL",
                        },
                        "device": {
                            "name": "Lab iPad",
                            "osVersionNumber": "18.1",
                            "developerModeStatus": "enabled",
                        },
                        "connection": {
                            "pairingState": "paired",
                            "tunnelState": "available",
                        },
                    },
                },
                {
                    "identifier": _SIM_UUID,
                    "hardwareProperties": {
                        "reality": "simulated",
                        "platform": "iOS",
                        "productType": "iPhone16,1",
                    },
                    "deviceProperties": {
                        "name": "iPhone 16 Simulator",
                        "osVersionNumber": "18.2",
                    },
                    "connectionProperties": {
                        "pairingState": "paired",
                        "tunnelState": "connected",
                    },
                },
                {
                    "identifier": _MAC_UUID,
                    "hardwareProperties": {
                        "reality": "physical",
                        "platform": "macOS",
                        "productType": "Mac15,3",
                    },
                    "deviceProperties": {
                        "name": "My MacBook Pro",
                        "osVersionNumber": "15.2",
                    },
                    "connectionProperties": {
                        "pairingState": "paired",
                        "tunnelState": "connected",
                    },
                },
            ]
        },
    }


def _create_app_bundle(
    root: Path,
    rel_path: str = "build/Demo.app",
    *,
    bundle_id: str = "com.example.demo",
    executable: str = "Demo",
    platform_name: str = "iphoneos",
) -> Path:
    app_dir = root / rel_path
    app_dir.mkdir(parents=True, exist_ok=True)
    plist = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleExecutable": executable,
        "DTPlatformName": platform_name,
        "CFBundleSupportedPlatforms": [
            "iPhoneOS" if platform_name == "iphoneos" else "iPhoneSimulator"
        ],
    }
    with open(app_dir / "Info.plist", "wb") as handle:
        plistlib.dump(plist, handle)
    exec_file = app_dir / executable
    exec_file.write_bytes(b"\xcf\xfa\xed\xfe")
    return app_dir


class FakeRunner:
    """Deterministic fake for physical._run_command."""

    def __init__(
        self,
        *,
        devices_payload: dict | None = None,
        vtool_stdout: str = "platform IOS\nminos 17.0\nsdk 18.2\n",
        vtool_rc: int = 0,
        codesign_verify_rc: int = 0,
        codesign_dv_stderr: str = "Authority=Apple Development: Test Team (ABC123)\n",
        codesign_dv_rc: int = 0,
        launch_pid: int = 4242,
        launch_executable: str = "file:///private/var/containers/Bundle/Application/UUID/Demo.app/Demo",
        running_processes: list | None = None,
        installed_apps: list | None = None,
        terminate_rc: int = 0,
        list_devices_rc: int = 0,
    ) -> None:
        self.devices_payload = (
            devices_payload
            if devices_payload is not None
            else _make_devicectl_list_payload()
        )
        self.vtool_stdout = vtool_stdout
        self.vtool_rc = vtool_rc
        self.codesign_verify_rc = codesign_verify_rc
        self.codesign_dv_stderr = codesign_dv_stderr
        self.codesign_dv_rc = codesign_dv_rc
        self.launch_pid = launch_pid
        self.launch_executable = launch_executable
        self.running_processes = (
            running_processes
            if running_processes is not None
            else [
                {
                    "processIdentifier": launch_pid,
                    "executable": launch_executable,
                }
            ]
        )
        self.installed_apps = (
            installed_apps
            if installed_apps is not None
            else [{"bundleIdentifier": "com.example.demo"}]
        )
        self.terminate_rc = terminate_rc
        self.list_devices_rc = list_devices_rc
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], *, timeout: int = 60
    ) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        if argv[:2] == ["xcrun", "vtool"]:
            return subprocess.CompletedProcess(
                argv, self.vtool_rc, stdout=self.vtool_stdout, stderr=""
            )
        if argv[:2] == ["codesign", "--verify"]:
            return subprocess.CompletedProcess(
                argv, self.codesign_verify_rc, stdout="", stderr=""
            )
        if argv[:2] == ["codesign", "-dv"]:
            return subprocess.CompletedProcess(
                argv, self.codesign_dv_rc, stdout="", stderr=self.codesign_dv_stderr
            )
        if argv[:2] == ["xcrun", "devicectl"]:
            out_idx = argv.index("--json-output") + 1
            out_path = argv[out_idx]
            sub = argv[out_idx + 1 :]
            if sub[:2] == ["list", "devices"]:
                Path(out_path).write_text(
                    json.dumps(self.devices_payload), encoding="utf-8"
                )
                return subprocess.CompletedProcess(
                    argv, self.list_devices_rc, stdout="", stderr=""
                )
            if sub[:3] == ["device", "install", "app"]:
                payload = {
                    "info": {"outcome": "success"},
                    "result": {"installedApplications": []},
                }
                Path(out_path).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if sub[:3] == ["device", "process", "launch"]:
                payload = {
                    "info": {"outcome": "success"},
                    "result": {
                        "process": {
                            "processIdentifier": self.launch_pid,
                            "executable": self.launch_executable,
                        }
                    },
                }
                Path(out_path).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if sub[:3] == ["device", "info", "processes"]:
                payload = {
                    "info": {"outcome": "success"},
                    "result": {"runningProcesses": self.running_processes},
                }
                Path(out_path).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if sub[:3] == ["device", "process", "terminate"]:
                payload = {
                    "info": {
                        "outcome": "success" if self.terminate_rc == 0 else "failed"
                    },
                    "result": {},
                }
                Path(out_path).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(
                    argv, self.terminate_rc, stdout="", stderr=""
                )
            if sub[:3] == ["device", "info", "apps"]:
                payload = {
                    "info": {"outcome": "success"},
                    "result": {"apps": self.installed_apps},
                }
                Path(out_path).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {argv}")


class PhysicalToolTests(unittest.TestCase):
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
        names = [t["name"] for t in physical.TOOLS]
        self.assertEqual(
            names,
            [
                "apploop_physical_devices",
                "apploop_physical_install",
                "apploop_physical_start",
                "apploop_physical_stop",
                "apploop_physical_status",
            ],
        )
        for entry in physical.TOOLS[1:]:
            self.assertIn("allowDevice", entry["inputSchema"]["required"])

    def test_devices_filters_simulators_and_redacts_sensitive_fields(self) -> None:
        runner = FakeRunner()
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            res = physical.handle("physical_devices", {}, self.project, self.home)

        self.assertTrue(res["ok"])
        self.assertEqual(len(res["devices"]), 2)
        ids = {d["device"] for d in res["devices"]}
        self.assertEqual(ids, {_IPHONE_UUID, _IPAD_UUID})

        serialized = json.dumps(res)
        for secret in (
            "SECRET_SERIAL_123",
            "SECRET_IPAD_SERIAL",
            "00008130-0011223344556677",
            "Alice",
            "Lab iPad",
            "alices-iphone.local",
            _SIM_UUID,
            _MAC_UUID,
        ):
            self.assertNotIn(secret, serialized)

    def test_devices_coredevice_unavailable_maps_to_exit_3(self) -> None:
        err_payload = {
            "error": {"code": 2, "domain": "com.apple.coredevice.devicectl"},
            "errorSignature": "(com.apple.coredevice.devicectl 2 (com.apple.Mercury.error 1001))",
            "info": {"outcome": "failed"},
        }
        runner = FakeRunner(devices_payload=err_payload, list_devices_rc=1)
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            with self.assertRaises(Fault) as ctx:
                physical.handle("physical_devices", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "COREDEVICE_UNAVAILABLE")
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_install_requires_allow_device(self) -> None:
        _create_app_bundle(self.project)
        with self.assertRaises(Fault) as ctx:
            physical.handle(
                "physical_install",
                {"device": _IPHONE_UUID, "app": "build/Demo.app", "allowDevice": False},
                self.project,
                self.home,
            )
        self.assertEqual(ctx.exception.code, "DEVICE_NOT_ALLOWED")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_install_rejects_traversal_and_absolute_paths(self) -> None:
        for bad_path in ("/tmp/Evil.app", "../outside.app", "build/../../outside.app"):
            with self.assertRaises(Fault) as ctx:
                physical.handle(
                    "physical_install",
                    {"device": _IPHONE_UUID, "app": bad_path, "allowDevice": True},
                    self.project,
                    self.home,
                )
            self.assertEqual(ctx.exception.code, "INVALID_APP_PATH")
            self.assertNotIn(str(self.project), ctx.exception.message)

    def test_install_rejects_simulator_plist_and_binary(self) -> None:
        _create_app_bundle(
            self.project, rel_path="build/Sim.app", platform_name="iphonesimulator"
        )
        with self.assertRaises(Fault) as ctx:
            physical.handle(
                "physical_install",
                {"device": _IPHONE_UUID, "app": "build/Sim.app", "allowDevice": True},
                self.project,
                self.home,
            )
        self.assertEqual(ctx.exception.code, "INVALID_APP_PLATFORM")

        _create_app_bundle(self.project, rel_path="build/SimBin.app")
        runner = FakeRunner(vtool_stdout="platform IOSSIMULATOR\nminos 17.0\n")
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            with self.assertRaises(Fault) as ctx:
                physical.handle(
                    "physical_install",
                    {
                        "device": _IPHONE_UUID,
                        "app": "build/SimBin.app",
                        "allowDevice": True,
                    },
                    self.project,
                    self.home,
                )
        self.assertEqual(ctx.exception.code, "INVALID_APP_PLATFORM")

    def test_install_rejects_unsigned_or_adhoc_bundle(self) -> None:
        _create_app_bundle(self.project)
        runner = FakeRunner(codesign_dv_stderr="Signature=adhoc\n")
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            with self.assertRaises(Fault) as ctx:
                physical.handle(
                    "physical_install",
                    {
                        "device": _IPHONE_UUID,
                        "app": "build/Demo.app",
                        "allowDevice": True,
                    },
                    self.project,
                    self.home,
                )
        self.assertEqual(ctx.exception.code, "INVALID_SIGNATURE")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_install_succeeds_for_signed_iphoneos_bundle(self) -> None:
        _create_app_bundle(self.project)
        runner = FakeRunner()
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            res = physical.handle(
                "physical_install",
                {"device": _IPHONE_UUID, "app": "build/Demo.app", "allowDevice": True},
                self.project,
                self.home,
            )
        self.assertEqual(
            res,
            {
                "ok": True,
                "device": _IPHONE_UUID,
                "app": "build/Demo.app",
                "bundleId": "com.example.demo",
                "installed": True,
            },
        )
        self.assertNotIn(str(self.project), json.dumps(res))

    def test_start_status_and_stop_owned_process(self) -> None:
        runner = FakeRunner(launch_pid=5150)
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            started = physical.handle(
                "physical_start",
                {
                    "device": _IPHONE_UUID,
                    "bundleId": "com.example.demo",
                    "allowDevice": True,
                },
                self.project,
                self.home,
            )
            self.assertEqual(
                started,
                {
                    "ok": True,
                    "device": _IPHONE_UUID,
                    "bundleId": "com.example.demo",
                    "pid": 5150,
                    "running": True,
                },
            )
            self.assertNotIn("/private/var", json.dumps(started))

            status = physical.handle(
                "physical_status",
                {
                    "device": _IPHONE_UUID,
                    "bundleId": "com.example.demo",
                    "allowDevice": True,
                },
                self.project,
                self.home,
            )
            self.assertEqual(
                status,
                {
                    "ok": True,
                    "device": _IPHONE_UUID,
                    "bundleId": "com.example.demo",
                    "installed": True,
                    "running": True,
                    "ownedPids": [5150],
                },
            )

            stopped = physical.handle(
                "physical_stop",
                {"device": _IPHONE_UUID, "pid": 5150, "allowDevice": True},
                self.project,
                self.home,
            )
            self.assertEqual(
                stopped,
                {
                    "ok": True,
                    "device": _IPHONE_UUID,
                    "pid": 5150,
                    "stopped": True,
                },
            )

            # Second stop must fail closed because ownership record was removed.
            with self.assertRaises(Fault) as ctx:
                physical.handle(
                    "physical_stop",
                    {"device": _IPHONE_UUID, "pid": 5150, "allowDevice": True},
                    self.project,
                    self.home,
                )
            self.assertEqual(ctx.exception.code, "PID_NOT_OWNED")

    def test_stop_fails_closed_on_unowned_or_reused_pid(self) -> None:
        runner = FakeRunner(launch_pid=7777)
        with mock.patch.object(physical, "_run_command", side_effect=runner):
            # Unowned PID
            with self.assertRaises(Fault) as ctx:
                physical.handle(
                    "physical_stop",
                    {"device": _IPHONE_UUID, "pid": 9999, "allowDevice": True},
                    self.project,
                    self.home,
                )
            self.assertEqual(ctx.exception.code, "PID_NOT_OWNED")

            # Start PID 7777, then simulate PID reuse by another binary
            physical.handle(
                "physical_start",
                {
                    "device": _IPHONE_UUID,
                    "bundleId": "com.example.demo",
                    "allowDevice": True,
                },
                self.project,
                self.home,
            )
            runner.running_processes = [
                {
                    "processIdentifier": 7777,
                    "executable": "file:///System/Library/CoreServices/SpringBoard.app/SpringBoard",
                }
            ]
            with self.assertRaises(Fault) as ctx:
                physical.handle(
                    "physical_stop",
                    {"device": _IPHONE_UUID, "pid": 7777, "allowDevice": True},
                    self.project,
                    self.home,
                )
            self.assertEqual(ctx.exception.code, "PID_OWNERSHIP_MISMATCH")

            # Ensure terminate was never called
            terminate_calls = [
                c for c in runner.calls if "terminate" in c
            ]
            self.assertEqual(terminate_calls, [])

    def test_unknown_tool_raises_fault(self) -> None:
        with self.assertRaises(Fault) as ctx:
            physical.handle("physical_erase", {}, self.project, self.home)
        self.assertEqual(ctx.exception.code, "UNKNOWN_TOOL")
        self.assertEqual(ctx.exception.exit_code, 2)


if __name__ == "__main__":
    unittest.main()

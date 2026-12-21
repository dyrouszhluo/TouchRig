"""Offline deterministic unit tests for apploop.physical_tests."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from apploop import physical_tests, pool
from apploop.extension_api import Fault

_DEVICE_UUID = "11111111-2222-3333-4444-555555555555"
_SECRET_UDID = "00008130-0011223344556677"
_SIM_UUID = "99999999-8888-7777-6666-555555555555"


def _devicectl_payload(
    *,
    uuid: str = _DEVICE_UUID,
    reality: str = "physical",
    platform: str = "iOS",
    pairing: str = "paired",
    dev_mode: str = "enabled",
    tunnel: str = "connected",
    udid: str | None = _SECRET_UDID,
) -> dict:
    hw = {"reality": reality, "platform": platform, "productType": "iPhone16,1"}
    if udid is not None:
        hw["udid"] = udid
    return {
        "info": {"outcome": "success"},
        "result": {
            "devices": [
                {
                    "identifier": uuid,
                    "hardwareProperties": hw,
                    "deviceProperties": {
                        "name": "Private iPhone",
                        "osVersionNumber": "18.2",
                        "developerModeStatus": dev_mode,
                    },
                    "connectionProperties": {
                        "pairingState": pairing,
                        "tunnelState": tunnel,
                    },
                }
            ]
        },
    }


def _summary_json(
    *,
    total: int = 3,
    passed: int = 3,
    failed: int = 0,
    skipped: int = 0,
    expected_failures: int = 0,
    result: str = "Passed",
    omit_optional: bool = False,
) -> str:
    data = {
        "title": "DemoTests",
        "result": result,
        "passedTests": passed,
        "failedTests": failed,
        "testFailures": [
            {
                "testName": "testSecret",
                "targetName": "DemoTests",
                "failureText": "RAW_APP_SECRET_LOG_DO_NOT_LEAK",
            }
        ]
        if failed
        else [],
    }
    if not omit_optional:
        data["totalTestCount"] = total
        data["skippedTests"] = skipped
        data["expectedFailures"] = expected_failures
    return json.dumps(data)


class PhysicalTestsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project = self.root / "proj"
        self.home = self.root / "home"
        self.project.mkdir()
        self.home.mkdir()
        (self.project / "Demo.xcodeproj").mkdir()
        (self.project / "Demo.xcworkspace").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_args(self, **overrides) -> dict:
        args = {
            "device": _DEVICE_UUID,
            "allowDevice": True,
            "path": "Demo.xcodeproj",
            "scheme": "DemoApp",
            "testPlan": "DeviceSmoke",
        }
        args.update(overrides)
        return args

    def test_tool_contract_and_unknown_tool(self) -> None:
        self.assertEqual(len(physical_tests.TOOLS), 1)
        spec = physical_tests.TOOLS[0]
        self.assertEqual(spec["name"], "apploop_physical_test")
        req = set(spec["inputSchema"]["required"])
        self.assertEqual(req, {"device", "allowDevice", "path", "scheme", "testPlan"})
        with self.assertRaises(Fault) as ctx:
            physical_tests.handle("physical_unknown", {}, self.project, self.home)
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_allow_device_required(self) -> None:
        for val in (False, None, "true"):
            with self.assertRaises(Fault) as ctx:
                physical_tests.handle(
                    "physical_test",
                    self._base_args(allowDevice=val),
                    self.project,
                    self.home,
                )
            self.assertEqual(ctx.exception.code, "DEVICE_NOT_ALLOWED")
            self.assertEqual(ctx.exception.exit_code, 2)

    def test_input_validation(self) -> None:
        bad_cases = [
            {"device": "not-a-uuid"},
            {"path": "/abs/Demo.xcodeproj"},
            {"path": "../Demo.xcodeproj"},
            {"path": "Missing.xcodeproj"},
            {"path": "Demo.app"},
            {"scheme": "-badScheme"},
            {"testPlan": "plan;rm -rf /"},
            {"onlyTesting": "-only-testing:Foo"},
            {"onlyTesting": "A/B/C/D"},
            {"timeoutSeconds": 0},
            {"timeoutSeconds": True},
            {"timeoutSeconds": 99999},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(Fault) as ctx:
                    physical_tests.handle(
                        "physical_test",
                        self._base_args(**case),
                        self.project,
                        self.home,
                    )
                self.assertEqual(ctx.exception.exit_code, 2)

    def test_device_gating_rejects_unready_or_simulator(self) -> None:
        cases = [
            (_devicectl_payload(reality="simulated"), "DEVICE_NOT_FOUND"),
            (_devicectl_payload(pairing="unpaired"), "DEVICE_NOT_PAIRED"),
            (_devicectl_payload(dev_mode="disabled"), "DEVELOPER_MODE_DISABLED"),
            (_devicectl_payload(tunnel="disconnected"), "DEVICE_UNAVAILABLE"),
            (_devicectl_payload(udid=None), "DEVICE_UDID_UNAVAILABLE"),
        ]
        for payload, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with mock.patch("apploop.physical._run_devicectl", return_value=payload):
                    with self.assertRaises(Fault) as ctx:
                        physical_tests.handle(
                            "physical_test", self._base_args(), self.project, self.home
                        )
                self.assertEqual(ctx.exception.code, expected_code)
                self.assertEqual(ctx.exception.exit_code, 3)
                self.assertNotIn(_SECRET_UDID, ctx.exception.message)

    def test_success_xcodebuild_and_summary(self) -> None:
        captured_argv: list[str] = []

        def fake_popen(argv, **kwargs):
            captured_argv.extend(argv)
            self.assertTrue(kwargs.get("start_new_session"))
            self.assertNotIn("shell", kwargs)
            rb_idx = argv.index("-resultBundlePath") + 1
            Path(argv[rb_idx]).mkdir(parents=True, exist_ok=True)
            dd_idx = argv.index("-derivedDataPath") + 1
            Path(argv[dd_idx]).mkdir(parents=True, exist_ok=True)
            proc = mock.MagicMock()
            proc.pid = 4242
            proc.wait.return_value = 0
            proc.poll.return_value = 0
            return proc

        xcresult_proc = subprocess.CompletedProcess(
            ["xcrun"], 0, stdout=_summary_json(total=4, passed=3, skipped=1), stderr=""
        )

        with mock.patch(
            "apploop.physical._run_devicectl", return_value=_devicectl_payload()
        ), mock.patch("subprocess.Popen", side_effect=fake_popen), mock.patch(
            "apploop.physical._run_command", return_value=xcresult_proc
        ):
            res = physical_tests.handle(
                "physical_test",
                self._base_args(
                    path="Demo.xcworkspace", onlyTesting="DemoTests/LoginTests"
                ),
                self.project,
                self.home,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["device"], _DEVICE_UUID)
        self.assertEqual(res["counts"], {
            "total": 4, "passed": 3, "failed": 0, "skipped": 1, "expectedFailures": 0
        })
        self.assertEqual(len(res["resultHash"]), 64)
        # UDID and absolute paths must never appear in response
        serialized = json.dumps(res)
        self.assertNotIn(_SECRET_UDID, serialized)
        self.assertNotIn(str(self.root), serialized)
        # Verify xcodebuild flags
        self.assertIn("-workspace", captured_argv)
        self.assertIn("-testPlan", captured_argv)
        self.assertIn("DeviceSmoke", captured_argv)
        self.assertIn(f"platform=iOS,id={_SECRET_UDID}", captured_argv)
        self.assertIn("-only-testing:DemoTests/LoginTests", captured_argv)
        self.assertNotIn("-allowProvisioningUpdates", captured_argv)
        # DerivedData cleaned up
        dd_path = Path(captured_argv[captured_argv.index("-derivedDataPath") + 1])
        self.assertFalse(dd_path.exists())

    def test_tolerates_omitted_optional_numeric_keys(self) -> None:
        def fake_popen(argv, **kwargs):
            Path(argv[argv.index("-resultBundlePath") + 1]).mkdir(parents=True)
            proc = mock.MagicMock(pid=100)
            proc.wait.return_value = 0
            proc.poll.return_value = 0
            return proc

        xcresult_proc = subprocess.CompletedProcess(
            ["xcrun"], 0, stdout=_summary_json(passed=2, failed=0, omit_optional=True), stderr=""
        )
        with mock.patch(
            "apploop.physical._run_devicectl", return_value=_devicectl_payload()
        ), mock.patch("subprocess.Popen", side_effect=fake_popen), mock.patch(
            "apploop.physical._run_command", return_value=xcresult_proc
        ):
            res = physical_tests.handle(
                "physical_test", self._base_args(), self.project, self.home
            )
        self.assertEqual(res["counts"]["total"], 2)
        self.assertEqual(res["counts"]["passed"], 2)

    def test_failed_zero_and_skipped_only_tests(self) -> None:
        cases = [
            (_summary_json(total=2, passed=1, failed=1, result="Failed"), 65, "TESTS_FAILED", 1),
            (_summary_json(total=0, passed=0, failed=0, result="Passed"), 0, "NO_TESTS_RUN", 1),
            (_summary_json(total=2, passed=0, failed=0, skipped=2, result="Skipped"), 0, "TESTS_SKIPPED_ONLY", 1),
        ]
        for summary_str, rc, code, exit_code in cases:
            with self.subTest(code=code):
                def fake_popen(argv, **kwargs):
                    Path(argv[argv.index("-resultBundlePath") + 1]).mkdir(parents=True)
                    proc = mock.MagicMock(pid=101)
                    proc.wait.return_value = rc
                    proc.poll.return_value = rc
                    return proc

                xcresult_proc = subprocess.CompletedProcess(
                    ["xcrun"], 0, stdout=summary_str, stderr=""
                )
                with mock.patch(
                    "apploop.physical._run_devicectl", return_value=_devicectl_payload()
                ), mock.patch("subprocess.Popen", side_effect=fake_popen), mock.patch(
                    "apploop.physical._run_command", return_value=xcresult_proc
                ):
                    with self.assertRaises(Fault) as ctx:
                        physical_tests.handle(
                            "physical_test", self._base_args(), self.project, self.home
                        )
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(ctx.exception.exit_code, exit_code)
                self.assertNotIn("RAW_APP_SECRET_LOG_DO_NOT_LEAK", ctx.exception.message)

    def test_timeout_kills_process_group(self) -> None:
        proc = mock.MagicMock(pid=5555)
        proc.wait.side_effect = [subprocess.TimeoutExpired("xcodebuild", 5), 0]
        proc.poll.side_effect = [None, -15, -15]

        with mock.patch(
            "apploop.physical._run_devicectl", return_value=_devicectl_payload()
        ), mock.patch("subprocess.Popen", return_value=proc), mock.patch(
            "os.getpgid", return_value=5555
        ), mock.patch("os.killpg") as mock_killpg:
            with self.assertRaises(Fault) as ctx:
                physical_tests.handle(
                    "physical_test",
                    self._base_args(timeoutSeconds=5),
                    self.project,
                    self.home,
                )
        self.assertEqual(ctx.exception.code, "TEST_TIMEOUT")
        self.assertEqual(ctx.exception.exit_code, 4)
        mock_killpg.assert_called()

    def test_pool_lease_conflict_blocks_execution(self) -> None:
        resource = f"physical:{_DEVICE_UUID.lower()}"
        with pool.leased(self.home, [resource], "other-job", ttl=60):
            with mock.patch(
                "apploop.physical._run_devicectl", return_value=_devicectl_payload()
            ), mock.patch("subprocess.Popen") as mock_popen:
                with self.assertRaises(Fault) as ctx:
                    physical_tests.handle(
                        "physical_test", self._base_args(), self.project, self.home
                    )
            self.assertEqual(ctx.exception.code, "POOL_BUSY")
            self.assertEqual(ctx.exception.exit_code, 3)
            mock_popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()

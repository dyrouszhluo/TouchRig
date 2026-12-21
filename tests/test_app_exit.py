"""Check app liveness and attribute crashes only to the matching launch."""
import errno
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import plistlib
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from apploop.app_exit import Launch, ProcessGone, alive
from apploop.reports import junit
from apploop.session_worker import Worker
from apploop.session_protocol import SessionError


def stamp(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f %z")


class LaunchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.app = self.root / "Demo.app"
        self.app.mkdir()
        self.log = self.root / "Demo-123.ips"
        self.bundle = "org.test.demo"
        self.udid = "C0024DBA-89B7-42A0-BF3F-0FE58D352CCE"
        self.start = time.time() - 2
        self.launch = Launch(self.app, self.bundle, self.udid, self.start, 2345)
        (self.app / "Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": self.bundle, "CFBundleExecutable": "Demo",
        }))
        self.uuid = "ff71a27b-8605-42c8-bff9-b72a3e85b374"
        self.name = "Demo.debug.dylib"
        self.dwarf = self.root / "Demo.app.dSYM/Contents/Resources/DWARF"
        self.dwarf.mkdir(parents=True)
        (self.dwarf / self.name).write_bytes(b"test")
        container = f"/Users/private/Library/Developer/CoreSimulator/Devices/{self.udid}/app/Demo.app"
        self.record = {
            "procName": "Demo", "procPath": container + "/Demo", "pid": 2345,
            "bundleInfo": {"CFBundleIdentifier": self.bundle}, "procLaunch": stamp(self.start + .1),
            "captureTime": stamp(self.start + 1), "exception": {"signal": "SIGTRAP", "type": "EXC_BREAKPOINT"},
            "asi": {"sensitive": "SAMPLE-SECRET"}, "faultingThread": 0,
            "threads": [{"frames": [{"imageIndex": 0, "imageOffset": 42},
                                    {"imageIndex": 1, "imageOffset": 12},
                                    {"imageIndex": 1, "imageOffset": 5000000}]}],
            "usedImages": [{"name": "libSwiftCore.dylib"}, {"name": self.name, "base": 65536,
                            "size": 500, "arch": "arm64", "uuid": self.uuid, "path": container + "/" + self.name}],
        }
        self.write()

    def write(self, **changes):
        self.log.write_text('{"bug_type":"309"}\n' + json.dumps({**self.record, **changes}))

    def check(self, **options):
        return self.launch.diagnose(directory=self.root, timeout=0, **options)

    def test_caller_address_points_into_call_without_shifting_the_fault_pc(self):
        for arch, caller in (("arm64", 12), ("arm64e", 12), ("x86_64", 15), ("x86_64h", 15)):
            with self.subTest(arch=arch):
                self.record["usedImages"][1]["arch"] = arch
                frames = [{"imageIndex": 1, "imageOffset": offset}
                          for offset in (20, 16, 0, -3, True, 500, 501)]
                self.write(threads=[{"frames": frames}])
                with patch("apploop.app_exit._tool", side_effect=[
                    [f"UUID: {self.uuid} ({arch})"],
                    ["failure (SchoolController.swift:247)", "tap (Components.swift:130)"],
                ]) as tools:
                    result = self.check()
                self.assertEqual(tools.call_args.args[-3:], ("0x10000", "0x10014", hex(65536 + caller)))
                self.assertEqual(result["crash"]["frames"], [
                    {"file": "SchoolController.swift", "line": 247},
                    {"file": "Components.swift", "line": 130},
                ])

    def test_verified_arm64_frames_are_path_free(self):
        with patch("apploop.app_exit._tool", side_effect=[
            ["UUID: fake (x86_64)", f"UUID: {self.uuid.upper()} (arm64) private"],
            ["sensitive function (in Demo) (/Users/private/测试 View.swift:46)",
             "another untrusted message (token=123)", "not a source file"],
        ]) as tools:
            result = self.check()
        self.assertEqual(result["code"], "APP_CRASHED")
        self.assertEqual(result["crash"]["frames"], [{"file": "测试 View.swift", "line": 46}])
        self.assertEqual(result["crash"]["symbolication"], "matched")
        self.assertEqual(tools.call_args.args[-3:], ("-l", "0x10000", "0x10008"))
        for private in ("private", "SAMPLE-SECRET", "sensitive", self.udid, self.uuid, "2345", "token"):
            self.assertNotIn(private, str(result))
        xml = junit({"failure": {**result, "step": 4}, "exitCode": 4, "outcome": "error", "cleanup": "complete"})
        self.assertIn("APP_CRASHED", xml)
        self.assertIn("测试 View.swift:46", xml)

    def test_mismatched_or_missing_symbols_never_report_a_line(self):
        for bad in (f"UUID: {self.uuid} (x86_64)", "UUID: other (arm64)"):
            with patch("apploop.app_exit._tool", return_value=[bad]) as tool:
                r = self.check()
            self.assertEqual(tool.call_count, 1)
            self.assertEqual(r["code"], "APP_CRASHED")
            self.assertEqual(r["crash"]["symbolication"], "uuid_mismatch")
            self.assertEqual(r["crash"]["frames"], [])
        image = self.dwarf / self.name
        image.unlink()
        image.symlink_to(self.log)
        with patch("apploop.app_exit._tool") as tool:
            self.assertEqual(self.check()["crash"]["symbolication"], "no_symbols")
        tool.assert_not_called()

    def test_no_guess_for_exit_stale_pid_foreign_simulator_or_other_incident(self):
        for change in ({"pid": 123}, {"procName": "Mail"}, {"procPath": "/not/a/simulator/Demo"},
                       {"procPath": self.record["procPath"].replace(self.udid, "OTHER")},
                       {"bundleInfo": {"CFBundleIdentifier": "org.other"}},
                       {"exception": {"type": "EXC_CRASH", "signal": "SIGKILL"}},
                       {"captureTime": stamp(self.start - 100)}, {"captureTime": stamp(self.start + 300)},
                       {"procLaunch": stamp(self.start - 10)}, {"procLaunch": "malformed"}):
            with self.subTest(change=change), patch("apploop.app_exit._tool") as tool:
                self.write(**change)
                self.assertEqual(self.check()["code"], "APP_EXITED")
                tool.assert_not_called()

    def test_missing_bundle_block_requires_current_build_source_frame(self):
        del self.record["bundleInfo"]
        self.write()
        listing = [f"UUID: {self.uuid} (arm64)"]
        with patch("apploop.app_exit._tool", side_effect=[listing, ["button (Components.swift:140)"]]):
            result = self.check()
        self.assertEqual(result["code"], "APP_CRASHED")
        self.assertEqual(result["crash"]["frames"], [{"file": "Components.swift", "line": 140}])
        for answers in ([["UUID: different (arm64)"]], [listing, []], [listing, ["unknown"]]):
            with self.subTest(answers=answers), patch("apploop.app_exit._tool", side_effect=answers):
                self.assertEqual(self.check()["code"], "APP_EXITED")
        for change in ({"pid": 111}, {"bundleInfo": None}, {"bundleInfo": {}},
                       {"bundleInfo": {"CFBundleIdentifier": "org.other"}},
                       {"procPath": self.record["procPath"].replace(self.udid, "OTHER")},
                       {"procLaunch": stamp(self.start - 40)}):
            with self.subTest(change=change), patch("apploop.app_exit._tool") as tool:
                self.write(**change)
                self.assertEqual(self.check()["code"], "APP_EXITED")
                tool.assert_not_called()

    def test_report_after_slow_first_launch_is_still_checked(self):
        self.log.unlink()
        self.record.update(procLaunch=stamp(self.start - 20), captureTime=stamp(self.start - 19))
        launch = Launch(self.app, self.bundle, self.udid, self.start - 20, 2345)
        with patch("apploop.app_exit.time.sleep", side_effect=lambda _: self.write()), \
                patch("apploop.app_exit._tool", return_value=[]):
            result = launch.diagnose(directory=self.root, ended=time.time() - 15)
        self.assertEqual(result["code"], "APP_CRASHED")

    def test_abnormal_report_or_incomplete_stack_does_not_break_cleanup(self):
        self.write(threads=None)
        self.assertEqual(self.check()["crash"]["symbolication"], "unavailable")
        self.log.write_bytes(b'{"bug_type":"309"}\n{"pid":')
        self.assertEqual(self.check()["code"], "APP_EXITED")
        self.write()
        os.utime(self.log, (self.start-100, self.start-100))
        self.assertEqual(self.check()["code"], "APP_EXITED")
        self.write()
        self.log.rename(self.root / "Other.ips")
        self.log.symlink_to(self.root / "Other.ips")
        self.assertEqual(self.check()["code"], "APP_EXITED")

    def test_diagnostic_poll_rechecks_incomplete_file_and_respects_cancellation(self):
        self.log.write_text("{}")
        with patch("apploop.app_exit.time.sleep", side_effect=lambda _: self.write()), \
                patch("apploop.app_exit._tool", return_value=[]):
            self.assertEqual(self.launch.diagnose(directory=self.root, timeout=1)["code"], "APP_CRASHED")
        with self.assertRaises(InterruptedError):
            self.check(cancelled=lambda: True)

    def test_guard_checks_cancellation_before_liveness_and_keeps_step(self):
        with patch("apploop.app_exit.os.kill", side_effect=ProcessLookupError) as probe:
            self.assertTrue(self.launch.guard(lambda: True)())
            probe.assert_not_called()
            with self.assertRaises(ProcessGone) as failure:
                self.launch.guard(lambda: False, lambda: 7)()
        self.assertEqual(failure.exception.step, 7)
        probe.assert_called_once_with(2345, 0)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS process events")
    def test_inconclusive_kernel_probe_preserves_signal_check(self):
        pid = os.getpid()
        queue = Mock()
        denied = Mock(ident=pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ERROR,
                      fflags=select.KQ_NOTE_EXIT, data=errno.EPERM)
        other = Mock(ident=pid + 1, filter=select.KQ_FILTER_PROC, flags=0, fflags=select.KQ_NOTE_EXIT)
        with patch("apploop.darwin_process.select.kqueue", return_value=queue):
            queue.control.side_effect = [[], [denied], [other], OSError()]
            for _ in range(4):
                self.assertTrue(alive(pid))
            self.assertEqual(queue.close.call_count, 4)
            with patch("apploop.app_exit.os.kill", side_effect=ProcessLookupError):
                self.assertFalse(alive(pid))

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS process liveness")
    def test_stopped_child_is_alive_until_it_exits_even_if_unreaped(self):
        child = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.kill)
        launch = Launch(self.app, self.bundle, self.udid, self.start, child.pid)
        guard = launch.guard(lambda: False, lambda: 7)

        os.kill(child.pid, signal.SIGSTOP)
        _, status = os.waitpid(child.pid, os.WUNTRACED)
        self.assertTrue(os.WIFSTOPPED(status))
        self.assertEqual(os.WSTOPSIG(status), signal.SIGSTOP)
        self.assertTrue(alive(child.pid))
        self.assertFalse(guard())

        os.kill(child.pid, signal.SIGKILL)
        # Inspect the state without waiting on the child, which would reap it.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = subprocess.check_output(["/bin/ps", "-p", str(child.pid), "-o", "state="],
                                            text=True, timeout=5).strip()
            if state.startswith("Z"):
                break
        else:
            self.fail("Child did not become a zombie after SIGKILL")
        os.kill(child.pid, 0)

        with self.subTest(check="alive"):
            self.assertFalse(alive(child.pid))
        with self.subTest(check="guard"):
            with self.assertRaises(ProcessGone) as failure:
                guard()
            self.assertEqual(failure.exception.step, 7)

    def test_session_control_and_terminal_status_share_one_diagnosis(self):
        worker = Worker.__new__(Worker)
        worker.cancelled = lambda: False
        worker.launch = Mock(pid=2345)
        worker.launch.diagnose.return_value = {"code": "APP_CRASHED", "message": "Crash", "crash": {"signal": "SIGILL"}}
        worker.exit_error = None
        worker.stage = Mock()
        with patch("apploop.session_worker.app_alive", return_value=False):
            for _ in range(2):
                with self.assertRaises(SessionError) as error:
                    worker.check_app()
                self.assertEqual(error.exception.public(), worker.launch.diagnose.return_value)
        worker.launch.diagnose.assert_called_once()
        worker.stage.assert_called_once()

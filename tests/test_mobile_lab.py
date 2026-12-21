import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integration.mobile import check, lab


SESSION = "a" * 32
LEASE = "b" * 32
SERIAL = "emulator-5554"


class MobileLab(unittest.TestCase):
    def setUp(self):
        diagnostics = patch("sys.stderr", new_callable=io.StringIO)
        self.log = diagnostics.start()
        self.addCleanup(diagnostics.stop)
        self.calls = []
        self.projects = set()
        self.homes = set()
        self.failure = None
        self.interrupt = None
        self.stop_failure = False
        self.serve_error = None
        self.served = []
        self.environment = patch.dict(os.environ, {"APPLOOP": "/unrelated/cli", "APPLOOP_HOME": "/unrelated/home"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.runner = patch.object(check.Runner, "call", autospec=True, side_effect=self.call)
        self.runner.start()
        self.addCleanup(self.runner.stop)
        self.server = patch.object(lab, "serve_mobile_lab", side_effect=self.serve)
        self.server.start()
        self.addCleanup(self.server.stop)
        scratch = tempfile.TemporaryDirectory(prefix="apploop-lab-test-")
        self.addCleanup(scratch.cleanup)
        original = tempfile.mkdtemp
        lab_temp = patch("integration.mobile.lab.tempfile.mkdtemp",
                         side_effect=lambda **options: original(dir=scratch.name, **options))
        lab_temp.start()
        self.addCleanup(lab_temp.stop)

    def call(self, runner, *args, **kwargs):
        self.calls.append(args)
        self.assertEqual(str(check.ROOT / "bin/apploop"), runner.command[0])
        self.projects.add(Path(runner.args.project))
        self.homes.add(Path(runner.env["APPLOOP_HOME"]))
        if self.interrupt == args[:2]:
            raise KeyboardInterrupt()
        if self.failure == args[:2]:
            raise check.Failure("FIXTURE_FAILURE")
        if args[:2] == ("android", "avds"):
            return {"avds": ["Dedicated"]}
        if args[:2] == ("android", "build"):
            return {"buildType": "debug", "apkPath": "examples/android-lab/app-debug.apk"}
        if args[:2] == ("android", "emulator-start"):
            return {"leaseId": LEASE, "serial": SERIAL}
        if args[:2] == ("android", "install"):
            return {"installed": True}
        if args[:2] == ("android", "start"):
            return {"started": True}
        if args[:2] == ("android", "wait"):
            resource = args[args.index("--resource-id") + 1]
            return {"passed": True, "present": True, "resourceId": resource}
        if args[:2] == ("android", "emulator-stop"):
            return {"stopped": not self.stop_failure, "cleanup": "failed" if self.stop_failure else "complete"}
        if args[:2] == ("session", "start"):
            return {"session": {"id": SESSION, "state": "running", "cleanup": "pending"}}
        if args[:2] in (("session", "status"), ("session", "stop")):
            stopped = args[:2] == ("session", "stop") or ("session", "stop") in [a[:2] for a in self.calls]
            return {"session": {"id": SESSION, "state": "stopped" if stopped else "running",
                                "cleanup": "complete" if stopped else "pending"}}
        raise AssertionError(f"Unexpected command: {args}")

    def serve(self, project, session_id, serial, lease_id, *, open_browser, stop_event):
        self.served.append((project, session_id, serial, lease_id, open_browser))
        self.assertTrue((Path(project) / "examples/android-lab").is_dir())
        self.assertTrue((Path(project) / "providers/android-runtime").is_dir())
        if self.serve_error:
            raise self.serve_error
        return 0

    def test_launches_both_targets_and_cleans_private_state(self):
        self.assertEqual(0, lab.run("Dedicated", open_browser=False))
        self.assertEqual(1, len(self.served))
        project, session, serial, lease, browser = self.served[0]
        self.assertEqual((SESSION, SERIAL, LEASE, False), (session, serial, lease, browser))
        self.assertFalse(Path(project).exists())
        self.assertTrue(all(not home.exists() for home in self.homes))
        build = next(a for a in self.calls if a[:2] == ("android", "build"))
        self.assertIn("--offline", build)
        start = next(a for a in self.calls if a[:2] == ("android", "start"))
        self.assertIn("--runtime", start)
        ios = next(a for a in self.calls if a[:2] == ("session", "start"))
        for flag in ("--demo", "--preview", "--model", "ipad", "--camera", "--microphone"):
            self.assertIn(flag, ios)
        self.assertEqual("off", ios[ios.index("--camera") + 1])
        self.assertEqual("off", ios[ios.index("--microphone") + 1])
        self.assertFalse(any(a[:2] == ("android", "tap") for a in self.calls))
        self.assertIn(("session", "stop", SESSION), self.calls)
        self.assertIn(("android", "emulator-stop", "--lease-id", LEASE), self.calls)
        self.assertEqual("/unrelated/home", os.environ["APPLOOP_HOME"])
        self.assertEqual("/unrelated/cli", os.environ["APPLOOP"])

    def test_start_failure_releases_acquired_targets(self):
        self.failure = ("android", "start")
        self.assertNotEqual(0, lab.run("Dedicated"))
        self.assertFalse(self.served)
        self.assertIn(("android", "emulator-stop", "--lease-id", LEASE), self.calls)
        self.assertTrue(all(not home.exists() for home in self.homes))

    def test_server_interrupt_cleans_both_targets(self):
        self.serve_error = KeyboardInterrupt()
        try:
            lab.run("Dedicated")
        except KeyboardInterrupt:
            pass
        self.assertIn(("session", "stop", SESSION), self.calls)
        self.assertIn(("android", "emulator-stop", "--lease-id", LEASE), self.calls)
        self.assertEqual("/unrelated/home", os.environ["APPLOOP_HOME"])

    def test_interrupt_after_emulator_acquisition_releases_lease(self):
        self.interrupt = ("android", "start")
        try:
            result = lab.run("Dedicated")
        except KeyboardInterrupt:
            result = 1
        self.assertNotEqual(0, result)
        self.assertFalse(self.served)
        self.assertIn(("android", "emulator-stop", "--lease-id", LEASE), self.calls)
        if any(a[:2] == ("session", "start") for a in self.calls):
            self.assertIn(("session", "stop", SESSION), self.calls)
        self.assertEqual("/unrelated/home", os.environ["APPLOOP_HOME"])

    def test_unconfirmed_cleanup_retains_private_state(self):
        self.stop_failure = True
        self.assertNotEqual(0, lab.run("Dedicated"))
        self.assertIn(("session", "stop", SESSION), self.calls)
        self.assertTrue(any(home.exists() for home in self.homes))
        self.assertIn("ANDROID_CLEANUP_FAILED", self.log.getvalue())
        self.assertEqual("/unrelated/home", os.environ["APPLOOP_HOME"])

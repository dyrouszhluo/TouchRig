import json
import os
from pathlib import Path
import re
import signal
import subprocess
from tempfile import TemporaryDirectory
import textwrap
import time
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SESSION = "a" * 32
LEASE = "b" * 32
FIXTURE = '''
import json
import os
from pathlib import Path
import sys
import time

project, json_flag, platform, action, *args = sys.argv[2:]
with Path(os.environ["MOBILE_TEST_LOG"]).open("a") as stream:
    print(json.dumps([project, json_flag, platform, action, args, os.environ["APPLOOP_HOME"]]), file=stream)
mode = os.environ["MOBILE_TEST_MODE"]
result = {"ok": True, "private": "/secret/host/path"}
if platform == "session":
    result["session"] = {"id": "a" * 32, "state": "running", "cleanup": "pending"}
    marker = Path(os.environ["APPLOOP_HOME"]) / "ios-stopped"
    if action == "stop":
        marker.touch()
    if marker.exists():
        result["session"].update(state="stopped", cleanup="complete")
elif platform == "android":
    if action == "avds":
        if mode == "missing-sdk":
            print(json.dumps({"ok": False, "error": {"code": "ANDROID_SDK_UNAVAILABLE",
                                                     "message": "/secret/host/path"}}))
            sys.exit(3)
        result["avds"] = ["CI"]
    elif action == "build":
        result.update(apkPath="examples/android-lab/app-debug.apk", buildType="debug")
    elif action == "emulator-start":
        if mode == "cancel":
            time.sleep(1)
        result.update(leaseId="b" * 32, serial="emulator-5554")
    elif action == "emulator-stop":
        result.update(stopped=True, cleanup="complete")
    elif action == "install":
        result.update(installed=True)
    elif action == "start":
        result.update(started=True)
    elif action == "tap":
        result.update(tapped=True)
    elif action == "wait":
        result.update(present=True, passed=True, resourceId=args[args.index("--resource-id") + 1])
elif platform == "journey":
    target = "ios" if "--ios" in args else "android"
    name = args[args.index("--name") + 1]
    count = 11 if name == "runtime-recovery" else 9
    steps = [{"passed": True, "checks": [{"passed": True} for _ in range(4)]} for i in range(count)]
    if count == 11:
        steps[0]["checks"].append({"passed": True})
    else:
        steps[0]["checks"].pop()
    if mode == "success":
        home = Path(os.environ["APPLOOP_HOME"])
        (home / ("journey-" + target)).touch()
        deadline = time.monotonic() + 5
        while len(list(home.glob("journey-*"))) < 2:
            if time.monotonic() >= deadline:
                sys.exit(5)
            time.sleep(0.03)
    failed = target == "android" and (mode == "journey-failure" or
                                      (mode == "recovery-failure" and name == "runtime-recovery"))
    if failed:
        steps[0]["checks"][0]["passed"] = False
    result.update(journey=name, bundled=True, replayed=False, ok=not failed,
                  targets=[{"platform": target, "exitCode": int(failed), "steps": steps,
                            "cleanup": {"status": "passed"}}])
    if failed:
        result["targets"][0]["failure"] = {"code": "JOURNEY_ASSERTION_FAILED", "index": 1}
        print(json.dumps(result))
        sys.exit(1)
print(json.dumps(result))
'''


class MobileCI(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.log = self.directory / "cli.log"
        self.launcher = self.directory / "fixture cli"
        self.launcher.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(FIXTURE))
        self.launcher.chmod(0o700)

    def start(self, *options, mode="success"):
        return subprocess.Popen(
            [str(ROOT / "ci/check-mobile.sh"), "--project", str(self.directory),
             "--output-dir", str(self.directory), *options],
            env={**os.environ, "APPLOOP": str(self.launcher), "APPLOOP_HOME": "/unrelated/shared/home",
                 "MOBILE_TEST_LOG": str(self.log), "MOBILE_TEST_MODE": mode},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def finish(self, process, expected):
        stdout, stderr = process.communicate(timeout=20)
        self.assertEqual((expected, b"", b""), (process.returncode, stdout, stderr))
        json_text = (self.directory / "mobile.json").read_text()
        xml_text = (self.directory / "mobile.junit.xml").read_text()
        for private in (str(self.directory), "/secret/host/path", "emulator-5554", SESSION, LEASE):
            self.assertNotIn(private, json_text + xml_text)
        return json.loads(json_text), ET.fromstring(xml_text)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_both_targets_are_explicit_and_retries_are_fresh(self):
        first, xml = self.finish(self.start("--avd", "CI", "--offline"), 0)
        first_calls = self.calls()
        second, _ = self.finish(self.start("--avd", "CI", "--apk", "lab/fixture.apk"), 0)
        self.assertEqual(first, second)
        self.assertEqual("0", xml.get("failures"))
        self.assertEqual([35, 35], [target["journey"]["passed"] for target in first["targets"]])
        self.assertEqual({str(self.directory)}, {row[0] for row in self.calls()})
        self.assertEqual({"--json"}, {row[1] for row in self.calls()})
        self.assertEqual(2, len({row[-1] for row in self.calls()}))
        self.assertTrue(all(not Path(row[-1]).exists() for row in self.calls()))
        creates = [args for _, _, _, action, args, _ in self.calls() if action in ("run", "start")
                   and "--request-id" in args]
        request_ids = [args[args.index("--request-id") + 1] for args in creates]
        self.assertEqual(6, len(set(request_ids)))
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{32}", value) for value in request_ids))
        journeys = [row[4] for row in first_calls if row[2:4] == ["journey", "run"]]
        self.assertEqual(2, len(journeys))
        for args in journeys:
            self.assertEqual(["--bundled", "--name", "runtime-login"], args[:3])
        self.assertIn({"sessionId": SESSION}, [json.loads(args[-1]) for args in journeys])
        self.assertIn({"serial": "emulator-5554", "leaseId": LEASE, "package": "dev.apploop.androidlab"},
                      [json.loads(args[-1]) for args in journeys])
        android = {row[3]: row[4] for row in first_calls if row[2] == "android"}
        self.assertEqual(["--path", "examples/android-lab", "--timeout-seconds", "600", "--offline"],
                         android["build"])
        self.assertEqual(["--lease-id", LEASE], android["emulator-stop"])
        self.assertIn("--runtime", android["start"])
        self.assertIn("dev.apploop.androidlab:id/loginButton", android["tap"])
        self.assertNotIn("--allow-device", str(self.calls()))
        self.assertIn("lab/fixture.apk", [row[4][-1] for row in self.calls() if row[3] == "install"])
        self.assertEqual(1, sum(row[3] == "build" for row in self.calls()))

    def test_extended_recovery_reuses_targets_and_checks_resets(self):
        report, xml = self.finish(self.start("--avd", "CI", "--include-recovery"), 0)
        self.assertEqual("runtime-recovery", report["recovery"])
        self.assertEqual(9, len(xml.findall("testcase")))
        for target in report["targets"]:
            self.assertEqual({"steps": 11, "passed": 45, "assertions": 45, "reset": True}, target["recovery"])
        calls = self.calls()
        self.assertEqual(1, sum(row[3] == "emulator-start" for row in calls))
        self.assertEqual(1, sum(row[3] == "emulator-stop" for row in calls))
        journeys = [row[4] for row in calls if row[2:4] == ["journey", "run"]]
        self.assertEqual(4, len({args[args.index("--request-id") + 1] for args in journeys}))

    def test_recovery_failure_propagates_to_reports_and_releases_device(self):
        report, xml = self.finish(self.start("--avd", "CI", "--android-only", "--include-recovery",
                                              mode="recovery-failure"), 1)
        android = report["targets"][1]
        self.assertEqual(35, android["journey"]["passed"])
        self.assertEqual(44, android["recovery"]["passed"])
        self.assertEqual(1, android["recovery"]["failedStep"])
        self.assertEqual("1", xml.get("failures"))
        self.assertEqual({"name": "cleanup", "status": "passed"}, android["checks"][-1])

    def test_unavailable_android_does_not_block_ios(self):
        report, xml = self.finish(self.start("--avd", "CI", mode="missing-sdk"), 1)
        ios, android = report["targets"]
        self.assertEqual("passed", ios["status"])
        self.assertEqual({"name": "start", "status": "failed", "code": "ANDROID_SDK_UNAVAILABLE"},
                         android["checks"][0])
        self.assertEqual("1", xml.get("failures"))
        self.assertFalse(any(row[3] == "emulator-start" for row in self.calls()))

    def test_journey_failure_still_cleans_up_and_reports_skipped_platform(self):
        report, xml = self.finish(self.start("--avd", "CI", "--android-only", mode="journey-failure"), 1)
        ios, android = report["targets"]
        self.assertEqual("skipped", ios["status"])
        self.assertEqual("1", xml.get("skipped"))
        self.assertEqual(34, android["journey"]["passed"])
        self.assertEqual({"name": "cleanup", "status": "passed"}, android["checks"][-1])
        self.assertFalse(any(row[2] == "session" for row in self.calls()))

    def test_sigterm_during_boot_collects_ownership_and_cleans_up_both(self):
        process = self.start("--avd", "CI", mode="cancel")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.log.exists():
                calls = self.log.read_text()
                if '"emulator-start"' in calls and '"session", "start"' in calls:
                    break
            time.sleep(0.03)
        else:
            process.kill()
            process.communicate()
            self.fail("fixture did not begin emulator startup")
        process.send_signal(signal.SIGTERM)
        report, _ = self.finish(process, 143)
        self.assertTrue(report["cancelled"])
        self.assertTrue(any(row[3] == "emulator-stop" for row in self.calls()))
        self.assertTrue(any(row[2:4] == ["session", "stop"] for row in self.calls()))


if __name__ == "__main__":
    unittest.main()

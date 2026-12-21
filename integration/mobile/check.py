"""Exercise the bundled mobile fixtures through the public AppLoop CLI."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from uuid import uuid4
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "dev.apploop.androidlab"
LAB = "examples/android-lab"
ID = re.compile(r"[0-9a-f]{32}")
CODE = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
PLATFORMS = ("ios", "android")


class Failure(Exception):
    pass


def code(value, fallback):
    return value if isinstance(value, str) and CODE.fullmatch(value) else fallback


def require(condition, error="INVALID_RESPONSE"):
    if not condition:
        raise Failure(error)


class Runner:
    def __init__(self, args, home, *, executable=None):
        self.args = args
        if executable is None:
            executable = os.environ.get("APPLOOP", str(ROOT / "bin/apploop"))
        self.command = [str(executable), "--project", str(args.project), "--json"]
        self.env = {**os.environ, "APPLOOP_HOME": home}
        self.cancelled = threading.Event()
        self.interrupt = None

    def call(self, *args, timeout=60, acquiring=False, cleanup=False, journey=False):
        if not cleanup:
            require(not self.cancelled.is_set(), "CANCELLED")
        try:
            with subprocess.Popen([*self.command, *args], cwd=self.args.project, env=self.env,
                                  start_new_session=True, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        output, _ = process.communicate(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        # Creation calls finish first so their returned ownership IDs can be cleaned up.
                        cancelled = self.cancelled.is_set() and not (acquiring or cleanup)
                        if cancelled or time.monotonic() >= deadline:
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            process.communicate()
                            raise Failure("CANCELLED" if cancelled else "CLI_TIMEOUT")
        except OSError:
            raise Failure("CLI_UNAVAILABLE") from None
        try:
            reply = json.loads(output)
        except (ValueError, UnicodeError):
            raise Failure("INVALID_RESPONSE") from None
        require(isinstance(reply, dict))
        if process.returncode or reply.get("ok") is not True:
            if journey and reply.get("ok") is False and isinstance(reply.get("targets"), list):
                return reply
            error = reply.get("error")
            raise Failure(code(error.get("code") if isinstance(error, dict) else None, "CLI_FAILED"))
        return reply

    def stop_signal(self, signum, _frame):
        if self.interrupt is None:
            self.interrupt = signum
        self.cancelled.set()


class Target:
    def __init__(self, runner, platform, selected):
        self.runner = runner
        self.platform = platform
        self.selected = selected
        self.report = {"platform": platform, "status": "pending" if selected else "skipped", "checks": []}
        self.session = self.serial = self.lease = None
        self.recover_creation = False

    def check(self, name, action):
        try:
            action()
        except Failure as error:
            self.report["status"] = "failed"
            self.report["checks"].append({"name": name, "status": "failed", "code": str(error)})
            return False
        except (TypeError, KeyError, AttributeError, ValueError):
            self.report["status"] = "failed"
            self.report["checks"].append({"name": name, "status": "failed", "code": "INVALID_RESPONSE"})
            return False
        self.report["checks"].append({"name": name, "status": "passed"})
        return True

    def wait_ios(self, *, cleanup=False):
        deadline = time.monotonic() + (180 if cleanup else 600)
        while time.monotonic() < deadline:
            state = self.runner.call("session", "status", self.session, cleanup=cleanup)["session"]
            if cleanup:
                if state["cleanup"] == "complete" and state["state"] in ("stopped", "error"):
                    return
                require(state["cleanup"] != "failed", "IOS_CLEANUP_FAILED")
                time.sleep(1)
            else:
                if state["state"] == "running":
                    return
                if state["state"] in ("error", "stopped"):
                    raise Failure(code((state.get("error") or {}).get("code"), "IOS_NOT_RUNNING"))
                require(not self.runner.cancelled.wait(1), "CANCELLED")
        raise Failure("IOS_CLEANUP_TIMEOUT" if cleanup else "IOS_START_TIMEOUT")

    def create(self, *args, timeout=60):
        self.recover_creation = True
        try:
            return self.runner.call(*args, timeout=timeout, acquiring=True)
        except Failure as error:
            self.recover_creation = str(error) in (
                "CLI_TIMEOUT", "INVALID_RESPONSE", "PROVIDER_ERROR", "SESSION_ERROR", "CLI_FAILED")
            raise

    def prepare_ios(self, *options):
        reply = self.create("session", "start", "--demo", "--preview", "--request-id", uuid4().hex, *options)
        session = reply["session"]["id"]
        require(isinstance(session, str) and ID.fullmatch(session))
        self.session = session
        self.recover_creation = False
        self.wait_ios()

    def android(self, action, *args, **kwargs):
        return self.runner.call("android", action, "--serial", self.serial, "--lease-id", self.lease,
                                *args, **kwargs)

    def prepare_android(self):
        args = self.runner.args
        call = self.runner.call
        avds = call("android", "avds")["avds"]
        require(args.avd in avds, "ANDROID_AVD_UNKNOWN")
        apk = args.apk
        if apk is None:
            flags = ("--offline",) if args.offline else ()
            build = call("android", "build", "--path", LAB, "--timeout-seconds", "600", *flags, timeout=630, acquiring=True)
            require(build.get("buildType") == "debug")
            apk = build["apkPath"]
        reply = self.create("android", "emulator-start", "--avd", args.avd,
                            "--timeout-seconds", "240", timeout=260)
        lease, serial = reply["leaseId"], reply["serial"]
        if isinstance(lease, str) and ID.fullmatch(lease):
            self.lease = lease
            self.recover_creation = False
        require(self.lease and isinstance(serial, str) and re.fullmatch(r"emulator-[0-9]+", serial))
        self.serial = serial
        require(self.android("install", "--apk", apk, timeout=100).get("installed") is True)
        # Externally supplied Debug APKs may still implement only the v1 mailbox.
        options = ("--runtime", "--stream") if args.apk is None else ("--runtime",)
        require(self.android("start", "--component", f"{PACKAGE}/.MainActivity", *options).get("started") is True)

    def wait_android_resource(self, resource):
        result = self.android("wait", "--resource-id", resource, "--timeout-seconds", "45")
        require(result.get("passed") is True and result.get("present") is True
                and result.get("resourceId") == resource, "ANDROID_UI_ASSERTION_FAILED")

    def verify_android_ui(self):
        login = f"{PACKAGE}:id/loginButton"
        self.wait_android_resource(login)
        require(self.android("tap", "--resource-id", login).get("tapped") is True, "ANDROID_UI_TAP_FAILED")
        self.wait_android_resource(f"{PACKAGE}:id/signedInIndicator")

    def prepare(self):
        if not self.selected:
            return False
        if self.platform == "ios":
            return self.check("start", self.prepare_ios)
        return self.check("start", self.prepare_android) and self.check("ui-login", self.verify_android_ui)

    def run_journeys(self):
        if self.check("journey", lambda: self.journey("journey", "runtime-login", 9, 35)):
            if self.runner.args.include_recovery:
                self.check("recovery", lambda: self.journey("recovery", "runtime-recovery", 11, 45))

    def journey(self, field, name, expected_steps, expected_checks):
        target = ({"sessionId": self.session} if self.platform == "ios" else
                  {"serial": self.serial, "leaseId": self.lease, "package": PACKAGE})
        reply = self.runner.call("journey", "run", "--bundled", "--name", name,
                                 "--request-id", uuid4().hex, f"--{self.platform}", json.dumps(target),
                                 journey=True, timeout=240)
        require(reply.get("journey") == name and reply.get("bundled") is True
                and reply.get("replayed") is False, "INVALID_JOURNEY_RESPONSE")
        targets = reply["targets"]
        require(len(targets) == 1 and targets[0]["platform"] == self.platform)
        result = targets[0]
        steps = result["steps"]
        checks = [check.get("passed") is True for step in steps for check in step.get("checks", [])]
        summary = {"steps": len(steps), "assertions": len(checks), "passed": sum(checks),
                   "reset": result["cleanup"]["status"] == "passed"}
        failure = result.get("failure") or {}
        if type(failure.get("index")) is int and 1 <= failure["index"] <= expected_steps:
            summary["failedStep"] = failure["index"]
        self.report[field] = summary
        require(reply.get("ok") is True and result["exitCode"] == 0 and len(steps) == expected_steps
                and all(step.get("passed") is True for step in steps) and len(checks) == expected_checks
                and all(checks) and summary["reset"],
                code(failure.get("code"), "JOURNEY_ASSERTION_FAILED"))

    def cleanup(self):
        call = self.runner.call
        if self.platform == "ios":
            if self.recover_creation:
                sessions = call("session", "list", cleanup=True)["sessions"]
                require(len(sessions) <= 1, "IOS_CLEANUP_AMBIGUOUS")
                if sessions:
                    self.session = sessions[0]["id"]
            if self.session:
                call("session", "stop", self.session, cleanup=True)
                self.wait_ios(cleanup=True)
        else:
            if self.recover_creation:
                devices = call("android", "devices", cleanup=True)["devices"]
                leases = [device["leaseId"] for device in devices if device.get("leaseId")]
                require(len(leases) <= 1, "ANDROID_CLEANUP_AMBIGUOUS")
                if leases:
                    self.lease = leases[0]
                else:
                    raise Failure("ANDROID_CLEANUP_UNVERIFIED")
            if self.lease:
                result = call("android", "emulator-stop", "--lease-id", self.lease, cleanup=True)
                require(result.get("stopped") is True and result.get("cleanup") == "complete",
                        "ANDROID_CLEANUP_FAILED")


def write_reports(directory, targets, cancelled):
    reports = [target.report for target in targets]
    passed = not cancelled and all(report["status"] in ("passed", "skipped") for report in reports)
    data = {"version": 1, "journey": "runtime-login", "ok": passed, "cancelled": cancelled, "targets": reports}
    if targets[0].runner.args.include_recovery:
        data["recovery"] = "runtime-recovery"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mobile.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    rows = [(report["platform"], check) for report in reports for check in
            (report["checks"] or [{"name": "target", "status": report["status"]}])]
    suite = ET.Element("testsuite", name="apploop-mobile", tests=str(len(rows)),
                       failures=str(sum(check["status"] == "failed" for _, check in rows)),
                       skipped=str(sum(check["status"] == "skipped" for _, check in rows)))
    for platform, check in rows:
        case = ET.SubElement(suite, "testcase", classname=f"mobile.{platform}", name=check["name"])
        if check["status"] == "skipped":
            ET.SubElement(case, "skipped")
        elif check["status"] == "failed":
            ET.SubElement(case, "failure", message=check["code"])
    ET.indent(suite)
    ET.ElementTree(suite).write(directory / "mobile.junit.xml", encoding="utf-8", xml_declaration=True)
    return passed


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=ROOT)
    parser.add_argument("--output-dir", type=Path, default=Path("ci-out/mobile"))
    parser.add_argument("--include-recovery", action="store_true",
                        help="Also check HTTP 500, timeout, expiry and account isolation on ready targets")
    parser.add_argument("--avd", help="Name of an installed disposable Android AVD profile")
    build = parser.add_mutually_exclusive_group()
    build.add_argument("--apk", help="Existing Android Lab Debug APK, relative to the project")
    build.add_argument("--offline", action="store_true", help="Build Debug with Gradle offline")
    platforms = parser.add_mutually_exclusive_group()
    platforms.add_argument("--ios-only", action="store_true")
    platforms.add_argument("--android-only", action="store_true")
    args = parser.parse_args(argv)
    args.project = args.project.resolve()
    if not args.project.is_dir():
        parser.error("--project must be an existing directory")
    if not args.ios_only and not args.avd:
        parser.error("--avd is required when Android is selected")
    if args.ios_only and (args.avd or args.apk or args.offline):
        parser.error("Android options require Android to be selected")
    if args.apk:
        apk = Path(args.apk)
        if apk.is_absolute() or ".." in apk.parts or apk.suffix != ".apk":
            parser.error("--apk must be a project-relative .apk path")
    return args


def main():
    args = parse_args()
    home = tempfile.mkdtemp(prefix="apploop-mobile-")
    runner = Runner(args, home)
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, runner.stop_signal)
    targets = [Target(runner, "ios", not args.android_only), Target(runner, "android", not args.ios_only)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            ready = list(pool.map(Target.prepare, targets))
            journeys = [pool.submit(target.run_journeys)
                        for target, available in zip(targets, ready) if available]
            for attempt in journeys:
                attempt.result()
        finally:
            selected = [target for target in targets if target.selected]
            cleaned = list(pool.map(lambda target: target.check("cleanup", target.cleanup), selected))
    if all(cleaned):
        shutil.rmtree(home)
    for target in selected:
        if runner.cancelled.is_set():
            target.check("cancelled", lambda: require(False, "CANCELLED"))
        if target.report["status"] == "pending":
            target.report["status"] = "passed"
    passed = write_reports(args.output_dir, targets, runner.cancelled.is_set())
    if runner.interrupt is not None:
        return 128 + runner.interrupt
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

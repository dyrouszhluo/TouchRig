"""Run the Android journey against a persistent Kotlin JVM worker."""

from contextlib import nullcontext
import json
from pathlib import Path
import select
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from apploop import android_sdk, journey
from apploop.extension_api import Fault

ROOT = Path(__file__).resolve().parents[2]
TARGET = {"serial": "local-jvm", "package": "dev.apploop.androidlab", "allowDevice": True}


def check(root, worker):
    home = root / "home"
    home.mkdir(mode=0o700)
    bridge = root / "files" / "AppLoopRuntime"
    bridge.mkdir(parents=True)
    (bridge / "ready.json").write_text('{"version":1}')
    request = bridge / "request.json"
    response = bridge / "response.json"

    def local_shell(*command, serial, timeout, limit, input_file=None):
        assert serial == TARGET["serial"], serial
        assert command[:-1] == ("shell", "-T", "run-as", TARGET["package"], "sh", "-c"), command
        script, = shlex.split(command[-1])
        result = subprocess.run(["sh", "-c", script], cwd=root, stdin=input_file,
                                capture_output=True, timeout=timeout, check=False)
        assert len(result.stdout) <= limit
        if result.returncode == 0 and input_file is not None:
            worker.stdin.write(request.read_bytes() + b"\n")
            worker.stdin.flush()
            ready, _, _ = select.select([worker.stdout], [], [], timeout)
            assert ready, "Kotlin worker timed out"
            receipt = worker.stdout.readline()
            assert receipt, "Kotlin worker exited without a receipt"
            response.write_bytes(receipt)
        return result.returncode, result.stdout

    def call(operation, params=None):
        return android_sdk.handle("android_runtime", {
            **TARGET, "requestId": uuid4().hex, "operation": operation, "params": params or {},
        }, ROOT, home)["snapshot"]

    with patch.object(android_sdk, "_target", return_value=nullcontext(TARGET["serial"])), \
            patch.object(android_sdk, "adb", side_effect=local_shell):
        for name, step_count, expected_count in (("runtime-login", 9, 35), ("runtime-recovery", 11, 45)):
            report = journey.handle("journey_run", {
                "name": name, "bundled": True, "requestId": uuid4().hex, "android": TARGET,
            }, ROOT, home)
            assert report["ok"], json.dumps(report, indent=2)
            target, = report["targets"]
            checks = [check for step in target["steps"] for check in step["checks"]]
            assert target["platform"] == "android" and len(target["steps"]) == step_count
            assert len(checks) == expected_count and all(check["passed"] for check in checks), checks
            assert target["cleanup"] == {"status": "passed"}
            clean = call("inspect")
            assert clean["login"] == {"status": "signed-out", "alias": None}
            assert clean["route"] == "home" and clean["storage"] == {"profileResult": "idle"}
            assert clean["network"]["profile"] == {"outcome": None, "hits": 0, "misses": 0}
            assert clean["logs"] == []

        call("perform", {"name": "login", "args": {"alias": "demo-a"}})
        expired = call("perform", {"name": "expire"})
        assert expired["login"] == {"status": "expired", "alias": "demo-a"}
        assert expired["logs"][-1] == {
            "sequence": 2, "event": "auth.changed", "level": "warning", "fields": {"status": "expired"},
        }
        try:
            call("perform", {"name": "switch-account", "args": {"alias": "unregistered"}})
        except Fault as error:
            assert error.code == "INVALID_ARGUMENTS", error.code
            assert json.loads(response.read_bytes())["error"]["code"] == error.code
        else:
            raise AssertionError("Kotlin accepted an unregistered account alias")
        assert call("inspect") == expired

    print("Android JVM runtime-login: 35 checks passed across 9 steps; cleanup verified.")
    print("Android JVM runtime-recovery: 45 checks passed across 11 steps; cleanup verified.")
    print("Android JVM runtime-login: expiry event and invalid account alias rejection verified.")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="apploop-android-jvm-") as directory, subprocess.Popen(
            sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
        try:
            check(Path(directory), worker)
        finally:
            worker.kill()

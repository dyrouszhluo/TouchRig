"""Opt-in macOS smoke test on a disposable Android Emulator lease."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
import uuid

from apploop.android import handle
from apploop.android_sdk import handle as runtime
from apploop.android_stream import handle as stream


_AVD = os.environ.get("APPLOOP_ANDROID_SMOKE_AVD")
_PACKAGE = "dev.apploop.androidlab"
_APK = "examples/android-lab/app/build/outputs/apk/debug/app-debug.apk"


@unittest.skipUnless(sys.platform == "darwin" and _AVD, "Set APPLOOP_ANDROID_SMOKE_AVD on macOS")
class AndroidEmulatorSmoke(unittest.TestCase):
    def test_android_lab_on_owned_emulator(self):
        project = Path(__file__).resolve().parents[1]
        apk = os.environ.get("APPLOOP_ANDROID_SMOKE_APK", _APK)
        self.assertTrue((project / apk).is_file(), "Build the Android Lab Debug APK before running this smoke test.")
        state = Path(tempfile.mkdtemp(prefix="apploop-android-smoke-"))
        home = state / "project"
        lease = None
        try:
            lease = handle("android_emulator_start", {"avd": _AVD}, project, home)
            args = {key: lease[key] for key in ("serial", "leaseId")}

            def call(name, **fields):
                return handle("android_" + name, {**args, **fields}, project, home)

            def live(operation, **fields):
                return stream("android_stream", {**args, "package": _PACKAGE, "operation": operation,
                                                   **fields}, project, home)

            self.assertTrue(call("install", apk=apk)["installed"])
            self.assertTrue(call("start", component=_PACKAGE + "/.MainActivity", runtime=True)["started"])
            login = _PACKAGE + ":id/loginButton"
            self.assertTrue(call("wait", resourceId=login, timeoutSeconds=30)["present"])
            self.assertTrue(call("tap", resourceId=login)["tapped"])
            self.assertTrue(call("wait", resourceId=_PACKAGE + ":id/signedInIndicator")["present"])
            receipt = runtime("android_runtime", {
                **args, "package": _PACKAGE, "operation": "inspect", "requestId": uuid.uuid4().hex,
            }, project, home)
            self.assertEqual(receipt["snapshot"]["login"], {"status": "signed-in", "alias": "demo-a"})
            self.assertNotIn("transport", receipt)
            self.assertEqual(call("preview")["mimeType"], "image/png")
            prior = live("connect")
            self.assertTrue(prior["connected"])
            self.assertEqual(live("disconnect")["cleanup"], "complete")
            self.assertEqual(live("connect")["processInstance"], prior["processInstance"])
            self.assertTrue(call("stop", package=_PACKAGE)["stopped"])
            start = call("start", component=_PACKAGE + "/.MainActivity", stream=True)
            self.assertTrue(start["runtimeStream"]["connected"])
            first = live("snapshot")
            self.assertNotEqual(first["processInstance"], prior["processInstance"])
            self.assertTrue(live("changes", after=prior["seq"], processInstance=prior["processInstance"])["gap"])
            request = {**args, "package": _PACKAGE, "operation": "reset", "requestId": uuid.uuid4().hex}
            result = runtime("android_runtime", request, project, home)
            self.assertEqual(result["transport"], "stream")
            self.assertEqual(result, runtime("android_runtime", request, project, home))
            before = live("snapshot")
            self.assertTrue(call("tap", resourceId=login)["tapped"])
            cursor = {"after": before["seq"], "processInstance": before["processInstance"]}
            matched = live("wait", where={"login.status": "signed-in"}, **cursor)
            self.assertTrue(matched["matched"])
            self.assertFalse(matched["gap"])
            self.assertTrue(live("changes", **cursor)["events"])
            self.assertTrue(call("stop", package=_PACKAGE)["stopped"])
            self.assertFalse(live("status")["connected"])
        finally:
            if lease:
                try:
                    receipt = handle("android_emulator_stop", {"leaseId": lease["leaseId"]}, project, home)
                    self.assertEqual(receipt["cleanup"], "complete")
                except Exception as error:
                    raise AssertionError(f"Smoke emulator cleanup failed. Lease state is available at {state}.") from error
            shutil.rmtree(state)


if __name__ == "__main__":
    unittest.main()

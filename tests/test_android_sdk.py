import json
import unittest
from unittest.mock import patch

import test_android

from apploop.android_sdk import handle
from apploop.extension_api import Fault


_PACKAGE = "org.apploop.test"
_ID = "1" * 32
_SECOND = "2" * 32

_BRIDGE = r'''
    elif action[:6] == ["shell", "-T", "run-as", "org.apploop.test", "sh", "-c"]:
        import shlex
        import subprocess

        argv = shlex.split(action[6])
        assert len(argv) == 1
        sandbox = state / "sandbox"
        is_write = "mktemp" in argv[0]
        if is_write:
            assert not any(term in argv[0] for term in ("profile", "demo-a", "args", "requestId"))
        code = subprocess.run(["sh", "-c", argv[0]], cwd=sandbox).returncode
        if code:
            sys.exit(code)
        if is_write:
            bridge = sandbox / "files/AppLoopRuntime"
            data = (bridge / "request.json").read_bytes()
            with (state / "runtime_writes").open("ab") as log:
                log.write(data + b"\n")
            packet = json.loads(data)
            if (state / "ignore").exists():
                sys.exit(0)
            if packet["action"] == "reset":
                reply = {"ok": False, "error": {"code": "UNKNOWN_ACTION", "message": "private path /tmp/data"}}
            else:
                reply = {"ok": True, "snapshot": {
                    "login": {"status": "signed-in", "alias": "demo-a", "password": "password"},
                    "route": "profile", "storage": {"profileResult": "success", "token": "sensitive"},
                    "network": {}, "logs": [], "actions": ["login", "fetch-profile"],
                }}
            (bridge / "response.json").write_text(json.dumps({"id": packet["id"], **reply}))
'''


class AndroidSDKTests(unittest.TestCase):
    def setUp(self):
        test_android.AndroidTests.setUp(self)
        script = self.sdk / "platform-tools/adb"
        text = script.read_text()
        before = '    elif action[:1] == ["install"]:'
        self.assertIn(before, text)
        script.write_text(text.replace(before, _BRIDGE + before))
        self.bridge = self.root / "sandbox/files/AppLoopRuntime"
        self.bridge.mkdir(parents=True)
        (self.bridge / "ready.json").write_text('{"version":1}')

    def call(self, operation, request_id=_ID, **options):
        return handle("android_runtime", {
            "serial": "phone-1", "allowDevice": True, "package": _PACKAGE, "operation": operation,
            "requestId": request_id, **options,
        }, self.root, self.home)

    def test_stdin_transport_and_idempotent_completed_replay(self):
        params = {"name": "login", "args": {"alias": "demo-a"}}
        first = self.call("perform", params=params)
        self.assertEqual(first["snapshot"]["route"], "profile")
        self.assertEqual(first["snapshot"]["storage"], {"profileResult": "success"})
        self.assertNotIn("password", str(first))
        self.assertEqual(self.call("inspect", request_id=_SECOND)["snapshot"]["route"], "profile")
        self.assertEqual(first, self.call("perform", params=params))
        writes = (self.root / "runtime_writes").read_text().splitlines()
        self.assertEqual(len(writes), 2)
        self.assertEqual(json.loads(writes[0]), {"id": _ID, "action": "perform", "params": params})
        with self.assertRaises(Fault) as conflict:
            self.call("perform", params={"name": "logout"})
        self.assertEqual(conflict.exception.code, "ANDROID_RUNTIME_REQUEST_CONFLICT")

    def test_opt_in_start_and_sanitized_runtime_failure(self):
        component = _PACKAGE + "/.MainActivity"
        test_android.handle("android_start", {"component": component, "serial": "phone-1",
                                              "allowDevice": True, "runtime": True}, self.root, self.home)
        args = (self.root / "commands").read_text()
        self.assertIn('"--ez", "apploopRuntime", "true"', args)
        for _ in range(2):
            with self.assertRaises(Fault) as rejected:
                self.call("reset")
            self.assertEqual(rejected.exception.code, "UNKNOWN_ACTION")
            self.assertNotIn("/tmp/", str(rejected.exception))
        self.assertEqual(len((self.root / "runtime_writes").read_text().splitlines()), 1)

    def test_timeout_does_not_overwrite_unacknowledged_operation(self):
        (self.root / "ignore").touch()
        from apploop.android_sdk import _exchange

        def fast_exchange(*args):
            return _exchange(*args, timeout=2)

        with patch("apploop.android_sdk._exchange", side_effect=fast_exchange):
            for _ in range(2):
                with self.assertRaises(Fault) as missing:
                    self.call("inspect")
                self.assertEqual(missing.exception.code, "ANDROID_RUNTIME_TIMEOUT")
            with self.assertRaises(Fault) as busy:
                self.call("inspect", request_id=_SECOND)
            self.assertEqual(busy.exception.code, "ANDROID_RUNTIME_BUSY")
        self.assertEqual(len((self.root / "runtime_writes").read_text().splitlines()), 1)

    def test_consent_and_invalid_package_block_transport(self):
        with self.assertRaises(Fault) as consent:
            self.call("inspect", allowDevice=False)
        self.assertEqual(consent.exception.code, "ANDROID_DEVICE_CONSENT_REQUIRED")
        with self.assertRaises(Fault) as invalid:
            self.call("inspect", package=_PACKAGE + ";id")
        self.assertEqual(invalid.exception.exit_code, 2)
        self.assertFalse((self.root / "commands").exists())

    def test_runtime_requires_app_readiness(self):
        (self.bridge / "ready.json").unlink()
        from apploop.android_sdk import _exchange

        def fast_exchange(*args):
            return _exchange(*args, timeout=0.4)

        with patch("apploop.android_sdk._exchange", side_effect=fast_exchange):
            with self.assertRaises(Fault) as unavailable:
                self.call("inspect")
        self.assertEqual(unavailable.exception.code, "ANDROID_RUNTIME_UNAVAILABLE")
        self.assertFalse((self.root / "runtime_writes").exists())


if __name__ == "__main__":
    unittest.main()

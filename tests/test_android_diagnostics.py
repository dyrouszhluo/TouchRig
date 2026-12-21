import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from apploop.android_diagnostics import TOOLS, handle
from apploop.extension_api import Fault


_TOOL = "android_diagnostics"
_SERIAL = "test-device"
_PACKAGE = "dev.apploop.fixture"
_UID = 10143
_EPOCH = 1_800_000_000

_ADB = '''
import json
import os
from pathlib import Path
import sys

root = Path(os.environ["ANDROID_DIAGNOSTICS_TEST"])
args = sys.argv[1:]
with (root / "commands").open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
if args == ["devices", "-l"]:
    print("List of devices attached\\ntest-device device product:private-model\\n"
          "unauthorized-device unauthorized\\nemulator-5554 device")
    sys.exit(0)
if len(args) < 5 or args[:4] not in (["-s", "test-device", "shell", "-T"],
                                     ["-s", "emulator-5554", "shell", "-T"]):
    sys.exit(2)
shell = args[4:]
commands = {
    ("am", "get-current-user"): "user",
    ("cmd", "package", "list", "packages", "-U", "--user", "0"): "packages",
    ("settings", "get", "global", "boot_count"): "boot",
    ("cat", "/proc/uptime"): "uptime",
    ("date", "-u", "+%s.%N"): "date",
    ("ps", "-w", "-u", "10143", "-o", "PID,UID,ARGS"): "ps",
}
if shell[:4] == ["logcat", "-B", "-d", "-b"] and shell[-2] == "-t" and len(shell) == 8:
    name = shell[4] + ("-tail" if shell[-1] == "256" else "")
    if (root / (name + "-error")).exists():
        print("sensitive error", file=sys.stderr)
        sys.exit(1)
else:
    name = commands.get(tuple(shell))
if name is None:
    sys.exit(2)
sys.stdout.buffer.write((root / name).read_bytes())
'''


def _row(buffer, seconds, uid, pid, payload, ns=0, tid=None):
    return struct.pack("<HHiIIIII", len(payload), 28, pid, tid or pid, _EPOCH + seconds, ns, buffer, uid) + payload


def _event(tag, seconds, *fields, writer_uid=1000, ns=0):
    encoded = struct.pack("<IBB", tag, 3, len(fields))
    for item in fields:
        if isinstance(item, int):
            encoded += struct.pack("<Bi", 0, item)
        else:
            raw = item.encode()
            encoded += struct.pack("<BI", 2, len(raw)) + raw
    return _row(2, seconds, writer_uid, 194, encoded, ns=ns)


def _crash(tag, pid, seconds, messages, uid=_UID, ns=0, tid=None):
    payload = bytes([6 if tag == "AndroidRuntime" else 7]) + tag.encode() + b"\0" + messages.encode() + b"\0"
    return _row(4, seconds, uid, pid, payload, ns=ns, tid=tid)


def _java(pid, seconds, package=_PACKAGE, uid=_UID, ns=0):
    return _crash("AndroidRuntime", pid, seconds, (
        f"FATAL EXCEPTION: private-thread-id\nProcess: {package}, PID: {pid}\n"
        "java.lang.IllegalStateException: private-token https://private.example/account\n"
        "\tat dev.apploop.fixture.PrivateIdentifier.run(PrivateUser.kt:18)\n"
        "\tat dev.thirdparty.ExternalIdentifier.run(Other.java:27)"
    ), uid=uid, ns=ns)


def _native(seconds, pid=81, reporter=552, package=_PACKAGE, uid=_UID):
    messages = [
        "*** *** *** *** ***",
        "Build fingerprint: 'private-model/string'",
        f"Cmdline: {package}",
        f"pid: {pid}, tid: {pid}, name: private-thread  >>> {package} <<<",
        f"uid: {uid}",
        "signal 6 (SIGABRT), code -1 (SI_QUEUE), fault addr 0xdeadbeef",
        "Abort message: 'private account id'",
        "    #00 pc 0000000000051b20 /data/private/libsample.so (SecretFunction+20)",
    ]
    return b"".join(_crash("DEBUG", reporter, seconds, line, uid=0) for line in messages)


class AndroidDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        scope = tempfile.TemporaryDirectory()
        self.addCleanup(scope.cleanup)
        self.root = Path(scope.name)
        self.home = self.root / "state"
        self.home.mkdir(mode=0o700)
        adb = self.root / "sdk" / "platform-tools" / "adb"
        adb.parent.mkdir(parents=True)
        adb.write_text(f"#!{sys.executable}\n" + _ADB, encoding="utf-8")
        adb.chmod(0o700)
        env = patch.dict(os.environ, ANDROID_HOME=str(adb.parent.parent), ANDROID_DIAGNOSTICS_TEST=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.write("user", "0\n")
        self.write("boot", "1\n")
        self.write("packages", f"package:{_PACKAGE} uid:{_UID}\npackage:dev.other.app uid:10144\n")
        self.write("ps", f"PID UID COMMAND\n 42 {_UID} {_PACKAGE}\n 43 10144 {_PACKAGE}:spoof\n")
        self.write("events", b"")
        self.write("crash", b"")
        self.clock(10)

    def write(self, name, value):
        (self.root / name).write_bytes(value.encode() if isinstance(value, str) else value)

    def clock(self, seconds, ns=0):
        self.write("date", f"{_EPOCH + seconds}.{ns:09d}\n")
        self.write("uptime", f"{100 + seconds}.00 930.00\n")

    def call(self, **changes):
        args = {"package": _PACKAGE, "serial": _SERIAL, "allowDevice": True, **changes}
        return handle(_TOOL, args, self.root, self.home)

    def commands(self):
        path = self.root / "commands"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_code(self, expected, **args):
        with self.assertRaises(Fault) as raised:
            self.call(**args)
        self.assertEqual(raised.exception.code, expected)

    def test_checkpoint_scopes_ids_and_keeps_only_new_failure_evidence(self):
        checkpoint = self.call(checkpoint=True)["checkpointId"]
        self.assertFalse(any("logcat" in row for row in self.commands()))
        self.clock(13)
        self.write("crash", _java(21, 9) + _java(22, 10) + _java(23, 10, ns=1))
        self.write("events", _event(30039, 11, 0, 23, _PACKAGE, 1, "java.lang.IllegalStateException",
                                    "private-message", "private.java", 80, 0)
                   + _event(30011, 12, 0, 23, _PACKAGE, 900, 19))
        result = self.call(checkpointId=checkpoint)
        self.assertEqual(result["evidenceStatus"], "found")
        self.assertEqual([event["pid"] for event in result["events"]], [23])
        event = result["events"][0]
        self.assertEqual(event["kind"], "javaCrash")
        self.assertEqual(event["exceptionType"], "java.lang.IllegalStateException")
        self.assertEqual(event["stackFrameCount"], 2)
        self.assertEqual(event["processStatus"], "exited")
        self.assertEqual(event["sources"], ["AndroidRuntime", "am_crash"])
        self.assertEqual(result["processes"]["pids"], [42])
        self.assertTrue(all("-c" not in row and "--clear" not in row for row in self.commands()))
        for private in ("private", "PrivateIdentifier", "ExternalIdentifier", "10143"):
            self.assertNotIn(private, json.dumps(result))
        receipt = self.home / "android-diagnostics" / "checkpoints.json"
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private", receipt.read_text())
        self.assert_code("ANDROID_DIAGNOSTICS_CHECKPOINT_UNAVAILABLE", checkpointId="0" * 32)
        self.assert_code("ANDROID_DIAGNOSTICS_CHECKPOINT_UNAVAILABLE", checkpointId=checkpoint,
                         serial="emulator-5554")
        self.assert_code("INVALID_ARGUMENTS", checkpoint=True, checkpointId=checkpoint)

    def test_native_anr_and_wrong_package_uid_or_android_user(self):
        libc = _crash("libc", 81, 6, (
            "Fatal signal 6 (SIGABRT), code -1 (SI_QUEUE), fault addr 0x1234 "
            "in tid 81 (private-thread), pid 81 (truncated-name)"
        ))
        spoof = _crash("Input", 37, 2,
                       "text\nFATAL EXCEPTION: main\nProcess: " + _PACKAGE + ", PID: 37")
        same_uid_other = _java(84, 4, package="dev.different.application")
        different_uid = _java(85, 5, uid=10144)
        self.write("crash", spoof + same_uid_other + different_uid + libc + _native(7)
                   + _native(8, pid=82, reporter=553, package=_PACKAGE + ".clone")
                   + _native(8, pid=83, reporter=554, uid=10144))
        self.write("events", _event(30039, 7, 0, 81, _PACKAGE, 1, "Native crash", "private", "private", 0, 0)
                   + _event(30014, 4, 0, 99, _UID, _PACKAGE, "activity", "private")
                   + _event(30008, 8, 0, 99, _PACKAGE, 1, "Input dispatching timed out (private-account)")
                   + _event(30014, 4, 0, 98, 10144, _PACKAGE, "activity", "private")
                   + _event(30008, 8, 0, 98, _PACKAGE, 1, "Input dispatching timed out (private-account)")
                   + _event(30039, 8, 0, 98, _PACKAGE, 1, "java.lang.SecurityException", "private")
                   + _event(30008, 8, 0, 25, "dev.other.app", 1, "private message")
                   + _event(30008, 8, 10, 26, _PACKAGE, 1, "private message")
                   + _event(30008, 8, 0, 27, _PACKAGE, 1, "private message", writer_uid=10144))
        result = self.call()
        self.assertEqual([item["pid"] for item in result["events"]], [99, 81])
        anr, native = result["events"]
        self.assertEqual(anr["anrCategory"], "inputDispatch")
        self.assertEqual(native["kind"], "nativeCrash")
        self.assertEqual(native["signal"], "SIGABRT")
        self.assertEqual(native["stackFrameCount"], 1)
        self.assertFalse(native["recoverable"])
        self.assertEqual(native["sources"], ["DEBUG", "am_crash", "libc"])
        for private in ("private", "SecretFunction", "dev.other.app", "deadbeef"):
            self.assertNotIn(private, json.dumps(result))
        self.assertEqual(self.call(pid=81)["events"], [native])
        self.assertEqual(self.call(pid=85)["evidenceStatus"], "notObserved")
        self.assertTrue(self.call(limit=1)["truncated"])

    def test_unscoped_arguments_and_shared_uid_fail_closed(self):
        self.assertEqual(TOOLS[0]["name"], "apploop_android_diagnostics")
        self.assert_code("INVALID_ARGUMENTS", package=_PACKAGE + ";echo")
        self.assert_code("INVALID_ARGUMENTS", serial="x;echo")
        self.assert_code("INVALID_ARGUMENTS", pid=True)
        self.assert_code("INVALID_ARGUMENTS", checkpointId="../checkpoints")
        self.assert_code("ANDROID_DEVICE_CONSENT_REQUIRED", allowDevice=False)
        self.assertEqual(self.commands(), [])
        self.assert_code("ANDROID_DEVICE_UNAUTHORIZED", serial="unauthorized-device")
        self.write("packages", f"package:{_PACKAGE}.not_the_target uid:{_UID}\n")
        self.assert_code("ANDROID_DIAGNOSTICS_PACKAGE_UNAVAILABLE")
        self.write("packages", f"package:{_PACKAGE} uid:{_UID}\npackage:dev.other.app uid:{_UID}\n")
        self.assert_code("ANDROID_DIAGNOSTICS_UID_AMBIGUOUS")
        self.assertFalse(any("logcat" in row for row in self.commands()))

    def test_lease_ownership_is_required_even_with_explicit_device_access(self):
        lease_id = "a" * 32
        root = self.home / "android" / "leases" / lease_id
        root.mkdir(parents=True)
        (root / "lease.json").write_text(json.dumps({"leaseId": lease_id, "serial": "emulator-5554",
                                                    "avd": "Fake", "pid": 123}))
        with patch("apploop.android_emulator.Leases._process_state", return_value="owned"), (
                patch("apploop.android_emulator.Leases._owns_console", return_value=True)):
            self.assert_code("ANDROID_LEASE_MISMATCH", leaseId=lease_id)
            checkpoint = self.call(serial="emulator-5554", allowDevice=False, leaseId=lease_id,
                                   checkpoint=True)["checkpointId"]
            self.assert_code("ANDROID_DIAGNOSTICS_CHECKPOINT_UNAVAILABLE", serial="emulator-5554",
                             checkpointId=checkpoint)
            self.assertEqual(self.call(serial="emulator-5554", allowDevice=False, leaseId=lease_id,
                                       checkpointId=checkpoint)["evidenceStatus"], "notObserved")

    def test_expired_and_changed_clock_are_explicit_faults(self):
        checkpoint = self.call(checkpoint=True)["checkpointId"]
        self.write("boot", "2\n")
        self.assert_code("ANDROID_DIAGNOSTICS_CLOCK_CHANGED", checkpointId=checkpoint)
        self.write("boot", "1\n")
        self.clock(30)
        self.write("uptime", "111.00 930.00\n")
        self.assert_code("ANDROID_DIAGNOSTICS_CLOCK_CHANGED", checkpointId=checkpoint)
        self.write("uptime", "130.00 930.00\n")
        with patch("apploop.android_diagnostics.time.time", return_value=1_900_000_000):
            self.assert_code("ANDROID_DIAGNOSTICS_CHECKPOINT_UNAVAILABLE", checkpointId=checkpoint)

    def test_buffer_failures_or_output_caps_surface_as_missing(self):
        self.write("crash", b"malformed-record")
        self.write("events-error", b"")
        result = self.call()
        self.assertEqual(result["evidenceStatus"], "unknown")
        self.assertEqual(result["missing"], ["eventsBuffer", "crashBuffer"])
        self.assertNotIn("sensitive", str(result))
        self.write("crash", b"X" * (2 * 1024 * 1024 + 1))
        self.write("crash-tail", _java(32, 1))
        result = self.call()
        self.assertEqual(result["evidenceStatus"], "found")
        self.assertEqual(result["events"][0]["pid"], 32)
        self.assertEqual(result["buffers"]["crash"], "limited")
        self.assertTrue(result["truncated"])

    def test_pid_reuse_missing_trace_and_unverified_live_state(self):
        self.write("crash", _java(7, 1))
        self.write("events", _event(30014, 2, 0, 7, 10144, "dev.other.app", "activity", "private")
                   + _event(30011, 3, 0, 7, _PACKAGE, 900, 19)
                   + _event(30014, 3, 0, 9, _UID, _PACKAGE + ":background", "activity", "private")
                   + _event(30039, 4, 0, 9, _PACKAGE + ":background", 1, "dev.other.SecretError",
                            "secret", "Secret.kt", 31, 0))
        self.write("ps", "unexpected output\n")
        result = self.call()
        self.assertEqual(result["processes"]["status"], "unknown")
        self.assertEqual(result["missing"], ["processSnapshot"])
        unknown, reused = result["events"]
        self.assertEqual(unknown["processRole"], "secondary")
        self.assertIsNone(unknown["exceptionType"])
        self.assertIn("exceptionType", unknown["missing"])
        self.assertEqual(reused["processStatus"], "unknown")
        self.assertNotIn("Secret", str(result))


if __name__ == "__main__":
    unittest.main()

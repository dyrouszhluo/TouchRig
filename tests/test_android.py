import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
import zlib

from apploop.android import TOOLS, handle
from apploop.android_emulator import Leases
from apploop.android_wire import command
from apploop.extension_api import Fault


_ADB = r'''
import os, json, sys
from pathlib import Path

state = Path(os.environ["ANDROID_TEST_DIR"])
args = sys.argv[1:]
with (state / "commands").open("a") as out:
    print(json.dumps(args), file=out)
if args == ["devices", "-l"]:
    print("List of devices attached")
    print((state / "devices").read_text(), end="")
    if (state / "emulator").exists():
        print((state / "emulator").read_text() + " device product:test")
elif args[:1] == ["-s"]:
    action = args[2:]
    if action == ["exec-out", "uiautomator", "dump", "/dev/tty"]:
        sys.stdout.buffer.write((state / "hierarchy").read_bytes())
    elif action == ["exec-out", "screencap", "-p"]:
        sys.stdout.buffer.write((state / "preview").read_bytes())
    elif action == ["shell", "getprop", "sys.boot_completed"]:
        print("0" if (state / "never_boot").exists() else "1")
    elif action[:1] == ["install"]:
        print("Success")
    elif action[:4] == ["shell", "am", "start", "-W"]:
        print("Status: ok")
    elif action[:3] in (["shell", "am", "force-stop"], ["shell", "input", "tap"]):
        pass
    else:
        sys.exit(9)
else:
    sys.exit(9)
'''

_EMULATOR = r'''
import json, os, socket, sys, time
from pathlib import Path

state = Path(os.environ["ANDROID_TEST_DIR"])
args = sys.argv[1:]
if args == ["-list-avds"]:
    print("Test_AVD")
    sys.exit(0)
with (state / "emulator_args").open("w") as out:
    json.dump(args, out)
avd_dir = Path(os.environ["ANDROID_AVD_HOME"])
assert (avd_dir / "Test_AVD.ini").is_file()
data = Path(args[args.index("-datadir") + 1])
assert (data / "config.ini").is_file()
assert not (data / "userdata-qemu.img").exists()
port = int(args[args.index("-port") + 1])
with socket.socket() as console:
    console.bind(("127.0.0.1", port))
    console.listen()
    (state / "emulator").write_text(f"emulator-{port}")
    time.sleep(300)
'''

_RESOURCE = "org.apploop.test:id/main"
_UI = (b'<?xml version="1.0"?><hierarchy rotation="0"><node resource-id="org.apploop.test:id/main" '
       b'class="android.widget.Button" package="org.apploop.test" text="private message" '
       b'content-desc="TOP SECRET" enabled="true" clickable="true" bounds="[10,20][42,64]" />'
       b'</hierarchy>\nUI hierarchy dumped to: /dev/tty')


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _png():
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + _chunk(b"tEXt", b"private\0metadata") + _chunk(b"IDAT", zlib.compress(b"\x00\x12\x34\x56\xff"))
            + _chunk(b"IEND", b""))


class AndroidTests(unittest.TestCase):
    def setUp(self):
        scope = tempfile.TemporaryDirectory()
        self.addCleanup(scope.cleanup)
        self.root = Path(scope.name)
        self.home = self.root / "home"
        self.sdk = self.root / "sdk"
        self.avd = self.root / "avds"
        self.avd.mkdir()
        original = self.avd / "Test_AVD.avd"
        original.mkdir()
        (self.avd / "Test_AVD.ini").write_text(
            f"path={original}\npath.rel=avd/Test_AVD.avd\ntarget=android-35\n")
        (original / "config.ini").write_text(
            "image.sysdir.1=system-images/test\nsdcard.path=/private/sdcard.img\n")
        (original / "userdata-qemu.img").write_text("existing data")
        for file, contents in [("platform-tools/adb", _ADB), ("emulator/emulator", _EMULATOR)]:
            script = self.sdk / file
            script.parent.mkdir(parents=True)
            script.write_text(f"#!{sys.executable}\n" + contents)
            script.chmod(0o700)
        (self.root / "devices").write_text("phone-1 device product:private-model\n"
                                           "serial-two unauthorized\n"
                                           "emulator-5554 offline\n")
        (self.root / "hierarchy").write_bytes(_UI)
        (self.root / "preview").write_bytes(_png())
        env = patch.dict(os.environ, ANDROID_HOME=str(self.sdk), ANDROID_AVD_HOME=str(self.avd),
                         ANDROID_TEST_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def call(self, name, **args):
        return handle("android_" + name, args, self.root, self.home)

    def target(self, name, **args):
        return self.call(name, serial="phone-1", allowDevice=True, **args)

    def test_discovery_consent_and_auth(self):
        self.assertTrue(all(item["name"].startswith("apploop_android_") for item in TOOLS))
        result = self.call("devices")
        self.assertNotIn("private-model", str(result))
        self.assertEqual(result["devices"][2]["kind"], "emulator")
        self.assertEqual(self.call("avds")["avds"], ["Test_AVD"])
        with self.assertRaisesRegex(Fault, "allowDevice=true"):
            self.call("tap", serial="phone-1", resourceId=_RESOURCE)
        with self.assertRaisesRegex(Fault, "Authorize"):
            self.call("snapshot", serial="serial-two", allowDevice=True)
        with self.assertRaisesRegex(Fault, "Select"):
            self.call("snapshot", serial="unknown", allowDevice=True)
        self.assertNotIn('"-s"', (self.root / "commands").read_text())

    def test_app_actions_and_validation(self):
        (self.root / "app.apk").write_bytes(b"fake apk")
        self.assertTrue(self.target("install", apk="app.apk")["installed"])
        component = "org.apploop.test/.MainActivity"
        self.assertTrue(self.target("start", component=component)["started"])
        self.assertTrue(self.target("stop", package="org.apploop.test")["stopped"])
        (self.root / "escape.apk").symlink_to("/tmp/absent.apk")
        for bad in ("../app.apk", str(self.root / "app.apk"), "escape.apk"):
            with self.assertRaises(Fault):
                self.target("install", apk=bad)
        for bad in ("org.apploop.test/.Main;ls", "org.apploop.test/\u2603", "--action"):
            with self.assertRaises(Fault):
                self.target("start", component=bad)
        logs = [json.loads(line) for line in (self.root / "commands").read_text().splitlines()]
        actions = [row for row in logs if row != ["devices", "-l"]]
        self.assertEqual(len(actions), 3)
        self.assertTrue(all(row[:2] == ["-s", "phone-1"] for row in actions))
        self.assertEqual(actions[1][-1], component)

    def test_ui_sanitization_tap_and_assert(self):
        nodes = self.target("snapshot", package="org.apploop.test")["nodes"]
        self.assertEqual(nodes, [{"bounds": [10, 20, 42, 64], "resourceId": _RESOURCE,
                                  "class": "android.widget.Button", "enabled": True, "clickable": True}])
        self.assertTrue(self.target("tap", resourceId=_RESOURCE)["tapped"])
        self.assertTrue(self.target("wait", resourceId=_RESOURCE, timeoutSeconds=1)["present"])
        self.assertFalse(self.target("assert", resourceId="org.apploop.test:id/absent", present=False)["present"])
        self.assertIn('"tap", "26", "42"', (self.root / "commands").read_text())
        with self.assertRaises(Fault) as raised:
            self.target("assert", resourceId=_RESOURCE, present=False)
        self.assertEqual(raised.exception.exit_code, 1)
        (self.root / "hierarchy").write_bytes(_UI.replace(
            b"</hierarchy>", _UI[_UI.index(b"<node"): _UI.index(b"</hierarchy>")] + b"</hierarchy>"))
        with self.assertRaisesRegex(Fault, "one visible"):
            self.target("tap", resourceId=_RESOURCE)
        (self.root / "hierarchy").write_text("ERROR: could not get idle state")
        with self.assertRaises(Fault) as raised:
            self.target("assert", resourceId=_RESOURCE, present=False)
        self.assertEqual(raised.exception.exit_code, 3)

    def test_png_is_bounded_and_metadata_removed(self):
        result = self.target("preview")
        self.assertEqual((result["width"], result["height"], result["mimeType"]), (1, 1, "image/png"))
        result_png = base64.b64decode(result["data"])
        self.assertNotIn(b"private", result_png)
        self.assertTrue(result_png.startswith(b"\x89PNG"))
        (self.root / "preview").write_bytes(_png()[:-1])
        with self.assertRaisesRegex(Fault, "usable PNG"):
            self.target("preview")

    @unittest.skipUnless(sys.platform == "darwin", "Uses macOS process identity tools")
    def test_owned_emulator_lease_and_cleanup(self):
        owned = self.call("emulator_start", avd="Test_AVD", timeoutSeconds=5)
        lease_id = owned["leaseId"]
        leases = Leases(self.home)
        try:
            self.assertEqual(leases._process_state(leases._load(lease_id)), "owned")
            self.assertTrue(self.call("snapshot", serial=owned["serial"], leaseId=lease_id)["nodes"])
            self.assertTrue(any(item.get("leaseId") == lease_id for item in self.call("devices")["devices"]))
            args = json.loads((self.root / "emulator_args").read_text())
            self.assertTrue({"-read-only", "-no-window", "-no-snapshot-save"}.issubset(args))
            self.assertNotIn("sdcard.path", (leases._data(lease_id) / "config.ini").read_text())
            with self.assertRaisesRegex(Fault, "does not own"):
                self.call("snapshot", serial="phone-1", leaseId=lease_id, allowDevice=True)
            with self.assertRaises(Fault):
                self.call("emulator_stop", leaseId="0" * 32)
        finally:
            self.assertTrue(self.call("emulator_stop", leaseId=lease_id)["stopped"])
        self.assertFalse(leases._path(lease_id).exists())
        original = self.avd / "Test_AVD.avd" / "userdata-qemu.img"
        self.assertEqual(original.read_text(), "existing data")

    @unittest.skipUnless(sys.platform == "darwin", "Uses macOS process identity tools")
    def test_boot_timeout_cleans_child(self):
        (self.root / "never_boot").touch()
        with self.assertRaises(Fault) as raised:
            self.call("emulator_start", avd="Test_AVD", timeoutSeconds=1)
        self.assertEqual(raised.exception.code, "ANDROID_BOOT_TIMEOUT")
        self.assertEqual([file.name for file in Leases(self.home).root.iterdir()], [".lock"])

    def test_unrelated_projects_reserve_different_ports_before_console_bind(self):
        # Neither fake child has bound its console yet. A bind-only check lets
        # both launchers through with the same port during this window.
        ready = Barrier(2, timeout=8)

        def pending(_tool, _avd, port, _lease, _data, _timeout):
            ready.wait()
            return port

        roots = [Leases(self.root / project / "home") for project in ("first", "second")]
        with patch.object(Path, "home", return_value=self.root), \
                patch.object(Leases, "_boot", side_effect=pending), ThreadPoolExecutor(2) as pool:
            ports = list(pool.map(lambda lease: lease.start("Test_AVD", 5), roots))
        self.assertEqual(len(set(ports)), 2)

    def test_failed_boot_releases_port_for_another_project(self):
        ports = []

        def failed(_tool, _avd, port, _lease, _data, _timeout):
            ports.append(port)
            raise Fault("ANDROID_EMULATOR_START_FAILED", "Simulated boot failure.", 4)

        with patch.object(Path, "home", return_value=self.root), patch.object(Leases, "_boot", side_effect=failed), \
                patch("apploop.android_emulator.socket.socket"):
            for project in ("a", "b"):
                with self.assertRaisesRegex(Fault, "Simulated boot failure"):
                    Leases(self.root / project).start("Test_AVD", 5)
        self.assertEqual(ports, [5556, 5556])  # Fake ADB reports 5554 offline.

    def test_command_limits(self):
        with self.assertRaises(Fault) as limit:
            command([sys.executable, "-c", "print('x' * 1000)"], limit=10)
        self.assertEqual(limit.exception.code, "ANDROID_OUTPUT_LIMIT")
        with self.assertRaises(Fault) as timeout:
            command([sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.1)
        self.assertEqual(timeout.exception.code, "ANDROID_COMMAND_TIMEOUT")


if __name__ == "__main__":
    unittest.main()

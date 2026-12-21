import unittest
from unittest.mock import patch

from apploop.android_frame import freeze, gesture
from apploop.extension_api import Fault
from apploop.review_capture import _android_debugger


SERIAL = "emulator-5554"
PACKAGE = "dev.apploop.androidlab"
APK = f"/data/app/~~testSuffix=/{PACKAGE}-testInstall==/base.apk"
IMAGE = {"mimeType": "image/png", "data": "dGVzdA==", "width": 720, "height": 1600}


def window(index, token, title, package, kind, bounds, flags, *, visible=True):
    visibility = str(visible).lower()
    return f"""  Window #{index} Window{{{token} u0 {title}}}:
    mDisplayId=0 rootTaskId=1 mSession=Session{{a87ac 2900:u0a10149}}
    mOwnerUid=10149 showForAllUsers=false package={package} appop=NONE
    mAttrs={{(0,0)(fillxfill) sim={{adjust=pan}} ty={kind}
      fl={flags}
    }}
    Frames: parent=[0,0][720,1600] display=[0,0][720,1600] frame={bounds}
    isOnScreen={visibility}
    isVisible={visibility}
"""


def windows(*, focused="4935122", owner=PACKAGE, flags="LAYOUT_IN_SCREEN HARDWARE_ACCELERATED", overlay=""):
    # The historical ANR window precedes the live display and window sections.
    return ("WINDOW MANAGER LAST ANR (dumpsys window lastanr)\n"
            + window(0, "9b58c44", "dev.example.other/.Anr", "dev.example.other", "BASE_APPLICATION",
                     "[0,0][720,1600]", "SECURE")
            + f"""WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)
  Display: mDisplayId=0 (organized)
    init=720x1600 280dpi cur=720x1600 app=720x1600
  mCurrentFocus=Window{{{focused} u0 {PACKAGE}/.MainActivity}}
    mRotation=0 mDeferredRotationPauseCount=0
      mDisplayFrame=Rect(0, 0 - 720, 1600)
        InsetsSource id=c0440001 type=navigationBars frame=[0,1516][720,1600] visible=true flags= sideHint=BOTTOM
        InsetsSource id=fff30000 type=statusBars frame=[0,0][720,42] visible=true flags= sideHint=TOP
        InsetsSource id=00020004 type=systemGestures frame=[0,0][64,1600] visible=true flags= sideHint=LEFT
WINDOW MANAGER WINDOWS (dumpsys window windows)
"""
            + window(0, "75f1667", "ScreenDecorOverlayBottom", "com.android.systemui", "NAVIGATION_BAR_PANEL",
                     "[0,0][720,1600]", "NOT_FOCUSABLE NOT_TOUCHABLE")
            + window(1, "ed226d4", "Taskbar", "com.android.launcher3", "NAVIGATION_BAR", "[0,1516][720,1600]",
                     "NOT_FOCUSABLE")
            + window(2, "436437d", "StatusBar", "com.android.systemui", "STATUS_BAR", "[0,0][720,42]",
                     "NOT_FOCUSABLE")
            + window(3, "346429a", "com.android.launcher3/.QuickstepLauncher", "com.android.launcher3",
                     "BASE_APPLICATION", "[0,0][720,1600]", "LAYOUT_IN_SCREEN", visible=False)
            + window(4, focused, f"{PACKAGE}/.MainActivity", owner, "BASE_APPLICATION", "[0,0][720,1600]", flags)
            + overlay).encode()


def node(*, text="", cls="android.widget.TextView", package=PACKAGE, bounds="[120,100][300,250]", attrs="", child=""):
    return (f'<node class="{cls}" package="{package}" bounds="{bounds}" text="{text}" {attrs}>'
            f'{child}</node>')


def hierarchy(*, rotation="0", children=""):
    root = node(cls="android.widget.FrameLayout", bounds="[0,0][720,1600]", child=children)
    return f'<?xml version="1.0"?><hierarchy rotation="{rotation}">{root}</hierarchy>\nUI hierarchy dumped'.encode()


class AndroidFrameTests(unittest.TestCase):
    def setUp(self):
        self.hierarchies = [hierarchy(), hierarchy()]
        self.windows = [windows()] * 4
        self.actions = []
        self.path_output = f"package:{APK}\n".encode()
        self.status = 0
        patcher = patch("apploop.android_frame.adb", side_effect=self.adb)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("apploop.android_frame.preview", side_effect=self.preview)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_review_owner_pid_requires_all_visible_same_package_windows_in_one_process(self):
        self.assertEqual(freeze(SERIAL, PACKAGE, include_owner_pid=True)["ownerPid"], 2900)
        panel = window(5, "51f36f", "AppPanel", PACKAGE, "APPLICATION_PANEL", "[0,0][240,300]", "")
        self.windows = [windows(overlay=panel.replace("2900:u", "2901:u"))] * 4
        self.hierarchies = [hierarchy(), hierarchy()]
        self.assertIsNone(freeze(SERIAL, PACKAGE, include_owner_pid=True)["ownerPid"])

    def test_debugger_detached_requires_fresh_matching_bracket_and_window_process(self):
        sample = {"processInstance": "a" * 32, "debuggerPid": 2900, "debuggerSample": "detached",
                  "connected": True, "freshness": "fresh"}
        self.assertEqual(_android_debugger(sample, sample, 2900),
                         {"state": "detached", "used": False, "nativeCommandUsed": False,
                          "source": "androidProcessSampling"})
        for before, after, pid in (({}, sample, 2900), (sample, {}, 2900), (sample, sample, None),
                                   (sample, sample, 2901), (sample, {**sample, "freshness": "stale"}, 2900),
                                   (sample, {**sample, "processInstance": "b" * 32}, 2900)):
            self.assertEqual(_android_debugger(before, after, pid), {"state": "unavailable"})
        self.assertIs(_android_debugger({**sample, "debuggerSample": "observed"}, sample, 2900)["used"], True)

    def adb(self, *args, serial, **_options):
        self.assertEqual(serial, SERIAL)
        self.actions.append(args)
        if args == ("shell", "dumpsys", "window", "-a"):
            return 0, self.windows.pop(0)
        if args == ("exec-out", "uiautomator", "dump", "/dev/tty"):
            return 0, self.hierarchies.pop(0)
        if args == ("shell", "getprop", "ro.build.version.release"):
            return 0, b"15\n"
        if args == ("shell", "dumpsys", "package", PACKAGE):
            return 0, f"Packages:\n  Package [{PACKAGE}] (a12b34):\n    versionCode=23 minSdk=24\n    versionName=1.4\n".encode()
        if args == ("shell", "pm", "path", "--user", "0", PACKAGE):
            return 0, self.path_output
        if args == ("shell", "sha256sum", APK):
            return 0, f"{'a' * 64}  {APK}\n".encode()
        if args[:4] == ("shell", "input", "-d", "0"):
            return self.status, b"private command output"
        self.fail(f"Unexpected ADB action: {args}")

    def preview(self, serial):
        self.assertEqual(serial, SERIAL)
        self.actions.append(("png",))
        return IMAGE

    def test_frame_has_sanitized_tree_with_build_identity(self):
        button = node(text="Sign in", cls="android.widget.Button",
                      attrs=f'resource-id="{PACKAGE}:id/login" enabled="true" clickable="true" scrollable="true" '
                            'content-desc="private content"')
        address = node(text="private@example.test", bounds="[120,250][300,280]")
        invisible = node(text="Invisible", attrs='visible-to-user="false"')
        self.hierarchies = [hierarchy(children=button + address + invisible)] * 2
        frame = freeze(SERIAL)
        self.assertEqual((frame["platform"], frame["package"], frame["unit"], frame["data"]),
                         ("android", PACKAGE, "px", IMAGE["data"]))
        self.assertEqual(frame["consistency"], "verifiedWindow")
        self.assertFalse(frame["truncated"])
        self.assertIs(type(frame["capturedAt"]), int)
        self.assertEqual(frame["build"], {"deviceType": "emulator", "runtime": "Android 15", "versionCode": 23,
                                          "versionName": "1.4", "appDigest": "a" * 64})
        self.assertEqual(len(frame["nodes"]), 3)
        self.assertIsNone(frame["nodes"][0]["parent"])
        self.assertEqual(frame["nodes"][1], {"index": 1, "parent": 0, "class": "android.widget.Button",
                                             "bounds": [120, 100, 300, 250], "clickable": True, "enabled": True,
                                             "scrollable": True, "label": "Sign in", "identifier": f"{PACKAGE}:id/login"})
        self.assertNotIn("label", frame["nodes"][2])
        self.assertNotIn("private", str(frame))
        evidence = [action[0] for action in self.actions if action[0] in {"png", "exec-out"}]
        self.assertEqual(evidence, ["exec-out", "png", "exec-out"])

    def test_hierarchy_drift_returns_image_only(self):
        self.hierarchies = [hierarchy(children=node(text="First")), hierarchy(children=node(text="Second"))]
        self.path_output = f"package:/data/app/{PACKAGE}-X;ls/base.apk\n".encode()
        frame = freeze(SERIAL, PACKAGE)
        self.assertEqual(frame["consistency"], "imageOnly")
        self.assertEqual(frame["nodes"], [])
        self.assertNotIn("appDigest", frame["build"])
        self.assertFalse(any(action[:2] == ("shell", "sha256sum") for action in self.actions))

    def test_window_and_rotation_are_checked(self):
        self.hierarchies = [hierarchy(rotation="1")] * 2
        self.assertEqual(freeze(SERIAL, PACKAGE)["consistency"], "imageOnly")
        self.windows = [windows(), windows(), windows(focused="bb912a"), windows()]
        self.hierarchies = [hierarchy()] * 2
        with self.assertRaisesRegex(Fault, "verify the selected foreground window"):
            freeze(SERIAL, PACKAGE)

    def test_capture_is_blocked_by_other_windows_and_actual_owner(self):
        untrusted = window(5, "1123a", "Tooltip", "dev.example.other", "APPLICATION_OVERLAY", "[0,0][300,200]",
                           "NOT_FOCUSABLE")
        for dump in (windows(overlay=untrusted), windows(owner="dev.example.other")):
            with self.subTest(dump=dump[-100:]):
                self.windows = [dump]
                with self.assertRaisesRegex(Fault, "verify the selected foreground window"):
                    freeze(SERIAL, PACKAGE)
        self.assertNotIn(("png",), self.actions)

    def test_secure_and_filled_input_block_capture(self):
        for flags in ("LAYOUT_IN_SCREEN SECURE", "0x00002000"):
            self.windows = [windows(flags=flags)]
            with self.assertRaisesRegex(Fault, "sensitive input"):
                freeze(SERIAL, PACKAGE)
        for field in (node(cls="android.widget.EditText", text="Private data"), node(attrs='password="true"')):
            self.windows = [windows()] * 4
            self.hierarchies = [hierarchy(children=field)]
            with self.assertRaisesRegex(Fault, "sensitive input"):
                freeze(SERIAL, PACKAGE)
        self.assertNotIn(("png",), self.actions)

    def test_node_limit_keeps_valid_parents_and_still_checks_later_nodes(self):
        children = node(text="Item") * 351
        self.hierarchies = [hierarchy(children=children)] * 2
        frame = freeze(SERIAL)
        self.assertTrue(frame["truncated"])
        self.assertEqual(len(frame["nodes"]), 350)
        self.assertEqual(frame["nodes"][-1]["parent"], 0)
        self.windows = [windows()] * 4
        self.hierarchies = [hierarchy(children=children), hierarchy(children=children + node(attrs='password="true"'))]
        with self.assertRaisesRegex(Fault, "sensitive input"):
            freeze(SERIAL)

    def test_gestures_target_only_the_safe_interior(self):
        self.assertEqual(gesture(SERIAL, PACKAGE, {"operation": "tapPoint", "x": .5, "y": .5}),
                         {"activated": True, "platform": "android", "package": PACKAGE, "operation": "tapPoint"})
        self.assertEqual(self.actions[-1], ("shell", "input", "-d", "0", "tap", "360", "800"))
        gesture(SERIAL, PACKAGE, {"operation": "swipe", "x": .4, "y": .6, "endX": .4, "endY": .2})
        self.assertEqual(self.actions[-1], ("shell", "input", "-d", "0", "swipe", "288", "959", "288", "320", "300"))
        for x, y in ((.05, .5), (.5, .01), (.5, .99)):
            self.windows = [windows()]
            with self.assertRaisesRegex(Fault, "touchable area"):
                gesture(SERIAL, PACKAGE, {"operation": "swipe", "x": .5, "y": .5, "endX": x, "endY": y})
        self.assertEqual(len([action for action in self.actions if action[:2] == ("shell", "input")]), 2)

    def test_invalid_target_coordinates_and_command_failure(self):
        for serial, package, x in (("phone-1", PACKAGE, .5), (SERIAL, "dev.example;ls", .5), (SERIAL, PACKAGE, True),
                                   (SERIAL, PACKAGE, float("nan")), (SERIAL, PACKAGE, -1)):
            self.windows = [windows()]
            with self.assertRaises(Fault) as raised:
                gesture(serial, package, {"operation": "tapPoint", "x": x, "y": .5})
            self.assertEqual(raised.exception.code, "INVALID_ARGUMENTS")
        self.status = 9
        self.windows = [windows()]
        with self.assertRaisesRegex(Fault, "could not deliver the gesture"):
            gesture(SERIAL, PACKAGE, {"operation": "tapPoint", "x": .5, "y": .5})


if __name__ == "__main__":
    unittest.main()

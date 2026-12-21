import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apploop.review_conditions import compare
from apploop.timeline import Timeline


BEFORE = 1_797_875_120_000
AFTER = BEFORE + 120_000
SOURCE = "b" * 64
OBSERVATIONS = (
    ("snapshot", {}),
    ("runtime", {"operation": "inspect"}),
    ("pencil", {"action": "status"}),
)
IOS_ACTIONS = (
    ("tap", {"target": "continue-button"}),
    ("tapPoint", {"x": 0.2, "y": 0.3}),
    ("swipe", {"x": 0.4, "y": 0.8, "endX": 0.4, "endY": 0.3}),
    ("runtime", {"operation": "reset"}),
)


def _capture(path, *, later=False, android=False, actions=(), route="summary", started_at=None):
    captured_at = AFTER if later else BEFORE
    process = ("b" if later else "a") * 32
    started_at = started_at if started_at is not None else captured_at - 1000
    state = {"route": route, "login": {"status": "signed-out"}, "network": {}, "storage": {}}
    with Timeline(path) as timeline, patch("apploop.timeline._now", return_value=started_at) as event_time:
        timeline.event("lifecycle", {"state": "starting"})
        timeline.observe(1, process, state)
        event_time.return_value += 20
        timeline.event("lifecycle", {"state": "connected"})
        for action, args in actions:
            event_time.return_value += 10
            identity = timeline.begin(action, args)
            event_time.return_value += 10
            timeline.finish(identity, ok=True)
        review = timeline.review()
    runtime = {"state": "connected", "connected": True, "freshness": "fresh", "gap": False,
               "aligned": True, "route": route, "login": state["login"], "processInstance": process,
               "seq": 1, "ageMs": 1000}
    context = {"runtime": runtime, "timeline": review,
               "debugger": {"state": "detached", "used": False, "nativeCommandUsed": False}}
    artifact = ("e" if later else "d") * 64
    common = {"context": context, "step": review["step"], "capturedAt": captured_at, "truncated": False}
    if android:
        package = "dev.example.lessons"
        return {**common, "platform": "android", "package": package, "mimeType": "image/png", "unit": "px",
                "width": 720, "height": 1600, "consistency": "verifiedWindow",
                "device": {"platform": "android", "model": "Pixel_API_35", "package": package,
                           "serial": "emulator-5556" if later else "emulator-5554", "leaseId": process},
                "build": {"runtime": "Android 15", "deviceType": "emulator", "appDigest": artifact}}
    source = SOURCE if later else "a" * 64
    return {**common, "platform": "ios", "mimeType": "image/jpeg", "unit": "pt", "width": 440, "height": 956,
            "consistency": "sameTurn", "captureSourceDigest": source,
            "device": {"platform": "ios", "model": "iphone", "demo": False, "sessionId": process,
                       "bundleId": "dev.example.lessons", "app": {"path": "Lessons.xcodeproj", "scheme": "Lessons"}},
            "build": {"version": 1, "status": "measured", "sourceDigest": source, "appDigest": artifact,
                      "envFingerprint": "c" * 64, "configuration": "Debug-iphonesimulator",
                      "dataBaseline": "disposable-empty", "runtime": "com.apple.CoreSimulator.SimRuntime.iOS-27-3",
                      "deviceType": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max"}}


class ConditionsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def pair(self, *, original=IOS_ACTIONS, fresh=IOS_ACTIONS, android=False, route="summary", started_at=None):
        original_path = Path(tempfile.mkdtemp(dir=self.root))
        fresh_path = Path(tempfile.mkdtemp(dir=self.root))
        original = _capture(original_path, android=android, actions=original)
        fresh = _capture(fresh_path, later=True, android=android, actions=fresh, route=route, started_at=started_at)
        fields = ("capturedAt", "width", "height", "mimeType", "unit", "truncated", "consistency")
        card = {key: original[key] for key in ("build", "device", "context", "step")}
        if not android:
            card["captureSourceDigest"] = original["captureSourceDigest"]
        card.update(frame={key: original[key] for key in fields}, createdAt=BEFORE + 2)
        return card, fresh

    def assertResult(self, expected, card, frame, **options):
        if "source_digest" not in options:
            options["source_digest"] = SOURCE
        self.assertEqual(compare(card, frame, **options), {"eligible": expected == "COMPARABLE", "reason": expected})

    def test_manual_ios_replays_ordered_actions_and_ignores_read_only_controls(self):
        card, frame = self.pair(fresh=(*OBSERVATIONS, *IOS_ACTIONS))
        initial = copy.deepcopy((card, frame))
        self.assertResult("COMPARABLE", card, frame)
        self.assertEqual((card, frame), initial)

    def test_fresh_launch_without_steps_is_comparable(self):
        card, frame = self.pair(original=(), fresh=OBSERVATIONS)
        self.assertResult("COMPARABLE", card, frame)
        baseline = frame["context"]["timeline"]["events"][0]
        baseline["ts"] = BEFORE - 1
        self.assertResult("PROCESS_NOT_FRESH", card, frame)

    def test_same_count_with_different_order_or_operands_is_ineligible(self):
        card, frame = self.pair(fresh=tuple(reversed(IOS_ACTIONS)))
        self.assertResult("ACTIONS_CHANGED", card, frame)
        card, frame = self.pair(fresh=(("tap", {"target": "back-button"}), *IOS_ACTIONS[1:]))
        self.assertResult("ACTIONS_CHANGED", card, frame)
        frame["context"]["timeline"]["events"][2]["args"]["target"] = "continue-button"
        frame["context"]["timeline"]["events"][4]["args"]["xPermille"] = 201
        self.assertResult("ACTIONS_CHANGED", card, frame)

    def test_mutations_with_unavailable_arguments_are_ineligible_even_when_labels_match(self):
        for action in (("tap", {"target": "redacted target"}), ("gallery", {"asset": "sample.png"}),
                       ("runtime", {"operation": "perform", "params": {"name": "next"}}),
                       ("pencil", {"action": "stroke"}), ("gatt", {"operation": "write"}),
                       ("source", {"camera": "synthetic"})):
            with self.subTest(action=action[0]):
                card, frame = self.pair(original=(action,), fresh=(action,))
                self.assertResult("ACTION_UNSUPPORTED", card, frame)

    def test_manual_requires_complete_successful_action_markers_and_baseline(self):
        card, frame = self.pair()
        edits = (
            ("truncated history", lambda history: history.update(truncated=True)),
            ("gap", lambda history: history.update(gap=True)),
            ("missing baseline", lambda history: history["events"].pop(0)),
            ("missing finish", lambda history: history["events"].pop()),
            ("failed finish", lambda history: history["events"][-1].update(ok=False)),
            ("missing action marker", lambda history: history.pop("actionId")),
            ("different marker", lambda history: history.update(actionId="6" * 32)),
            ("different count", lambda history: history.update(step=0)),
            ("out-of-frame action", lambda history: history["events"][-1].update(ts=AFTER + 1)),
        )
        for label, edit in edits:
            with self.subTest(label=label):
                changed = copy.deepcopy(frame)
                edit(changed["context"]["timeline"])
                self.assertResult("TIMELINE_INCOMPLETE", card, changed)

    def test_scenario_bypasses_route_and_manual_replay_but_checks_health(self):
        card, frame = self.pair(fresh=(), route="start")
        self.assertResult("ROUTE_CHANGED", card, frame)
        self.assertResult("COMPARABLE", card, frame, scenario=True)
        frame["context"]["timeline"]["truncated"] = True
        self.assertResult("COMPARABLE", card, frame, scenario=True)
        frame["context"]["timeline"]["incident"] = {"reason": "APP_CRASHED"}
        self.assertResult("TIMELINE_INCIDENT", card, frame, scenario=True)

    def test_requires_measured_changes_and_current_checkout(self):
        card, frame = self.pair()
        self.assertResult("STALE_SOURCE", card, frame, source_digest=None)
        self.assertResult("STALE_SOURCE", card, frame, source_digest="0" * 64)
        for reason, edit in (
            ("ORIGINAL_BUILD_UNAVAILABLE", lambda c, f: c["build"].pop("appDigest")),
            ("ORIGINAL_BUILD_MISMATCH", lambda c, f: c.pop("captureSourceDigest")),
            ("BUILD_UNAVAILABLE", lambda c, f: f["build"].update(status="source_changed")),
            ("STALE_SOURCE", lambda c, f: f.pop("captureSourceDigest")),
            ("BUILD_UNCHANGED", lambda c, f: f["build"].update(appDigest=c["build"]["appDigest"])),
            ("ENV_CHANGED", lambda c, f: f["build"].update(runtime="com.apple.CoreSimulator.SimRuntime.iOS-26-2")),
            ("ENV_CHANGED", lambda c, f: f["build"].update(deviceType="com.apple.CoreSimulator.SimDeviceType.iPhone-17")),
            ("TARGET_CHANGED", lambda c, f: f["device"]["app"].update(scheme="Sibling")),
            ("TARGET_UNAVAILABLE", lambda c, f: f["device"].pop("demo")),
        ):
            with self.subTest(reason=reason):
                original, current = copy.deepcopy((card, frame))
                edit(original, current)
                self.assertResult(reason, original, current)
        frame["build"]["sourceDigest"] = frame["captureSourceDigest"] = card["build"]["sourceDigest"]
        self.assertResult("SOURCE_UNCHANGED", card, frame, source_digest=card["build"]["sourceDigest"])

    def test_requires_later_frame_and_matching_dimensions(self):
        card, frame = self.pair()
        original_width, original_height = frame["width"], frame["height"]
        frame.update(width=original_height, height=original_width)
        self.assertResult("FRAME_CHANGED", card, frame)
        frame.update(width=original_width, height=original_height, consistency="imageOnly")
        self.assertResult("FRAME_UNVERIFIED", card, frame)
        frame.update(consistency="sameTurn", capturedAt=card["createdAt"])
        self.assertResult("INVALID_CAPTURE_TIME", card, frame)
        frame["capturedAt"] = AFTER
        frame["context"]["runtime"]["processInstance"] = card["context"]["runtime"]["processInstance"]
        self.assertResult("PROCESS_UNCHANGED", card, frame, scenario=True)

    def test_requires_healthy_runtime_and_clean_measured_debugger(self):
        card, frame = self.pair()
        for key, changed in (("state", "paused"), ("connected", False), ("freshness", "stale"), ("aligned", False),
                             ("gap", True), ("processInstance", None), ("seq", True)):
            with self.subTest(key=key):
                altered = copy.deepcopy(frame)
                altered["context"]["runtime"][key] = changed
                self.assertResult("RUNTIME_UNAVAILABLE", card, altered, scenario=True)
        for change in ({"state": "unavailable"}, {"used": True}, {"nativeCommandUsed": True}, {"stopId": "stop"}):
            with self.subTest(change=change):
                altered = copy.deepcopy(frame)
                altered["context"]["debugger"].update(change)
                self.assertResult("DEBUGGER_UNCLEAN", card, altered, scenario=True)

    def test_signed_in_identity_requires_matching_measured_proof(self):
        card, frame = self.pair()
        original = card["context"]["runtime"]
        fresh = frame["context"]["runtime"]
        fresh["login"] = {"status": "signed-in"}
        self.assertResult("ACCOUNT_MISMATCH", card, frame)
        original["login"] = {"status": "signed-in"}
        self.assertResult("ACCOUNT_MISMATCH", card, frame)
        original["accountProof"] = fresh["accountProof"] = "c" * 64
        self.assertResult("COMPARABLE", card, frame)
        fresh["accountProof"] = "unicode-é"
        self.assertResult("ACCOUNT_MISMATCH", card, frame)
        fresh["accountProof"] = "d" * 64
        self.assertResult("ACCOUNT_MISMATCH", card, frame, scenario=True)

    def test_android_accepts_same_avd_and_new_apk_across_emulator_ports(self):
        actions = (("tap", {"resourceId": "dev.example.lessons:id/continue_button"}), *IOS_ACTIONS[1:])
        card, frame = self.pair(android=True, original=actions, fresh=actions)
        self.assertResult("COMPARABLE", card, frame, source_digest=None)
        frame["build"]["appDigest"] = card["build"]["appDigest"]
        self.assertResult("BUILD_UNCHANGED", card, frame)
        frame["build"].pop("appDigest")
        self.assertResult("BUILD_UNAVAILABLE", card, frame)
        frame["build"].update(appDigest="b" * 64, runtime="Android 14")
        self.assertResult("ENV_CHANGED", card, frame)
        frame["build"]["runtime"] = "Android 15"
        frame["device"]["model"] = "Pixel_API_34"
        self.assertResult("TARGET_CHANGED", card, frame)
        frame["device"].update(model=card["device"]["model"], package="dev.example.other")
        frame["package"] = frame["device"]["package"]
        self.assertResult("TARGET_CHANGED", card, frame)

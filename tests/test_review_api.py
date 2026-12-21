"""Exercise review boundaries via the very same registry as CLI, Studio and MCP."""

import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apploop import review, review_capture
from apploop.core import Engine
from apploop.extension_api import Fault
from apploop.mcp import MCPServer
from apploop.profiles import ProfileEngine
from apploop.review_store import Store


SID = "a" * 32
TARGET = {"sessionId": SID, "allowPreview": True}
POINT = {"kind": "point", "points": [{"x": .5, "y": .4}]}
JPEG = b"\xff\xd8\xffexample"
PNG = b"\x89PNG\r\n\x1a\nexample"


class ReviewApiTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        root.joinpath("sample").mkdir()
        env = patch.dict(os.environ, APPLOOP_HOME=str(root / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.engine = Engine(root / "sample")
        self.store = Store(self.engine.root)
        self.raw = {"platform": "ios", "width": 400, "height": 800, "unit": "pt", "mimeType": "image/jpeg",
                    "data": base64.b64encode(JPEG).decode(), "capturedAt": 1000, "consistency": "sameTurn",
                    "truncated": False, "device": {"platform": "ios", "sessionId": SID}, "build": {},
                    "context": {"runtime": {"state": "unavailable"}}, "step": 0,
                    "nodes": [{"index": 0, "class": "UILabel", "bounds": [0, 0, 380, 330],
                               "identifier": "lesson", "label": "sensitive title"}]}

    def call(self, name, args, *, studio=False, profile="all"):
        if studio:
            return review.studio_call(self.engine, "review_" + name, args)
        return ProfileEngine(self.engine, profile).call("apploop_review_" + name, args)

    def create(self, submit=True, profile="all"):
        with patch("apploop.review_capture.dispatch", return_value={"frame": deepcopy(self.raw)}):
            frame = self.call("freeze", TARGET, studio=True)["frame"]
        self.assertEqual(frame["nodes"][0]["label"], "sensitive title")
        frozen, image = self.store.frame(frame["frameId"])
        self.assertNotIn("label", frozen["nodes"][0])
        self.assertEqual(image, JPEG)
        opts = {"frameId": frame["frameId"], "selection": POINT, "expected": " untrusted\nmultiline text ",
                "submit": submit, "requestId": "frame-" + frame["frameId"]}
        with patch("apploop.review_geometry.annotate", return_value=PNG) as annotate:
            receipt = self.call("create", opts, profile=profile)
            self.assertTrue(receipt.get("ok"), receipt)
            self.assertEqual(self.call("create", opts, profile=profile), receipt)
            annotate.assert_called_once_with(JPEG, POINT)
        self.assertNotIn("untrusted", str(receipt))
        return {"cardId": receipt["card"]["cardId"]}

    def test_draft_is_invisible_to_agent_and_discard_removes_evidence(self):
        card = self.create(False)
        self.assertEqual(self.call("show", card)["error"]["code"], "REVIEW_NOT_FOUND")
        self.assertEqual(self.call("list", {"state": "draft"})["cards"], [])
        self.assertNotIn("reviewInbox", self.engine.call("apploop_project_state", {}))
        self.assertEqual(len(self.call("list", {}, studio=True)["cards"]), 1)
        args = dict(card, revision=1, requestId="delete-1")
        self.assertFalse(self.call("discard", args).get("ok"))
        self.assertTrue(self.call("discard", args, studio=True)["discarded"])
        self.assertTrue(self.call("discard", args, studio=True)["discarded"])
        self.assertEqual(self.call("image", dict(card, allowPreview=True), studio=True)["error"]["code"],
                         "REVIEW_NOT_FOUND")
        self.assertNotIn(b"untrusted", (self.engine.root / "reviews" / "review.sqlite3").read_bytes())

    def test_publish_same_card_without_copying_pixels_or_labels_to_inbox(self):
        card = self.create(False)
        submit = dict(card, revision=1, requestId="send")
        self.assertEqual(self.call("submit", submit, studio=True)["card"]["state"], "pending")
        stale = self.call("submit", dict(submit, requestId="send2"), studio=True)
        self.assertEqual(stale["error"]["code"], "REVIEW_CONFLICT")
        self.assertEqual(stale, self.call("submit", dict(submit, requestId="send2"), studio=True))
        record = self.call("show", card)["card"]
        self.assertEqual(record["selection"]["coordinates"], {"x": 200, "y": 320, "unit": "pt"})
        self.assertEqual(record["selection"]["hit"]["identifier"], "lesson")
        self.assertNotIn("sensitive title", str(record))
        self.assertEqual(record["expected"], "untrusted\nmultiline text")
        state = ProfileEngine(self.engine, "core").call("apploop_project_state", {})
        self.assertEqual(state["reviewInbox"][0]["cardId"], card["cardId"])
        self.assertNotIn("untrusted", str(state))
        self.assertNotIn("reviewInbox", ProfileEngine(self.engine, "delivery").call("apploop_project_state", {}))
        self.assertEqual(self.call("image", dict(card, allowPreview=False))["error"]["code"], "PREVIEW_FORBIDDEN")
        self.assertEqual(self.call("image", dict(card, allowPreview=True))["data"], base64.b64encode(PNG).decode())

    def test_cross_profile_targets_and_frames_are_unavailable(self):
        with patch("apploop.review_capture.dispatch", return_value={"frame": deepcopy(self.raw)}) as dispatch:
            self.assertFalse(self.call("freeze", TARGET, profile="android")["ok"])
            self.assertFalse(self.call("freeze", TARGET, profile="core").get("ok"))
            dispatch.assert_not_called()
            frame = self.call("freeze", TARGET, profile="ios")["frame"]
        self.assertNotIn("sensitive title", str(frame))
        self.assertEqual(self.call("release", {"frameId": frame["frameId"]}, profile="android")["error"]["code"],
                         "FRAME_NOT_FOUND")
        self.assertTrue(self.call("release", {"frameId": frame["frameId"]}, profile="ios")["released"])
        card = self.create(profile="ios")
        self.assertEqual(self.call("list", {}, profile="android")["cards"], [])
        self.assertEqual(self.call("show", card, profile="android")["error"]["code"], "REVIEW_NOT_FOUND")
        self.assertNotIn("reviewInbox", ProfileEngine(self.engine, "android").call("apploop_project_state", {}))
        self.assertEqual(self.call("list", {}, profile="ios")["cards"][0]["cardId"], card["cardId"])

    def test_gesture_and_refusal_are_idempotent(self):
        args = {"sessionId": SID, "requestId": "tap1", "operation": "tapPoint", "x": .4, "y": .5}
        with patch("apploop.review_capture.dispatch", side_effect=[{"activated": True}, Fault("BLOCKED", "Busy.")]) as send:
            self.assertTrue(self.call("gesture", args)["activated"])
            self.assertTrue(self.call("gesture", args)["activated"])
            self.assertEqual(self.call("gesture", dict(args, x=.8))["error"]["code"], "REQUEST_CONFLICT")
            for _ in range(2):
                self.assertEqual(self.call("gesture", dict(args, requestId="tap2"))["error"]["code"], "BLOCKED")
                self.assertFalse(self.call("gesture", dict(args, x=float("nan")))["ok"])
            self.assertEqual(send.call_count, 2)
        for invalid in (dict(args, endX=.3), dict(args, operation="swipe")):
            with self.assertRaises(review_capture.SessionError):
                review_capture._coords(invalid)
        self.assertEqual(self.call("freeze", dict(TARGET, allowPreview=False))["error"]["code"], "PREVIEW_FORBIDDEN")

    def test_bounded_wait_returns_references_not_untrusted_reporter_text(self):
        self.create(False)
        self.assertFalse(self.call("wait", {"timeoutMs": 0}, profile="core")["matched"])
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.call, "wait", {"timeoutMs": 2000}, profile="ios")
            card = self.create()
            result = future.result(timeout=4)
        self.assertTrue(result["matched"])
        self.assertEqual(result["cards"][0]["cardId"], card["cardId"])
        self.assertNotIn("untrusted", str(result))
        self.assertFalse(self.call("wait", {"timeoutMs": 0}, profile="android")["matched"])
        self.assertFalse(self.call("wait", {"timeoutMs": 0}, profile="delivery").get("ok"))
        self.assertFalse(self.call("wait", {"timeoutMs": 30001})["ok"])
        self.assertFalse(self.call("wait", {"timeoutMs": 0}, studio=True)["ok"])
        self.assertTrue(self.call("claim", dict(card, revision=1, requestId="claim-1"), profile="ios")["ok"])
        self.assertFalse(self.call("wait", {"timeoutMs": 0})["matched"])

    def test_mcp_emits_one_image_separately(self):
        card = self.create()
        server = MCPServer(self.engine)
        with patch("apploop.review_capture.dispatch", return_value={"frame": deepcopy(self.raw)}):
            for name, params, raw in (("freeze", TARGET, JPEG), ("image", dict(card, allowPreview=True), PNG)):
                result = server._handle_tools_call(1, {"name": "apploop_review_" + name, "arguments": params})["result"]
                self.assertFalse(result["isError"])
                text, image = result["content"]
                self.assertEqual(base64.b64decode(image["data"]), raw)
                self.assertEqual(json.loads(text["text"]), result["structuredContent"])
                self.assertNotIn(image["data"], text["text"])
                self.assertNotIn("sensitive title", text["text"])

    def test_only_matching_project_can_correlate_a_registered_test_account(self):
        self.engine.root.mkdir(mode=0o700, parents=True)
        other = self.engine.root.parent / "other"
        other.mkdir(mode=0o700)
        info = {"freshness": "fresh", "seq": 1, "processInstance": SID, "snapshot": {
            "login": {"status": "signed-in", "alias": "qa-canary"},
            "storage": {"learned": 1, "email": "secret@example.test"}, "route": "home"}}
        def measure(folder):
            return review_capture.context(folder, info, info, {})["runtime"]
        sample = measure(self.engine.root)
        self.assertTrue(sample["aligned"])
        self.assertEqual(sample, measure(self.engine.root))
        self.assertNotEqual(sample["accountProof"], measure(other)["accountProof"])
        self.assertEqual(sample["storage"], {"learned": 1})
        self.assertNotIn("qa-canary", str(sample))
        self.assertFalse(review_capture.context(other, info, dict(info, seq=2), {})["runtime"]["aligned"])

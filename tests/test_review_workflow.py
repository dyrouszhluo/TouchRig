"""State transitions use project-owned evidence, while decisions remain in Studio."""

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from time import time_ns
import unittest
from unittest.mock import patch
from uuid import uuid4

from apploop import review, review_proof
from apploop.core import Engine
from apploop.extension_api import Fault
from apploop.profiles import ProfileEngine
from apploop.review_store import Store
from test_review_conditions import _capture

PNG = b"\x89PNG\r\n\x1a\nsynthetic"
VIEW = {"kind": "point", "points": [{"x": .5, "y": .5}]}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        project = self.root / "project"
        project.mkdir()
        settings = patch.dict(os.environ, APPLOOP_HOME=str(self.root / "home"))
        settings.start()
        self.addCleanup(settings.stop)
        self.engine = Engine(project)
        self.engine.root.mkdir(mode=0o700, parents=True)
        self.store = Store(self.engine.root)
        self.loc = ProfileEngine(self.engine, "android")
        self.now = time_ns() // 1_000_000 - 2000
        clock = patch("apploop.review_store._milliseconds", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        instant = patch("apploop.review_workflow.time")
        self.worker_clock = instant.start()
        self.worker_clock.time_ns.return_value = self.now * 1_000_000
        self.addCleanup(instant.stop)
        control = patch("apploop.review_geometry.annotate", return_value=PNG + b"marked")
        self.addCleanup(control.stop)
        control.start()

    def frame(self, *, fresh, action="press", route="summary"):
        events = () if not action else (("tapPoint", {"x": .5, "y": .5 if action == "press" else .7}),)
        epoch = self.now + (1000 if fresh else -1000)
        folder = self.root / uuid4().hex
        folder.mkdir(mode=0o700)
        with patch("test_review_conditions.BEFORE", epoch), patch("test_review_conditions.AFTER", epoch):
            item = _capture(folder, later=fresh, android=True, actions=events, route=route, started_at=epoch - 200)
        item["nodes"] = []
        return self.store.put_frame(item, PNG + bytes([fresh]))

    def create(self):
        fid = self.frame(fresh=False)
        result = self.loc.call("apploop_review_create", {"frameId": fid, "requestId": uuid4().hex,
                                                          "selection": VIEW, "expected": "Keep lesson", "submit": True})
        self.assertTrue(result["ok"], result)
        self.card_id = result["card"]["cardId"]

    def change(self, name, *, studio=False, revision=None, **values):
        opts = dict(cardId=self.card_id, revision=revision or self.card()["revision"],
                    requestId=uuid4().hex, **values)
        if studio:
            return review.studio_call(self.engine, "review_" + name, opts)
        return self.loc.call("apploop_review_" + name, opts)

    def card(self):
        return self.store.get(self.card_id)

    def verify(self, **opts):
        self.worker_clock.time_ns.return_value = (self.now + 1500) * 1_000_000
        value = self.change("verify", allowPreview=True, note="Same UI path", **opts)
        self.assertTrue(value["ok"], value)
        return value["card"]

    def test_human_only_confirmation_and_reopen_preserve_history(self):
        self.create()
        self.assertEqual(self.change("claim")["card"]["state"], "working")
        self.assertEqual(self.change("claim", revision=1)["error"]["code"], "REVIEW_CONFLICT")
        self.assertFalse(self.change("confirm", studio=True)["ok"])
        self.assertEqual(self.verify()["state"], "needsEvidence")
        self.assertEqual(self.verify(frameId=self.frame(fresh=True, action="other"))["reason"], "ACTIONS_CHANGED")
        self.assertEqual(self.verify(frameId=self.frame(fresh=True, route="detail"))["reason"], "ROUTE_CHANGED")
        good = self.frame(fresh=True)
        receipt = self.verify(frameId=good)
        self.assertEqual(receipt["state"], "recheck", receipt)
        self.assertFalse(self.change("confirm").get("ok"))
        self.assertFalse(self.change("reopen").get("ok"))
        confirmed = self.change("confirm", studio=True, note="Reviewed")
        self.assertEqual(confirmed["card"]["state"], "confirmed")
        self.assertEqual(self.change("reopen", studio=True, note="Retry")["card"]["state"], "pending")
        card = self.card()
        self.assertEqual(len(card["attempts"]), 4)
        self.assertEqual([r["event"] for r in card["history"]][-3:], ["verified", "confirmed", "reopened"])
        historical = card["attempts"][-1]["imageVariant"]
        self.assertEqual(self.store.image(self.card_id, historical)[1], PNG + b"\x01")
        self.assertEqual(self.store.image(self.card_id, "original")[1], PNG + b"\x00")
        self.assertIsNone(card["verification"])
        self.assertTrue(self.change("claim")["ok"])
        self.assertFalse(self.change("confirm", studio=True)["ok"])
        self.assertNotIn("base64", json.dumps(card))
        with self.assertRaises(Fault) as gone:
            self.store.frame(good)
        self.assertEqual(gone.exception.code, "FRAME_NOT_FOUND")

    def test_missing_or_modified_evidence_cannot_be_confirmed(self):
        self.create()
        self.change("claim")
        self.assertEqual(self.verify(frameId=self.frame(fresh=True))["state"], "recheck")
        with patch.object(Store, "image", return_value=("image/png", PNG + b"other")):
            receipt = self.change("confirm", studio=True)
        self.assertEqual(receipt["card"]["state"], "needsEvidence")
        self.assertEqual(receipt["card"]["reason"], "INVALID_ARTIFACT")
        self.assertFalse(self.card()["verification"]["eligible"])
        self.assertFalse(self.change("confirm", studio=True)["ok"])

    def test_scenario_cannot_be_bypassed_with_a_manual_frame(self):
        self.create()
        self.store.update(self.card_id, 1, {"scenario": {"name": "original"}})
        self.change("claim")
        result = self.verify(frameId=self.frame(fresh=True))
        self.assertEqual(result["reason"], "BASELINE_REQUIRED")
        self.assertEqual(self.change("baseline", scenario="unrelated", runId="a" * 32)["card"]["reason"],
                         "SCENARIO_CHANGED")
        self.assertEqual(self.card()["scenario"]["name"], "original")
        self.assertEqual(self.card()["state"], "needsEvidence")

    def test_identity_must_be_measured_at_every_restart(self):
        out = {"status": "signed-out"}
        sample = {"version": 1, "before": out, "after": out, "restarts": [{"identity": out, "step": 2}]}
        report = {"testIdentity": sample, "assertions": [{}] * 3}
        actions = ["tap", "coldRestart"]
        self.assertEqual(review_proof._identities(report, actions), sample)
        for field, value in (("after", {"status": "signed-in"}), ("before", {"status": "unknown"}),
                             ("restarts", []), ("restarts", [{"identity": out, "step": 1}])):
            invalid = deepcopy(report)
            invalid["testIdentity"][field] = value
            with self.assertRaises(review_proof._Ineligible):
                review_proof._identities(invalid, actions)

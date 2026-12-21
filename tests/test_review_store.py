"""Offline tests for private review evidence and project-local request receipts."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from apploop.extension_api import Fault
from apploop.review_store import Store


PNG = b"\x89PNG\r\n\x1a\noriginal"
MARKED = b"\x89PNG\r\n\x1a\nmarked"
NEXT_PNG = b"\x89PNG\r\n\x1a\nverification"
JPEG = b"\xff\xd8\xfforiginal"
FINGERPRINT = "f" * 64


class ReviewStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "app-state" / "project"
        self.folder = self.home / "reviews"
        self.database = self.folder / "review.sqlite3"
        self.store = Store(self.home)

    def assertFault(self, code, callback, *args, **kwargs):
        with self.assertRaises(Fault) as error:
            callback(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def freeze(self, image=PNG):
        frame = {
            "platform": "ios", "mimeType": "image/png" if image == PNG else "image/jpeg",
            "width": 400, "height": 800, "unit": "pt", "capturedAt": 100, "truncated": False,
            "consistency": "sameTurn", "nodes": [{"index": 1, "bounds": [0, 1, 2, 3]}],
            "device": {"platform": "ios", "sessionId": "s1", "bundleId": "dev.test"},
            "build": {"name": "Debug"}, "context": {"route": "home"},
        }
        return self.store.put_frame(frame, image), frame

    def record(self, frame_id, frame, state="draft"):
        return {
            "state": state, "history": [], "expected": "The button is visible.",
            "selection": {"kind": "point", "points": [{"x": 0.05, "y": 0.25}]},
            "frame": {"frameId": frame_id, **{key: frame[key] for key in (
                "mimeType", "width", "height", "unit", "capturedAt", "truncated", "consistency"
            )}},
            **{key: frame[key] for key in ("device", "build", "context")},
        }

    def create(self, state="draft"):
        frame_id, frame = self.freeze()
        return self.store.create(frame_id, self.record(frame_id, frame, state), MARKED)

    def test_reads_and_absent_release_do_not_create_state(self):
        missing = "0" * 32
        self.assertEqual(self.store.cards(), [])
        self.assertFault("FRAME_NOT_FOUND", self.store.frame, missing)
        self.assertFault("REVIEW_NOT_FOUND", self.store.get, missing)
        self.assertFault("REVIEW_NOT_FOUND", self.store.image, missing)
        self.store.release(missing)
        self.assertFalse(self.home.parent.exists())

    def test_card_freezes_its_link_and_images_in_project(self):
        frame_id, frame = self.freeze(JPEG)
        self.assertRegex(frame_id, "^[a-f0-9]{32}$")
        self.assertEqual(self.store.frame(frame_id), (frame, JPEG))
        record = self.record(frame_id, frame, "pending")
        wrong = {**record, "device": {**record["device"], "sessionId": "different"}}
        self.assertFault("INVALID_ARGUMENTS", self.store.create, frame_id, wrong, MARKED)
        record["frame"]["frameId"] = "0" * 32
        self.assertFault("INVALID_ARGUMENTS", self.store.create, frame_id, record, MARKED)
        record["frame"]["frameId"] = frame_id
        card = self.store.create(frame_id, record, MARKED)
        card_id = card["cardId"]
        self.assertEqual(card["ref"], "touchrig://review/" + card_id)
        self.assertEqual(card["revision"], 1)
        self.assertEqual(card["createdAt"], card["updatedAt"])
        self.assertEqual(card["originalDigest"], sha256(JPEG).hexdigest())
        self.assertEqual(card["markedDigest"], sha256(MARKED).hexdigest())
        self.assertEqual(self.store.image(card_id), ("image/png", MARKED))
        self.assertEqual(self.store.image(card_id, "original"), ("image/jpeg", JPEG))
        self.assertFault("FRAME_NOT_FOUND", self.store.frame, frame_id)
        self.assertFault("FRAME_NOT_FOUND", self.store.create, frame_id, record, MARKED)
        self.assertFault("REVIEW_CONFLICT", self.store.discard, card_id, 1)
        self.assertFault("INVALID_ARGUMENTS", self.store.update, card_id, 1, {"frame": {}})
        self.assertFault("REVIEW_CONFLICT", self.store.update, card_id, 1, {"state": "draft"})

        other = Store(self.home.with_name("other"))
        self.assertFault("REVIEW_NOT_FOUND", other.get, card_id)
        self.assertFault("REVIEW_NOT_FOUND", other.image, card_id)
        self.assertEqual(other.cards(), [])
        self.assertFalse(other.home.exists())

        self.assertEqual(Store(self.home).get(card_id), card)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.database.stat().st_mode), 0o600)
        self.assertEqual(list(self.folder.iterdir()), [self.database])
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))

    def test_frames_expire_release_and_are_evicted_by_insertion(self):
        with patch("apploop.review_store._milliseconds", return_value=1_000):
            first, _ = self.freeze()
            frames = [self.freeze()[0] for _ in range(16)]
            self.assertFault("FRAME_NOT_FOUND", self.store.frame, first)
            self.store.release(frames[0])
            self.store.release(frames[0])
            self.assertFault("FRAME_NOT_FOUND", self.store.frame, frames[0])
            self.assertEqual(self.store.frame(frames[-1])[1], PNG)
        with patch("apploop.review_store._milliseconds", return_value=901_000):
            self.assertFault("FRAME_NOT_FOUND", self.store.frame, frames[-1])
            self.freeze()
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM frames").fetchone(), (1,))

    def test_card_paging_updates_and_draft_discard(self):
        first, second, third = self.create("pending"), self.create(), self.create("pending")
        self.assertEqual([value["number"] for value in (first, second, third)], [1, 2, 3])
        self.assertEqual(self.store.cards(limit=2), [third, second])
        self.assertEqual(self.store.cards(("pending",), before=third["number"]), [first])
        saved = self.store.update(second["cardId"], 1, {"expected": "An updated expectation."})
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["createdAt"], second["createdAt"])
        self.assertFault("REVIEW_CONFLICT", self.store.discard, second["cardId"], 1)
        self.store.discard(second["cardId"], 2)
        self.assertFault("REVIEW_NOT_FOUND", self.store.get, second["cardId"])
        self.assertFault("REVIEW_NOT_FOUND", self.store.image, second["cardId"])
        self.assertEqual(self.create()["number"], 4)
        self.assertEqual(self.store.cards(["pending"]), [third, first])

    def test_two_writers_cannot_both_update_same_revision(self):
        card = self.create()
        barrier = threading.Barrier(2)

        def write(reason):
            barrier.wait(timeout=2)
            try:
                return Store(self.home).update(card["cardId"], 1, {"reason": reason})
            except Fault as error:
                return error.code

        with ThreadPoolExecutor(2) as executor:
            one, two = executor.map(write, ("a", "b"))
        self.assertIn("REVIEW_CONFLICT", (one, two))
        updated = two if one == "REVIEW_CONFLICT" else one
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(self.store.get(card["cardId"]), updated)

    def test_concurrent_first_writes_and_reads_share_one_database(self):
        barrier = threading.Barrier(8)

        def freeze(_):
            barrier.wait(timeout=2)
            self.store.cards()
            return self.freeze()[0]

        with ThreadPoolExecutor(8) as executor:
            frames = list(executor.map(freeze, range(8)))
        self.assertEqual(len(set(frames)), 8)
        for frame in frames:
            self.assertEqual(self.store.frame(frame)[1], PNG)

    def test_verification_images_are_bound_to_revision(self):
        card = self.create("pending")
        card_id = card["cardId"]
        first = self.store.update(card_id, 1, {"verification": {"kind": "human"}}, evidence=NEXT_PNG)
        second = self.store.update(card_id, 2, {"verification": {"kind": "human"}}, evidence=MARKED)
        self.assertEqual(first["verification"]["imageDigest"], sha256(NEXT_PNG).hexdigest())
        self.assertEqual(first["verification"]["imageVariant"], "verification-2")
        self.assertEqual(second["verification"]["imageVariant"], "verification-3")
        self.assertEqual(self.store.image(card_id, "verification-2"), ("image/png", NEXT_PNG))
        self.assertEqual(self.store.image(card_id, "verification-3"), ("image/png", MARKED))
        self.assertEqual(self.store.image(card_id, "original"), ("image/png", PNG))
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE images SET image=? WHERE card=? AND variant=?", (MARKED, card_id, "verification-2"))
        self.assertFault("REVIEW_UNAVAILABLE", self.store.image, card_id, "verification-2")

    def test_once_replays_create_and_discard_receipts(self):
        frame_id, frame = self.freeze()

        def submit():
            card = self.store.create(frame_id, self.record(frame_id, frame), MARKED)
            return {"cardId": card["cardId"], "revision": card["revision"]}

        receipt = self.store.once("submit-1", FINGERPRINT, submit)
        reopened = Store(self.home)
        unexpected = lambda: self.fail("A completed request was executed again")
        self.assertEqual(reopened.once("submit-1", FINGERPRINT, unexpected), receipt)
        self.assertFault("REQUEST_CONFLICT", reopened.once, "submit-1", "a" * 64, unexpected)

        def discard():
            reopened.discard(receipt["cardId"], 1)
            return {"discarded": True}

        self.assertEqual(reopened.once("discard-1", FINGERPRINT, discard), {"discarded": True})
        self.assertEqual(self.store.once("discard-1", FINGERPRINT, unexpected), {"discarded": True})
        self.assertFault("REVIEW_NOT_FOUND", self.store.get, receipt["cardId"])

    def test_once_claim_survives_crash_and_prevents_reexecution(self):
        command = """from apploop.review_store import Store
from pathlib import Path
import os
import sys
Store(Path(sys.argv[1])).once("crashed", "f" * 64, lambda: os._exit(19))
"""
        result = subprocess.run([sys.executable, "-c", command, str(self.home)], timeout=10)
        self.assertEqual(result.returncode, 19)
        unexpected = lambda: self.fail("An interrupted request was executed again")
        self.assertFault("REQUEST_IN_PROGRESS", self.store.once, "crashed", FINGERPRINT, unexpected)
        self.assertFault("REQUEST_CONFLICT", self.store.once, "crashed", "a" * 64, unexpected)

    def test_once_pending_callback_does_not_hold_database_lock(self):
        active = threading.Event()
        finish = threading.Event()

        def callback():
            active.set()
            self.assertTrue(finish.wait(5))
            return {"ok": True}

        with ThreadPoolExecutor(1) as executor:
            pending = executor.submit(self.store.once, "hold-1", FINGERPRINT, callback)
            try:
                self.assertTrue(active.wait(2))
                self.assertFault("REQUEST_IN_PROGRESS", self.store.once, "hold-1", FINGERPRINT, callback)
                self.assertEqual(self.store.once("other-1", FINGERPRINT, lambda: {"ok": True}), {"ok": True})
            finally:
                finish.set()
            self.assertEqual(pending.result(5), {"ok": True})

    def test_path_traversal_and_unsafe_files_are_rejected(self):
        bad = self.root / "link"
        bad.symlink_to(self.root)
        self.assertFault("REVIEW_UNAVAILABLE", Store(bad / "project").put_frame, {}, PNG)
        traversal = Store(self.root / "nominal" / ".." / "project")
        self.assertFault("REVIEW_UNAVAILABLE", traversal.cards)
        self.assertFault("FRAME_NOT_FOUND", self.store.frame, "../../private")
        self.assertFault("REVIEW_NOT_FOUND", self.store.get, "../../private")

        self.home.mkdir(parents=True, mode=0o700)
        foreign = self.root / "foreign"
        foreign.mkdir(mode=0o700)
        self.folder.symlink_to(foreign)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.cards)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.put_frame, {}, PNG)
        self.assertEqual(list(foreign.iterdir()), [])
        self.folder.unlink()
        self.folder.mkdir(mode=0o700)
        external = self.root / "other.sqlite3"
        external.touch(mode=0o600)

        self.database.symlink_to(external)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.put_frame, {}, PNG)
        self.database.unlink()
        os.link(external, self.database)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.cards)
        self.database.unlink()
        self.assertEqual(external.stat().st_size, 0)

        self.freeze()
        journal = self.database.with_name(self.database.name + "-journal")
        journal.symlink_to(external)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.put_frame, {}, PNG)
        self.assertEqual(external.stat().st_size, 0)
        journal.unlink()

        self.database.chmod(0o644)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.cards)
        self.database.chmod(0o600)
        self.folder.chmod(0o755)
        self.assertFault("REVIEW_UNAVAILABLE", self.store.cards)

    def test_bounds_reject_bad_inputs_before_persistence(self):
        self.assertFault("INVALID_ARGUMENTS", self.store.put_frame, {"dataBase64": "fake"}, PNG)
        self.assertFault("INVALID_ARGUMENTS", self.store.put_frame, {"value": "x" * (1 << 20)}, PNG)
        self.assertFault("INVALID_ARGUMENTS", self.store.put_frame, {"value": float("nan")}, PNG)
        self.assertFault("INVALID_ARGUMENTS", self.store.put_frame, {}, PNG + b"x" * (8 << 20))
        self.assertFault("INVALID_ARGUMENTS", self.store.put_frame, {}, b"<svg />")
        self.assertFault("INVALID_ARGUMENTS", self.store.put_frame, {"mimeType": "image/jpeg"}, PNG)
        self.assertFalse(self.home.parent.exists())

        frame_id, frame = self.freeze()
        card = self.record(frame_id, frame)
        self.assertFault("INVALID_ARGUMENTS", self.store.create, frame_id, card, JPEG)
        self.assertFault("INVALID_ARGUMENTS", self.store.create, frame_id, card, MARKED + b"x" * (16 << 20))
        self.assertFault("INVALID_ARGUMENTS", self.store.cards, limit=101)
        self.assertFault("INVALID_ARGUMENTS", self.store.once, "oversized", FINGERPRINT,
                         lambda: {"value": "x" * (1 << 20)})
        self.assertFault("REQUEST_IN_PROGRESS", self.store.once, "oversized", FINGERPRINT,
                         lambda: {"ok": True})


if __name__ == "__main__":
    unittest.main()

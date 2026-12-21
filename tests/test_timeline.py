from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

from apploop import timeline
from apploop.session_protocol import SessionError


PROCESS = "1" * 32
NEXT_PROCESS = "2" * 32


def snapshot(*, route="home", learned=0, hits=0, logs=()):
    return {"route": route, "login": {"status": "signed-in", "alias": "test-account"},
            "storage": {"learned": learned}, "network": {"lessons": {
                "hits": hits, "misses": 0, "outcome": "success"}},
            "logs": list(logs), "actions": ["complete-lesson"]}


def log(sequence, event="lesson.finished", **fields):
    return {"sequence": sequence, "event": event, "level": "info", "fields": fields}


class TimelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "timeline"
        self.record = self.open_timeline()

    def open_timeline(self):
        record = timeline.Timeline(self.directory)
        self.addCleanup(record.close)
        return record

    def events(self, **params):
        return self.record.query("list", params)["events"]

    def test_composes_action_evidence_without_claiming_causation_or_persistence(self):
        self.record.observe(1, PROCESS, snapshot())
        action = self.record.begin("tap", {"target": "lesson.complete"})
        self.record.observe(2, PROCESS, snapshot(route="results", learned=1, hits=1, logs=[
            log(1, message="private user message"),
            {**log(2, "storage.save.succeeded"), "traceId": action},
        ]))
        self.record.event("debugger.stopped", {"reason": "breakpoint", "stopId": 7, "actionId": action})
        self.record.finish(action, ok=True)
        evidence = self.record.query("explain", {"actionId": action})
        self.assertEqual(evidence["action"]["args"], {"target": "lesson.complete"})
        self.assertTrue(evidence["action"]["result"]["ok"])
        self.assertEqual(evidence["missing"], ["login", "readback"])
        self.assertFalse(evidence["gap"])
        evidence = evidence["evidence"]
        self.assertEqual([item["association"] for item in evidence], ["inferred", "inferred", "explicit", "explicit"])
        delta = evidence[0]["event"]["changes"]
        self.assertEqual(delta["route"]["id"], {"before": "home", "after": "results"})
        self.assertEqual(delta["storage"]["learned"], {"before": 0, "after": 1})
        self.assertEqual(delta["network"]["lessons"]["after"]["hits"], 1)
        self.assertEqual(evidence[-1]["event"]["stopId"], 7)
        self.assertNotIn("test-account", json.dumps(self.events()))

    def test_checkpoint_deduplicates_logs_and_marks_reconnect_and_process_change(self):
        try:
            self.record.observe(1, PROCESS, snapshot(logs=[log(0), log(1)]))
            self.record.observe(2, PROCESS, snapshot(learned=1, logs=[log(0), log(1)]))
            self.record.close()
            self.record = self.open_timeline()
            self.record.observe(2, PROCESS, snapshot(learned=99))
            self.record.observe(3, PROCESS, snapshot(learned=2, logs=[log(1), log(2)]), gap=True)
            self.record.observe(1, NEXT_PROCESS, snapshot(learned=0, logs=[log(1)]))
            self.record.observe(4, PROCESS, snapshot(learned=99))
            self.assertEqual([(row["processInstance"], row["logSeq"]) for row in self.events() if
                              row["kind"] == "runtime.log"], [(PROCESS, 0), (PROCESS, 1), (PROCESS, 2),
                                                              (NEXT_PROCESS, 1)])
            self.assertEqual(next(row for row in self.events() if row["kind"] == "runtime.gap")["reason"],
                             "reconnect")
            self.assertEqual(next(row for row in self.events()
                                  if row["kind"] == "runtime.process-changed")["previousProcessInstance"], PROCESS)
            self.assertNotIn("99", json.dumps([row.get("state") for row in self.events()]))
        finally:
            self.record.close()

    def test_runtime_gap_ranges_and_typed_replacements(self):
        self.record.observe(1, PROCESS, snapshot(learned=True))
        action = self.record.begin("tap", {})
        self.record.observe(2, PROCESS, snapshot(learned=1))
        self.record.observe(5, PROCESS, snapshot(learned=2, logs=[log(4)]))
        self.record.finish(action, ok=True)
        events = self.events()
        change = next(row for row in events if row["kind"] == "runtime.changed")
        self.assertIs(change["changes"]["storage"]["learned"]["before"], True)
        self.assertIs(type(change["changes"]["storage"]["learned"]["after"]), int)
        gap = next(row for row in events if row["kind"] == "runtime.gap")
        log_gap = next(row for row in events if row["kind"] == "runtime.log-gap")
        self.assertEqual((gap["fromSeq"], gap["throughSeq"]), (3, 4))
        self.assertEqual((log_gap["fromLogSeq"], log_gap["throughLogSeq"]), (1, 3))
        self.assertTrue(self.record.query("explain", {"actionId": action})["gap"])

    def test_strips_free_text_payloads_credentials_and_unknown_error_codes(self):
        args = {"operation": "mock", "params": {"endpoint": "lessons", "outcome": "http-500",
                                                "body": "private-data"},
                "requestId": "private-request-id"}
        action = self.record.begin("runtime", args)
        self.record.observe(1, PROCESS, {
            **snapshot(logs=[log(1, message="private-data", traceId="trace-" + "a" * 32)]),
            "route": "https://private.example/lesson",
            "storage": {"key": 321, "learned": 1, "freeText": "private-data", "apiKey": 1234},
            "accessToken": "private-data",
        })
        self.record.event("debugger.stopped", {"reason": "private-data", "stopId": "private-data",
                                               "message": "private-data"})
        self.record.finish(action, ok=False, code="PRIVATE_DATA_EXAMPLE")
        self.record.close()
        payload = (self.directory / timeline.CHECKPOINT).read_text()
        for secret in ("private-data", "test-account", "apiKey", "private-request-id",
                       "PRIVATE_DATA_EXAMPLE", "https://private.example", "authorization", "freeText"):
            self.assertNotIn(secret, payload)
        self.assertEqual(self.events()[0]["args"], {"operation": "mock", "endpoint": "lessons", "outcome": "http-500"})
        self.assertEqual(self.record.query("incident")["incident"]["reason"], "UNKNOWN")

    def test_freezes_previous_thirty_seconds_even_after_rolling_eviction(self):
        with patch.object(timeline, "_HISTORY_LIMIT", 5), patch.object(timeline, "_now") as now:
            now.return_value = 1000
            self.record.event("lifecycle", {"state": "starting"})
            now.return_value = 31000
            action = self.record.begin("tap", {"resourceId": "dev.test:id/continue_button"})
            now.return_value = 32000
            self.record.event("lifecycle", {"state": "exited", "code": "APP_EXITED"})
            self.record.freeze("APP_EXITED")
            initial = self.record.query("incident")["incident"]
            now.return_value = 55000
            self.record.freeze("APP_CRASHED")
            for _ in range(15):
                self.record.event("lifecycle", {"state": "stopped"})
            now.return_value = 56000
            self.record.close()
            incident = timeline.read(self.directory, "incident")["incident"]
            self.assertEqual(incident["reason"], "APP_CRASHED")
            self.assertEqual(incident["confirmedAt"], 55000)
            self.assertEqual(incident["ts"], 32000)
            self.assertEqual(incident["events"], initial["events"])
            self.assertEqual(incident["events"][0]["actionId"], action)
            self.assertFalse(incident["gap"])
            page = timeline.read(self.directory, "list", {"limit": 2})
            self.assertTrue(page["gap"])
            self.assertTrue(page["hasMore"])
            next_page = timeline.read(self.directory, "list", {"after": page["nextCursor"], "limit": 2})
            self.assertFalse(next_page["cursorGap"])
            self.assertEqual(next_page["events"][0]["cursor"], page["nextCursor"] + 1)

    def test_concurrent_actions_and_private_checkpoint_retry(self):
        blocked = Event()
        entered = Event()
        original = timeline._write

        def write(directory, data):
            entered.set()
            if not blocked.wait(2):
                raise OSError("drive unavailable")
            original(directory, data)

        with patch.object(timeline, "_write", side_effect=write), patch.object(timeline, "_FLUSH_SECONDS", 0.01):
            self.record.event("lifecycle", {"state": "starting"})
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.record.query("list")["persistence"], "pending")
            self.assertEqual(timeline.read(self.directory, "list")["persistence"], "missing")
            with ThreadPoolExecutor(max_workers=8) as pool:
                actions = list(pool.map(lambda n: self.record.begin("tap", {"target": f"lesson-{n}"}), range(20)))
                list(pool.map(lambda aid: self.record.finish(aid, ok=True), reversed(actions)))
            blocked.set()
            self.record.close()
        self.assertEqual(len(actions), len(set(actions)))
        self.assertEqual(len(timeline.read(self.directory, "list")["events"]), 41)
        self.assertEqual(os.stat(self.directory).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.directory / timeline.CHECKPOINT).st_mode & 0o777, 0o600)

    def test_failed_checkpoint_keeps_evidence_readable_and_retries(self):
        damaged = Event()
        write = timeline._write

        def fail_once(directory, data):
            if not damaged.is_set():
                damaged.set()
                raise OSError
            write(directory, data)

        self.record.close()
        with patch.object(timeline, "_write", side_effect=fail_once), patch.object(timeline, "_FLUSH_SECONDS", 0.05):
            self.record = self.open_timeline()
            action = self.record.begin("tap", {})
            self.assertTrue(damaged.wait(2))
            self.assertEqual(self.record.query("explain", {"actionId": action})["action"]["action"], "tap")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and timeline.read(self.directory, "list")["persistence"] != "ready":
                time.sleep(0.005)
            self.assertEqual(timeline.read(self.directory, "list")["persistence"], "ready")
            self.record.close()

    def test_bounds_responses_and_rejects_invalid_queries(self):
        with patch.object(timeline, "_PAGE_BYTES", 650):
            for count in range(20):
                self.record.begin("tap", {"target": f"lesson-{count}"})
            page = self.record.query("list", {"limit": 200})
            self.assertTrue(page["hasMore"])
            self.assertGreater(len(page["events"]), 0)
            self.assertLess(len(json.dumps(page)), 1000)
        for operation, args in (("explain", {}), ("list", {"limit": True}), ("incident", {"after": -1}),
                                ("list", {"limit": 201}), ("unexpected", {})):
            with self.subTest(operation=operation, args=args), self.assertRaises(SessionError):
                self.record.query(operation, args)

    def test_read_only_missing_and_corrupt_file(self):
        self.assertEqual(timeline.read(self.directory, "list")["persistence"], "missing")
        self.assertFalse(self.directory.exists())
        self.record.close()
        self.directory.mkdir(mode=0o700)
        path = self.directory / timeline.CHECKPOINT
        path.write_bytes(b'{"partial":')
        path.chmod(0o600)
        self.assertEqual(timeline.read(self.directory, "list")["persistence"], "unavailable")
        self.assertTrue(timeline.read(self.directory, "list")["gap"])
        self.assertEqual(path.read_bytes(), b'{"partial":')


if __name__ == "__main__":
    unittest.main()

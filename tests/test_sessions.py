"""Detached session API coverage without a simulator or capture devices."""

import base64
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from apploop import sessions
from apploop.device import DeviceError
from apploop.session_worker import Worker


class SessionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "first"
        self.other = root / "second"
        self.home = root / "state"
        for project in (self.project, self.other):
            project.mkdir()
        env = patch.dict(os.environ, APPLOOP_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.fds = {}
        spawn = patch("apploop.sessions._spawn", side_effect=self.fake_spawn)
        spawn.start()
        self.addCleanup(self.close_workers)
        self.addCleanup(spawn.stop)

    def fake_spawn(self, _store, _directory, public, worker, slot):
        self.fds[public["id"]] = (os.dup(worker), os.dup(slot))

    def close_worker(self, session_id):
        for fd in self.fds.pop(session_id):
            os.close(fd)

    def close_workers(self):
        for session_id in list(self.fds):
            self.close_worker(session_id)

    def start(self, request="first", **params):
        return sessions.call(self.project, "start", {"requestId": request, "demo": True, **params})

    def test_launch_receives_independent_media_and_runtime_connections(self):
        worker = Worker(sessions.Store(self.project), self.start()["session"]["id"])
        bundle = "dev.apploop.fixture"
        app = self.project / "Fixture.app"
        documents = self.project / "Documents"
        documents.mkdir()
        with ExitStack() as mocks, ExitStack() as session:
            device = mocks.enter_context(patch("apploop.device.Device")).return_value
            device.udid = "fixture-simulator"
            device.install.return_value = documents
            device.launch.side_effect = InterruptedError("launch captured")
            mocks.enter_context(patch.object(worker, "app", return_value=(app, bundle)))
            mocks.enter_context(patch.object(worker, "providers", return_value=[]))
            mocks.enter_context(patch.object(worker, "final_telemetry"))
            mocks.enter_context(patch("apploop.live.prepare", return_value=self.project / "media-host"))
            mocks.enter_context(patch("apploop.provenance.tree_digest"))
            mocks.enter_context(patch("apploop.provenance.measure", return_value={}))
            mocks.enter_context(patch("apploop.runtime_bridge.prepare"))

            with self.assertRaisesRegex(InterruptedError, "launch captured"):
                worker.run(session)

            environment = device.launch.call_args.args[1]
            self.assertEqual(environment["APPLOOP_STREAM_PORT"], str(worker.stream.port))
            self.assertEqual(environment["APPLOOP_STREAM_KEY"], worker.stream.key)
            self.assertNotEqual(environment["APPLOOP_MEDIA_PORT"], environment["APPLOOP_STREAM_PORT"])
            self.assertNotEqual(environment["APPLOOP_MEDIA_TOKEN"], environment["APPLOOP_STREAM_KEY"])
            self.assertEqual({key: environment[key] for key in worker.relay.env}, worker.relay.env)
            self.assertEqual(environment["APPLOOP_CAMERA"], "1")
            self.assertEqual(environment["APPLOOP_AUDIO"], "1")
            self.assertNotIn("APPLOOP_STREAM_TOKEN", environment)

    def test_capacity_idempotency_scope_and_recovery(self):
        first = self.start()["session"]
        second = self.start(request="second", model="ipad")["session"]
        self.assertEqual(second["model"], "ipad")
        self.assertEqual(self.start()["session"]["id"], first["id"])
        self.assertEqual(self.start(model="ipad")["error"]["code"], "REQUEST_CONFLICT")
        status = {"sessionId": first["id"]}
        self.assertEqual(sessions.call(self.other, "status", status)["exitCode"], 2)
        self.assertEqual(sessions.call(self.other, "start", {"requestId": "first", "demo": True})["exitCode"], 3)
        self.close_worker(first["id"])
        other = sessions.call(self.other, "start", {"requestId": "first", "demo": True})
        self.assertTrue(other["ok"])
        state = sessions.call(self.project, "status", status)["session"]
        self.assertEqual((state["state"], state["cleanup"]), ("error", "complete"))
        events = sessions.call(self.project, "events", {**status, "after": 1})["events"]
        self.assertEqual([entry["kind"] for entry in events], ["error"])

    def test_validation_and_preview_denial(self):
        for options in ({"camera": "device"}, {"ttl": True}, {"extra": "x"}, {"path": "../one.xcodeproj"}):
            with self.subTest(options=options):
                self.assertIn(self.start(**options)["exitCode"], (2, 3))
        session_id = self.start()["session"]["id"]
        with self.assertRaises(RuntimeError):
            sessions.preview(self.project, session_id)
        with self.assertRaises(ValueError):
            sessions.preview(self.other, session_id)
        with self.assertRaises(ValueError):
            sessions.preview(self.project, "../escape")

    def test_preview_call_requires_both_permissions_and_project_scope(self):
        enabled = self.start(allowPreview=True)["session"]["id"]
        disabled = self.start(request="second")["session"]["id"]
        store = sessions.Store(self.project)
        for session_id in (enabled, disabled):
            directory, record = store.load(session_id)
            record["session"]["state"] = "running"
            sessions.save(directory, record)

        args = {"sessionId": enabled, "allowPreview": True}
        frame = b"\xff\xd8fake\xff\xd9"
        before = set(store.root.rglob("*"))
        with patch.object(sessions, "_contact", return_value=frame) as contact:
            for denied in ({"sessionId": enabled}, {**args, "allowPreview": False},
                           {**args, "allowPreview": 1}, {**args, "allowPreview": "true"},
                           {**args, "sessionId": disabled}):
                result = sessions.call(self.project, "preview", denied)
                self.assertIn(result["error"]["code"], ("INVALID_ARGUMENTS", "PREVIEW_FORBIDDEN"))
                self.assertNotIn("data", result)
            self.assertEqual(sessions.call(self.other, "preview", args)["error"]["code"], "SESSION_NOT_FOUND")
            contact.assert_not_called()
            result = sessions.call(self.project, "preview", args)
            contact.assert_called_once_with(store.root / enabled, "preview", {"sessionId": enabled})
            self.assertEqual(result["mimeType"], "image/jpeg")
            self.assertEqual(base64.b64decode(result["data"]), frame)
        self.assertEqual(set(store.root.rglob("*")), before)

    def test_stop_and_expiry(self):
        session_id = self.start()["session"]["id"]
        args = {"sessionId": session_id}
        first = sessions.call(self.project, "stop", args)
        self.assertEqual(first, sessions.call(self.project, "stop", args))
        self.assertEqual(first["session"]["state"], "stopping")
        store = sessions.Store(self.project)
        worker = Worker(store, session_id)
        self.assertTrue(worker.cancelled())
        directory, record = store.load(session_id)
        record["session"].update(state="running", expiresAt=time.time() - 1)
        sessions.save(directory, record)
        self.assertTrue(worker.cancelled())

    def test_snapshot_validates_pair_and_exposes_only_checked_measurements(self):
        sid = self.start()["session"]["id"]
        store = sessions.Store(self.project)
        directory, record = store.load(sid)
        record["session"]["state"] = "running"
        sessions.save(directory, record)
        worker = Worker(store, sid)
        args = {"sessionId": sid, "check": "notTruncated", "target": "title"}
        for bad in ({"target": "title"}, {"check": "hittable"}, {"target": "title", "check": "tap"}):
            result = sessions.call(self.project, "snapshot", {"sessionId": sid, **bad})
            self.assertEqual(result["exitCode"], 2)
        worker.bridge = Mock(return_value={
            "ready": True, "visible": ["private"], "check": {
                "reason": "text_overflows", "availableWidth": 154, "requiredWidth": 213,
                "status": "passed", "text": "private",
            }})
        reply = worker.handle("snapshot", args)
        worker.bridge.assert_called_once_with("ui", "notTruncated", {"target": "title"})
        self.assertEqual(reply["receipt"]["check"], {
            "status": "failed", "reason": "text_overflows", "availableWidth": 154, "requiredWidth": 213,
        })
        self.assertNotIn("private", str(reply["receipt"]))
        worker.bridge.return_value["check"]["requiredWidth"] = 1
        self.assertEqual(worker.handle("snapshot", args)["error"]["code"], "UI_UNAVAILABLE")
        worker.bridge.return_value = {"ready": True, "check": {"reason": "hittable", "raw": "private"}}
        self.assertEqual(worker.handle("snapshot", {**args, "check": "hittable"})["receipt"]["check"],
                         {"status": "passed", "reason": "hittable"})

    def test_preview_waits_for_pending_lab_ink_only_once_and_is_bounded(self):
        worker = Worker(sessions.Store(self.project), self.start()["session"]["id"])
        worker.pencil = {"strokeCount": 1}
        worker.lab = {"strokeCount": 0}
        worker.ink_deadline = 1.0
        worker.collect = Mock(side_effect=lambda: worker.lab.update(strokeCount=1))
        with patch("apploop.session_worker.time.monotonic", return_value=0.5):
            worker.wait_for_ink()
            worker.wait_for_ink()
        worker.collect.assert_called_once()
        worker.pencil = {"strokeCount": 2}
        worker.ink_deadline = 1.0
        with patch("apploop.session_worker.time.monotonic", side_effect=[0.5, 1.01]):
            worker.wait_for_ink()
        self.assertEqual(worker.collect.call_count, 2)

    def test_pencil_receipt_is_idempotent_and_excludes_samples(self):
        session_id = self.start()["session"]["id"]
        store = sessions.Store(self.project)
        directory, record = store.load(session_id)
        record["session"]["state"] = "running"
        sessions.save(directory, record)
        worker = Worker(store, session_id)
        worker.bridge = Mock(return_value={"pointCount": 2, "canvasFound": True, "points": ["secret"],
                                          "canvasRect": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.4}})
        point = {"x": 0.15, "y": 0.2, "force": 0.71, "altitude": 0.8, "azimuth": 2}
        args = {"sessionId": session_id, "requestId": "draw", "action": "stroke",
                "points": [{**point, "time": 0, "phase": "down"}, {**point, "time": 1, "phase": "up"}]}
        result = worker.handle("pencil", args)
        self.assertEqual(result["receipt"]["canvasRect"]["width"], 0.3)
        self.assertEqual(worker.bridge.call_args.args[2]["points"][0]["force"], 0.71)
        self.assertEqual(sessions.call(self.project, "pencil", args), result)
        worker.bridge.assert_called_once()
        persisted = "".join(path.read_text() for path in directory.glob("*.json*"))
        persisted += "".join(path.read_text() for path in store.requests.iterdir())
        self.assertNotIn("secret", persisted)
        # A fractional timestamp such as 1797892820.718244 can contain "0.71".
        self.assertNotRegex(persisted, r'"(?:points|force)"\s*:')
        self.assertNotRegex(persisted, r'(?<![\d.])0\.71(?!\d)')
        for changes in ({"force": 2}, {"time": -1}, {"phase": "hover"}, {"x": float("nan")}):
            malformed = {**args, "requestId": "fresh", "points": [args["points"][0],
                         {**args["points"][1], **changes}]}
            self.assertEqual(sessions.call(self.project, "pencil", malformed)["exitCode"], 2)
        status = {**args, "requestId": "pen-status", "action": "status"}
        status.pop("points")
        worker.handle("pencil", status)
        self.assertEqual(worker.bridge.call_args.args[2], {"points": []})

    def test_preview_requires_running_session_and_rechecks_expiry(self):
        session_id = self.start(allowPreview=True)["session"]["id"]
        store = sessions.Store(self.project)
        directory, record = store.load(session_id)
        record["session"]["state"] = "running"
        sessions.save(directory, record)
        worker = Worker(store, session_id)
        jpeg = b"\xff\xd8fake"
        worker.device = Mock()
        worker.preview = Mock()
        worker.preview.capture.return_value = jpeg
        self.assertEqual(worker.handle("preview", {"sessionId": session_id}), jpeg)
        worker.device.verify_ownership.assert_called_once_with()
        worker.device.verify_ownership.side_effect = DeviceError("Simulator ownership could not be established.")
        with self.assertRaises(DeviceError):
            worker.handle("preview", {"sessionId": session_id})
        worker.preview.capture.assert_called_once()
        worker.device.verify_ownership.side_effect = None

        def expire(_cancelled):
            record["session"]["expiresAt"] = 1
            sessions.save(directory, record)
            return jpeg

        worker.preview.capture.side_effect = expire
        with self.assertRaises(sessions.SessionError):
            worker.handle("preview", {"sessionId": session_id})
        with self.assertRaises(RuntimeError):
            sessions.preview(self.project, session_id)
        self.assertEqual(worker.preview.capture.call_count, 2)

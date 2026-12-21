"""Boundaries between the host stream, both SDK adapters and the public agent API."""
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from apploop import android_sdk, android_stream as android, android_stream_worker as worker
from apploop import runtime_bridge, session_worker, stream_query
from apploop.core import _atomic_json
from apploop.extension_api import Fault
from apploop.session_protocol import SessionError, validate
from apploop.profiles import visible


SID = "1" * 32
INSTANCE = "2" * 32
SERIAL = "phone-test"
APP = "dev.apploop.lab"
CURSOR = {"after": 12, "processInstance": INSTANCE}


class AgentStreamTests(unittest.TestCase):
    def test_scoped_tools_and_equivalent_wait(self):
        for profile, tool in (("ios", "apploop_session_stream"), ("android", "apploop_android_stream")):
            for candidate in ("ios", "android", "core", "runner", "delivery", "all"):
                self.assertEqual(visible(candidate, tool), candidate in (profile, "all"))
        payload = {"operation": "wait", **CURSOR, "where": {"network.profile.v2.hits": 2}}
        stream_query.validate_query(payload, android=True)
        args = validate("stream", dict(payload, sessionId=SID))
        stream = Mock()
        stream_query.query(stream, args)
        stream.wait.assert_called_once_with("network.profile.v2.hits", 2, 12, INSTANCE, 5000)

    def test_invalid_queries_rejected_before_any_transport(self):
        for args in ({"operation": "connect"}, {"operation": "status", "after": 0},
                     {"operation": "changes", "after": 12}, {"operation": "snapshot", "timeoutMs": 1},
                     {"operation": "changes", "after": True}, {"operation": "changes", "limit": 21},
                     {"operation": "changes", "timeoutMs": 5001},
                     {"operation": "wait", "where": {"storage.daily": 1}}):
            with self.subTest(args=args), self.assertRaises(SessionError):
                validate("stream", dict(args, sessionId=SID))
        for predicate in (None, {}, {"storage.daily": 1, "route": "home"}, {"login.password": "no"},
                          {"storage.token": "no"}, {"route": 1.0}, {"network.test.key": 1}, {"route": []}):
            with self.subTest(predicate=predicate), self.assertRaises(SessionError):
                stream_query.query(Mock(), {"operation": "wait", **CURSOR, "where": predicate})

    def test_nonblocking_reader_does_not_starve_owner(self):
        owner = session_worker.Worker.__new__(session_worker.Worker)
        owner.token = "a" * 64
        owner.readers = threading.BoundedSemaphore(1)
        began, resume = threading.Event(), threading.Event()

        def respond(conn, action, args):
            began.set()
            if action == "stream":
                resume.wait(3)
            conn.sendall(action.encode())

        owner._reply = respond
        def exchange(action):
            client, server = socket.socketpair()
            client.settimeout(1)
            self.addCleanup(client.close)
            with server:
                client.sendall(json.dumps(dict(token=owner.token, action=action, args={})).encode() + b"\n")
                owner.accept(server)
            return client

        try:
            waiting = exchange("stream")
            self.assertTrue(began.wait(1))
            self.assertEqual(json.loads(exchange("stream").recv(1024))["error"]["code"], "SDK_BUSY")
            self.assertEqual(exchange("runtime").recv(32), b"runtime")
        finally:
            resume.set()
        self.assertEqual(waiting.recv(32), b"stream")

    def test_legacy_manual_read_is_never_reported_as_live(self):
        owner = session_worker.Worker.__new__(session_worker.Worker)
        owner._legacy_ready, owner._probe_after = False, 0
        summary = {"state": "waiting", "freshness": "unknown", "connected": False}
        with tempfile.TemporaryDirectory() as temp:
            owner.docs = Path(temp)
            meta = owner.docs.stat()
            owner.docs_identity = meta.st_dev, meta.st_ino
            folder = owner.docs / "AppLoopRuntime"
            folder.mkdir()
            (folder / "ready.json").write_text('{"version":1}')
            self.assertEqual(owner._connection(summary), {**summary, "state": "legacy"})
            self.assertEqual(owner._connection({"state": "disconnected"})["state"], "disconnected")

    def test_uncertain_ios_write_never_falls_back(self):
        owner = Mock()
        owner.stream.status.return_value = {"state": "connected"}
        owner.stream.request.side_effect = SessionError("SDK_NO_RECEIPT", "Unknown", 4)
        with patch.object(runtime_bridge, "_folder") as mailbox, self.assertRaises(SessionError):
            runtime_bridge.request(owner, "runtime", {"operation": "reset", "params": {}, "requestId": "attempt"})
        mailbox.assert_not_called()
        owner.stream.request.assert_called_once_with("attempt", "reset", {})


class AndroidStreamTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "project"
        self.path = android._directory(self.home, SERIAL, APP, None)
        self.path.mkdir(parents=True, mode=0o700)
        self.path.parent.chmod(0o700)
        self.endpoint = self.path / ".endpoint"
        _atomic_json(self.endpoint, {"port": 1, "token": "a" * 64})
        self.packet = {"id": SID, "action": "reset", "params": {}}

    def exchange(self):
        return android_sdk._exchange(self.home, SERIAL, APP, None, self.packet)

    def test_idempotency_and_receipt_after_stream_closed(self):
        receipt = {"transport": "stream", "snapshot": {"route": "home"}}
        with patch.object(android, "rpc", return_value=receipt) as rpc:
            self.assertEqual(self.exchange(), receipt)
            self.endpoint.unlink()
            self.assertEqual(self.exchange(), receipt)
            self.packet["action"] = "inspect"
            with self.assertRaises(Fault) as exc:
                self.exchange()
            self.assertEqual(exc.exception.code, "ANDROID_RUNTIME_REQUEST_CONFLICT")
            rpc.assert_called_once()

    def test_lost_receipt_survives_worker_exit_without_replay(self):
        with patch.object(android, "rpc", side_effect=Fault("SDK_NO_RECEIPT", "Unknown", 4)) as rpc:
            with self.assertRaises(Fault):
                self.exchange()
            self.endpoint.unlink()
            with patch.object(android_sdk, "_write") as send, self.assertRaises(Fault) as exc:
                self.exchange()
            self.assertEqual(exc.exception.code, "ANDROID_RUNTIME_UNCONFIRMED")
            send.assert_not_called()
            rpc.assert_called_once()

    def test_confirmed_rejection_survives_disconnect_without_becoming_unknown(self):
        with patch.object(android, "rpc", side_effect=Fault("RUNTIME_ACTION_FAILED", "Rejected", 2)) as rpc:
            for _ in range(2):
                with self.assertRaises(Fault) as exc:
                    self.exchange()
                self.assertEqual((exc.exception.code, exc.exception.exit_code), ("ACTION_FAILED", 4))
                self.endpoint.unlink(missing_ok=True)
            rpc.assert_called_once()

    def test_enrolled_connection_still_needs_device_consent_and_exact_lease(self):
        with self.assertRaises(Fault) as exc:
            android.existing(self.home, {"serial": SERIAL}, APP)
        self.assertEqual(exc.exception.code, "ANDROID_DEVICE_CONSENT_REQUIRED")
        self.assertEqual(android.existing(self.home, {"serial": SERIAL, "allowDevice": True}, APP), self.path)
        self.assertIsNone(android.existing(self.home, {"serial": SERIAL, "leaseId": SID}, APP))

    def test_other_project_cannot_issue_legacy_commands_on_an_owned_target(self):
        other = self.home.parent / "other"
        with android._ownership(self.home, SERIAL, APP), patch.object(android_sdk, "_read") as read:
            with self.assertRaises(Fault) as exc:
                android_sdk._exchange(other, SERIAL, APP, None, self.packet)
            self.assertEqual(exc.exception.code, "ANDROID_STREAM_BUSY")
            read.assert_not_called()

    def test_stale_worker_cleanup_preserves_replaced_mapping(self):
        _atomic_json(self.path / ".mapping", {"devicePort": 41111, "hostPort": 51234, "package": APP})
        with patch.object(worker, "adb", return_value=(0, b"UsbFfs tcp:41111 tcp:52000\n")) as adb, \
                patch.object(android, "_contact", side_effect=SessionError("SESSION_UNAVAILABLE", "Ended", 3)):
            result = android.disconnect(self.home, SERIAL, APP, None)
            self.assertEqual(result["cleanup"], "complete")
            adb.assert_called_once_with("reverse", "--list", serial=SERIAL, timeout=3)
        self.assertFalse(self.endpoint.exists())
        self.assertFalse((self.path / ".mapping").exists())

    def test_unresponsive_live_worker_is_never_cleaned_by_a_second_owner(self):
        with android._ownership(self.home, SERIAL, APP), patch.object(android, "_contact",
                side_effect=SessionError("SESSION_UNAVAILABLE", "Slow", 3)), self.assertRaises(Fault):
            android.disconnect(self.home, SERIAL, APP, None)
        self.assertTrue(self.endpoint.exists())

    def test_inventory_is_scoped_recent_and_redacted(self):
        data = dict(package=APP, state="connected", connected=True, seq=2, freshness="fresh",
                    processInstance=INSTANCE, updatedAt=time.time(), expiresAt=int(time.time()) + 60,
                    token="never-export", snapshot={"route": "home"})
        _atomic_json(self.path / ".link", data)
        rows = android.inventory(self.home, [dict(serial=SERIAL, state="device"),
                                             dict(serial=SERIAL, state="device", leaseId=SID)])
        self.assertEqual(rows[0]["runtimeStreams"][0]["package"], APP)
        self.assertNotIn("runtimeStreams", rows[1])
        self.assertNotIn("never-export", json.dumps(rows))
        self.assertNotIn("snapshot", json.dumps(rows))
        _atomic_json(self.path / ".link", {**data, "updatedAt": time.time() - 15})
        self.assertNotIn("runtimeStreams", android.inventory(self.home, [dict(serial=SERIAL, state="device")])[0])

    def test_enrollment_errors_are_returned_to_the_parent(self):
        reader, writer = socket.socketpair()
        with reader, writer, patch.object(worker, "_opted_in", side_effect=android._unavailable()), \
                patch.object(worker.sys, "argv", ["worker", str(self.home), SERIAL, APP, "", str(writer.detach())]):
            reader.settimeout(1)
            worker.main()
            reply = json.loads(reader.recv(4096))
            self.assertEqual(reply["error"]["code"], "ANDROID_STREAM_UNAVAILABLE")
            self.assertEqual(reply["exitCode"], 3)

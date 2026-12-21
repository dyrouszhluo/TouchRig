import hmac
import json
from pathlib import Path
import secrets
import select
import socket
from tempfile import TemporaryDirectory
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from apploop import runtime_stream
from apploop.android_stream_worker import AndroidRuntimeStream
from apploop.runtime_stream import RuntimeStream
from apploop.session_protocol import SessionError
from apploop.timeline import Timeline

APP = "dev.apploop.fixture"
PID = 710
PROCESS = "b" * 32


def snapshot(route="home", **fields):
    return {
        "route": route, "login": {"status": "signed-out", "alias": None},
        "storage": {}, "network": {}, "logs": [], "actions": ["set-route"], **fields,
    }


def until(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("the runtime stream did not reach the expected state")
        time.sleep(0.005)


class AppClient:
    def __init__(self, stream):
        self.stream = stream
        self.conn = socket.create_connection(("127.0.0.1", stream.port), timeout=2)
        self.reader = self.conn.makefile("rb")

    def close(self):
        self.reader.close()
        self.conn.close()

    @staticmethod
    def encode(packet):
        return json.dumps(packet, separators=(",", ":")).encode("utf-8") + b"\n"

    def send(self, packet):
        self.conn.sendall(self.encode(packet))

    def receive(self):
        frame = self.reader.readline(2**18 + 2)
        return json.loads(frame) if frame else None

    def hello(self, *, fragmented=False, **fields):
        hello = {"type": "hello", "version": 1, "platform": self.stream.platform, "appId": APP, "pid": PID,
                 "processInstance": PROCESS, "nonce": secrets.token_hex(16), **fields}
        if fragmented:
            packet = self.encode(hello)
            self.conn.sendall(packet[:13])
            self.conn.sendall(packet[13:])
        else:
            self.send(hello)
        return hello, self.receive()

    def authenticate(self, *, replay=None, key=None, first_seq=1, first_snapshot=None, **fields):
        hello, challenge = self.hello(**fields)
        if challenge is None:
            return None
        assert set(challenge) == {"type", "nonce", "proof"} and challenge["type"] == "challenge"
        transcript = ":".join((hello["nonce"], challenge["nonce"], hello["processInstance"],
                               str(hello["pid"]), hello["platform"], hello["appId"]))
        secret = self.stream.key.encode("ascii")
        assert challenge["proof"] == hmac.digest(secret, ("host:" + transcript).encode(), "sha256").hex()
        secret = secret if key is None else key.encode("ascii")
        answer = hmac.digest(secret, ("app:" + transcript).encode(), "sha256").hex()
        auth = self.encode({"type": "auth", "proof": replay or answer})
        if key is not None or replay is not None or first_seq is None:
            self.conn.sendall(auth)
        else:
            state = self.encode({"type": "state", "seq": first_seq, "snapshot": first_snapshot or snapshot()})
            self.conn.sendall(auth + state)
        return answer

    def state(self, seq, route="home", **fields):
        self.send({"type": "state", "seq": seq, "snapshot": snapshot(route, **fields)})

    def heartbeat(self, tick):
        self.send({"type": "heartbeat", "tick": tick})

    def reply(self, request, **fields):
        self.send({"type": "reply", "id": request["id"], **fields})


class RuntimeStreamTests(unittest.TestCase):
    def stream(self, platform="ios", *, bind=True, **callbacks):
        stream = RuntimeStream(platform, APP, **callbacks)
        self.addCleanup(stream.close)
        stream.__enter__()
        if bind:
            stream.bind_pid(PID)
        return stream

    def client(self, stream):
        client = AppClient(stream)
        self.addCleanup(client.close)
        return client

    def connect(self, stream, **fields):
        client = self.client(stream)
        self.assertIsNotNone(client.authenticate(**fields))
        until(lambda: stream.connected)
        return client

    def pool(self, size=4):
        executor = ThreadPoolExecutor(max_workers=size)
        self.addCleanup(executor.shutdown, wait=True)
        return executor

    def test_authentication_waits_for_pid_and_projects_every_surface(self):
        stream = self.stream(bind=False)
        client = self.client(stream)
        raw = snapshot(storage={"plays": 2, "key": "private", "nonce": "private", "token": "private"},
                       logs=[{"sequence": 0, "level": "info", "event": "event", "fields": {"nonce": "private"}}],
                       network={"key": {"outcome": None, "hits": 0, "misses": 0}}, proof=stream.key)
        client.authenticate(fragmented=True, first_snapshot=raw)
        self.assertFalse(stream.connected)
        self.assertEqual(stream.status(), {"state": "waiting", "processInstance": None, "seq": 0,
                                         "ageMs": None, "freshness": "unknown", "connected": False, "gap": False})
        stream.bind_pid(PID)
        until(lambda: stream.connected)
        public = stream.snapshot()
        self.assertEqual(public["snapshot"]["storage"], {"plays": 2})
        self.assertEqual(public["snapshot"]["network"], {})
        self.assertEqual(public["snapshot"]["logs"][0]["fields"], {})
        self.assertNotIn(stream.key, json.dumps(public))
        self.assertEqual(stream.changes(0)["events"], [{"seq": 1, "changes": public["snapshot"]}])
        public["snapshot"]["storage"]["plays"] = 99
        self.assertEqual(stream.snapshot()["snapshot"]["storage"], {"plays": 2})
        stream.bind_pid(PID)
        with self.assertRaises(SessionError):
            stream.bind_pid(PID + 1)

    def test_log_projection_retains_only_well_formed_trace_ids(self):
        valid = "abcdef0123456789" * 2
        rows = [{"sequence": 0, "level": "info", "event": "legacy", "fields": {}}]
        for value in (valid, valid.upper(), "trace-" + valid, valid + "\n", {"id": valid}, True, None):
            rows.append({"sequence": len(rows), "level": "info", "event": "network.request.completed",
                         "fields": {"endpoint": "profile", "latencyMs": 12, "url": "https://fixture.invalid/private"},
                         "traceId": value})
        stream = self.stream()
        self.connect(stream, first_snapshot=snapshot(logs=rows))
        logs = stream.snapshot()["snapshot"]["logs"]
        self.assertEqual([row.get("traceId") for row in logs], [None, valid, None, None, None, None, None, None])
        self.assertEqual(logs[1]["fields"], {"endpoint": "profile", "latencyMs": 12})
        self.assertTrue(all("traceId" not in row for row in logs if row["sequence"] != 1))

    def test_contiguous_sequence_on_reconnect_still_requires_resync(self):
        stream = self.stream()
        self.connect(stream).close()
        until(lambda: not stream.connected)
        app = self.connect(stream, first_seq=2, first_snapshot=snapshot("profile"))
        page = stream.changes(1, process_instance=PROCESS)
        self.assertTrue(page["gap"])
        self.assertEqual(page["events"], [])
        self.assertEqual(page["snapshot"]["route"], "profile")
        missed = stream.wait("route", "profile", 1, PROCESS, 0)
        self.assertFalse(missed["matched"])
        self.assertTrue(missed["gap"])
        app.state(3, "settings")
        self.assertTrue(stream.wait("route", "settings", page["nextCursor"], PROCESS, 1000)["matched"])

    def test_android_debugger_probe_replies_are_correlated_on_the_bound_process(self):
        with AndroidRuntimeStream(APP, PROCESS, on_state=None) as stream, ThreadPoolExecutor() as pool:
            stream.bind_pid(PID)
            client = self.connect(stream)
            result = pool.submit(stream.review_state, True)
            probe = client.receive()
            self.assertEqual(probe["type"], "androidDebuggerProbe")
            client.send({"type": "androidDebuggerSample", "id": "d" * 32, "state": "detached"})
            client.send({"type": "androidDebuggerSample", "id": probe["id"], "state": "observed"})
            review = result.result(2)
            self.assertEqual(review["debuggerSample"], "observed")
            self.assertEqual(review["debuggerPid"], PID)
            self.assertEqual(review["snapshot"]["route"], "home")
            self.assertNotIn("debuggerSample", stream.status())

    def test_android_never_probes_legacy_or_mismatched_processes(self):
        for advertised in (None, "a" * 32):
            with self.subTest(advertised=advertised), AndroidRuntimeStream(APP, advertised, on_state=None) as stream:
                stream.bind_pid(PID)
                client = self.connect(stream)
                self.assertEqual(stream.review_state(False)["debuggerSample"], "unavailable")
                self.assertFalse(select.select([client.conn], [], [], 0.05)[0])

    def test_wrong_identity_pid_credentials_and_replayed_proof_are_rejected(self):
        stream = self.stream()
        for fields in ({"pid": PID + 1}, {"appId": "dev.other.app"}, {"platform": "android"},
                       {"version": True}, {"nonce": "x" * 32}):
            with self.subTest(fields=fields):
                app = self.client(stream)
                self.assertIsNone(app.hello(**fields)[1])
        app = self.client(stream)
        app.authenticate(key="a" * 64)
        self.assertIsNone(app.receive())
        nonce = secrets.token_hex(16)
        app = self.client(stream)
        proof = app.authenticate(nonce=nonce)
        until(lambda: stream.connected)
        app.close()
        until(lambda: not stream.connected)
        replay = self.client(stream)
        replay.authenticate(nonce=nonce, replay=proof)
        self.assertIsNone(replay.receive())
        self.assertEqual(stream.status()["seq"], 1)
        self.assertNotEqual(stream.key, self.stream().key)

    def test_bad_records_disconnect_without_overwriting_last_valid_snapshot(self):
        malformed = (
            b'{"type":"heartbeat","tick":0,"tick":1}\n',
            b'{"type":"heartbeat","tick":NaN}\n',
            b'{"type":"heartbeat","tick":true}\n',
            b'{"type":"heartbeat","tick":1e400}\n',
            b'{"type":"heartbeat","tick":-1}\n',
            b'{"type":"heartbeat","tick":0,"secret":"\xff"}\n',
            b' ' * (2**18 + 1),
            b'{"type":"state","seq":2,"snapshot":{"storage":[]}}\n',
            b'{"type":"heartbeat","tick":0,"private":[],"nested":' + b'[' * 2000 + b']' * 2000 + b'}\n',
        )
        for payload in malformed:
            with self.subTest(start=payload[:60]), RuntimeStream("ios", APP) as stream:
                stream.bind_pid(PID)
                app = self.connect(stream)
                app.conn.sendall(payload)
                self.assertIsNone(app.receive())
                until(lambda: not stream.connected)
                self.assertEqual(stream.snapshot()["snapshot"], snapshot())
                self.assertEqual(stream.status()["state"], "disconnected")

    def test_reconnect_resync_and_process_restart_require_distinct_leases(self):
        stream = self.stream()
        app = self.connect(stream)
        app.close()
        until(lambda: not stream.connected)
        other = self.client(stream)
        self.assertIsNone(other.authenticate(processInstance="c" * 32, first_seq=2))
        old_sequence = self.client(stream)
        old_sequence.authenticate(first_seq=1)
        self.assertIsNone(old_sequence.receive())
        other = self.connect(stream, first_seq=4, first_snapshot=snapshot("settings"))
        current = stream.changes(1, process_instance=PROCESS)
        self.assertTrue(current["gap"])
        self.assertEqual(current["snapshot"]["route"], "settings")
        self.assertEqual(current["nextCursor"], 4)
        self.assertTrue(stream.changes(4, process_instance="c" * 32)["gap"])
        self.assertTrue(stream.changes(5, process_instance=PROCESS)["gap"])
        other.state(5, "profile")
        page = stream.changes(4, timeout_ms=500, process_instance=PROCESS)
        self.assertFalse(page["gap"])
        self.assertEqual(page["events"], [{"seq": 5, "changes": {"route": "profile"}}])
        replacement = self.stream()
        self.connect(replacement, processInstance="c" * 32)
        self.assertTrue(replacement.changes(5, process_instance=PROCESS)["gap"])
        self.assertEqual(replacement.status()["seq"], 1)

    def test_changes_bounds_and_identical_publications_are_observable(self):
        stream = self.stream()
        app = self.connect(stream)
        for seq in range(2, 72):
            app.state(seq)
        until(lambda: stream.status()["seq"] == 71)
        self.assertTrue(stream.changes(0)["gap"])
        page = stream.changes(7, limit=20)
        self.assertFalse(page["gap"])
        self.assertEqual(page["events"], [{"seq": seq, "changes": {}} for seq in range(8, 28)])
        self.assertEqual(page["nextCursor"], 27)
        self.assertEqual(stream.changes(71)["events"], [])

    def test_large_history_pages_by_bytes_with_no_skipped_cursors(self):
        stream = self.stream()
        app = self.connect(stream)
        # Roughly 200 KiB of public data per update, which permits one event per response.
        fields = {"field-" + str(index): "x" * 63 for index in range(52)}
        def send_large(seq):
            logs = [{"sequence": seq * 100 + index, "level": "info", "event": "load", "fields": fields}
                    for index in range(52)]
            app.state(seq, logs=logs)

        for seq in range(2, 6):
            send_large(seq)
        until(lambda: stream.status()["seq"] == 5)
        for cursor in range(1, 5):
            page = stream.changes(cursor, limit=100)
            self.assertFalse(page["gap"])
            self.assertLess(len(json.dumps(page)), 350 * 1024)
            self.assertEqual(page["nextCursor"], cursor + 1)
            self.assertEqual([event["seq"] for event in page["events"]], [cursor + 1])
        for seq in range(6, 14):
            send_large(seq)
        until(lambda: stream.status()["seq"] == 13)
        resync = stream.changes(1)
        self.assertTrue(resync["gap"])
        self.assertEqual(resync["nextCursor"], 13)
        self.assertEqual(resync["snapshot"]["logs"][0]["sequence"], 1300)

    def test_wait_matches_transient_registered_fields_after_cursor(self):
        stream = self.stream()
        app = self.connect(stream)
        pool = self.pool()
        condition = pool.submit(stream.wait, "network.api.v2.hits", 1, 1, PROCESS, 1000)
        net = lambda hits: {"api.v2": {"hits": hits, "misses": 0, "outcome": None}}
        app.state(2, "brief", network=net(1), storage={"flags.ready": True})
        app.state(3, "later", network=net(2), storage={"flags.ready": 1})
        until(lambda: stream.status()["seq"] == 3)
        self.assertEqual(condition.result(1)["matchSeq"], 2)
        self.assertEqual(stream.wait("route", "brief", 1, PROCESS, 0)["matchSeq"], 2)
        self.assertEqual(stream.wait("storage.flags.ready", True, 1, PROCESS, 0)["matchSeq"], 2)
        self.assertEqual(stream.wait("storage.flags.ready", 1, 1, PROCESS, 0)["matchSeq"], 3)
        self.assertTrue(stream.wait("route", "brief", 1, "c" * 32, 0)["gap"])
        self.assertFalse(stream.wait("route", "brief", 3, PROCESS, 0)["matched"])
        app.state(5, "brief")
        until(lambda: stream.status()["seq"] == 5)
        self.assertFalse(stream.wait("route", "brief", 3, PROCESS, 0)["matched"])

    def test_frozen_main_tick_is_stale_even_while_heartbeats_arrive(self):
        with patch.object(runtime_stream, "_FRESH_FOR", 0.08):
            stream = self.stream()
            app = self.connect(stream)
            app.heartbeat(1)
            until(lambda: stream.status()["state"] == "stale")
            app.heartbeat(1)
            app.heartbeat(1)
            self.assertTrue(stream.connected)
            self.assertEqual(stream.snapshot()["freshness"], "stale")
            self.assertFalse(stream.wait("route", "home", 0, PROCESS, 0)["matched"])
            with self.assertRaises(SessionError) as stale:
                stream.request("hold", "inspect", {})
            self.assertEqual(stale.exception.code, "SDK_STALE")
            self.assertFalse(select.select([app.conn], [], [], 0)[0])
            app.heartbeat(2)
            until(lambda: stream.status()["freshness"] == "fresh")
            self.assertEqual(stream.status()["seq"], 1)

    def test_rpc_serializes_concurrent_calls_and_rejects_duplicate_mutations(self):
        stream = self.stream()
        app = self.connect(stream)
        pool = self.pool()
        first = pool.submit(stream.request, "change-route", "perform", {"name": "set-route"})
        change = app.receive()
        self.assertEqual(change["action"], "perform")
        self.assertRegex(change["id"], r"^[0-9a-f]{32}$")
        second = pool.submit(stream.request, "inspect-state", "inspect", {})
        duplicate = pool.submit(stream.request, "change-route", "perform", {"name": "set-route"})
        self.assertFalse(select.select([app.conn], [], [], 0.05)[0])
        app.reply(change, ok=True, snapshot=snapshot("profile", storage={"nonce": "private"}))
        self.assertEqual(first.result(1), snapshot("profile"))
        inspect = app.receive()
        self.assertEqual(inspect["action"], "inspect")
        app.reply(inspect, ok=False, error={"code": "ACTION_FAILED", "message": "private"})
        with self.assertRaises(SessionError) as rejected:
            second.result(1)
        self.assertEqual(rejected.exception.code, "RUNTIME_ACTION_FAILED")
        self.assertNotIn("private", str(rejected.exception))
        with self.assertRaises(SessionError) as reused:
            duplicate.result(1)
        self.assertEqual(reused.exception.code, "SDK_DUPLICATE_REQUEST")
        self.assertEqual(stream.status()["seq"], 1)

    def test_timeout_and_malformed_reply_are_unknown_and_never_replayed(self):
        disconnects = []
        stream = self.stream(on_disconnect=lambda *event: disconnects.append(event))
        app = self.connect(stream)
        pool = self.pool()
        request = pool.submit(stream.request, "may-have-run", "reset", {}, 0.1)
        self.assertEqual(app.receive()["action"], "reset")
        with self.assertRaises(SessionError) as timeout:
            request.result(1)
        self.assertEqual(timeout.exception.code, "SDK_NO_RECEIPT")
        self.assertIn("unknown", str(timeout.exception))
        self.assertIsNone(app.receive())
        self.assertEqual(disconnects, [])
        app = self.connect(stream, first_seq=2)
        with self.assertRaises(SessionError) as reused:
            stream.request("may-have-run", "reset", {})
        self.assertEqual(reused.exception.code, "SDK_DUPLICATE_REQUEST")
        self.assertFalse(select.select([app.conn], [], [], 0.02)[0])
        request = pool.submit(stream.request, "second-mutation", "reset", {})
        change = app.receive()
        app.reply(change, ok=True, snapshot={"invalid": True})
        with self.assertRaises(SessionError) as malformed:
            request.result(1)
        self.assertEqual(malformed.exception.code, "SDK_NO_RECEIPT")
        self.assertEqual(disconnects, [("protocol", True)])
        self.assertIsNone(app.receive())
        self.assertEqual(stream.snapshot()["snapshot"], snapshot())

    def test_android_eof_during_mutation_resyncs_without_replaying(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with Timeline(Path(directory.name)) as timeline, AndroidRuntimeStream(
                APP, PROCESS, on_state=timeline.observe,
                on_disconnect=timeline.runtime_disconnected) as stream, ThreadPoolExecutor() as pool:
            stream.bind_pid(PID)
            app = self.connect(stream)
            params = {"name": "set-route", "args": {"route": "settings"}}
            action = timeline.begin("runtime", {"operation": "perform", "params": params})
            lost = pool.submit(stream.request, "lost-mutation", "perform", params, trace_id=action)
            sent = app.receive()
            self.assertEqual(sent["params"], params)
            app.close()

            with self.assertRaises(SessionError) as unknown:
                lost.result(1)
            self.assertEqual(unknown.exception.code, "SDK_NO_RECEIPT")
            self.assertFalse(stream.connected)
            timeline.finish(action, ok=False, code=unknown.exception.code)
            incident = timeline.query("incident")["incident"]
            evidence = [row for row in incident["events"] if row["kind"] == "runtime.disconnected"]
            self.assertEqual(len(evidence), 1)
            self.assertEqual(evidence[0]["reason"], "peerClosed")
            self.assertTrue(evidence[0]["awaitingReceipt"])
            self.assertEqual(evidence[0]["runtimeSeq"], 1)
            self.assertEqual(evidence[0]["processInstance"], PROCESS)

            app = self.connect(stream, first_seq=2)
            page = stream.changes(1, process_instance=PROCESS)
            self.assertEqual(page["processInstance"], PROCESS)
            self.assertTrue(page["gap"])
            self.assertEqual(page["events"], [])
            self.assertEqual(page["nextCursor"], 2)
            self.assertEqual(page["snapshot"]["route"], "home")
            with self.assertRaises(SessionError) as duplicate:
                stream.request("lost-mutation", "perform", params)
            self.assertEqual(duplicate.exception.code, "SDK_DUPLICATE_REQUEST")
            self.assertFalse(select.select([app.conn], [], [], 0.02)[0])

            current = pool.submit(stream.request, "fresh-mutation", "perform", params)
            sent_after_reconnect = app.receive()
            self.assertNotEqual(sent_after_reconnect["id"], sent["id"])
            self.assertEqual(sent_after_reconnect["params"], params)
            app.state(3, "settings")
            app.reply(sent_after_reconnect, ok=True, snapshot=snapshot("settings"))
            self.assertEqual(current.result(1)["route"], "settings")
            confirmed = stream.wait("route", "settings", page["nextCursor"], PROCESS, 1000)
            self.assertTrue(confirmed["matched"])
            self.assertFalse(confirmed["gap"])
            self.assertEqual(confirmed["matchSeq"], 3)

    def test_close_wakes_requests_and_polls_and_cleans_up_listener(self):
        disconnects = []
        stream = self.stream("android", on_disconnect=lambda *event: disconnects.append(event))
        app = self.connect(stream)
        foreign = self.client(stream)
        self.assertIsNone(foreign.authenticate(pid=PID + 1))
        pool = self.pool()
        request = pool.submit(stream.request, "closing-request", "inspect", {})
        self.assertEqual(app.receive()["action"], "inspect")
        poll = pool.submit(stream.changes, 1, timeout_ms=5000, process_instance=PROCESS)
        waiting = pool.submit(stream.wait, "route", "later", 1, PROCESS, 5000)
        stream.close()
        self.assertEqual(app.receive(), {"type": "close"})
        self.assertIsNone(app.receive())
        with self.assertRaises(SessionError) as closed:
            request.result(1)
        self.assertEqual(closed.exception.code, "SDK_NO_RECEIPT")
        self.assertFalse(poll.result(1)["connected"])
        self.assertFalse(waiting.result(1)["matched"])
        self.assertEqual(disconnects, [])
        with self.assertRaises(OSError):
            self.client(stream)

    def test_idle_disconnect_requires_a_published_baseline(self):
        disconnects = []
        with patch.object(runtime_stream, "_IDLE_TIMEOUT", 0.1):
            stream = self.stream(on_disconnect=lambda *event: disconnects.append(event))
            waiting = self.client(stream)
            self.assertIsNotNone(waiting.authenticate(first_seq=None))
            self.assertIsNone(waiting.receive())
            self.assertEqual(disconnects, [])

            active = self.connect(stream)
            self.assertIsNone(active.receive())
            until(lambda: not stream.connected)
            self.assertEqual(disconnects, [("idleTimeout", False)])

    def test_failed_request_write_reports_sanitized_io_error_once(self):
        disconnects = []
        stream = self.stream(on_disconnect=lambda *event: disconnects.append(event))
        app = self.connect(stream)
        with patch.object(socket.socket, "sendall", side_effect=BrokenPipeError("private detail")):
            with self.assertRaises(SessionError) as error:
                stream.request("failed-write", "reset", {})
        self.assertEqual(error.exception.code, "SDK_NO_RECEIPT")
        self.assertNotIn("private detail", str(error.exception))
        self.assertIsNone(app.receive())
        stream.close()
        self.assertEqual(disconnects, [("ioError", True)])

    def test_invalid_controls_never_write_to_app(self):
        stream = self.stream()
        app = self.connect(stream)
        invalid_calls = (
            (stream.request, ("", "reset", {})),
            (stream.request, ("inspect", "open-url", {})),
            (stream.request, ("invalid", "inspect", {"extra": True})),
            (stream.changes, (True,)),
            (stream.changes, (1, 0)),
            (stream.changes, (1, 20, 5001)),
            (stream.wait, ("logs.0.message", "example", 1, PROCESS, 0)),
            (stream.wait, ("route", None, 1, PROCESS, 0)),
        )
        for call, args in invalid_calls:
            with self.subTest(args=args), self.assertRaises(SessionError) as invalid:
                call(*args)
            self.assertEqual(invalid.exception.code, "INVALID_ARGUMENTS")
        self.assertFalse(select.select([app.conn], [], [], 0)[0])


if __name__ == "__main__":
    unittest.main()

"""Regression checks at the simulator/DAP, stream, and timeline boundaries."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from apploop import debug_session, session_worker, sessions, timeline, trace_tools
from apploop.runtime_stream import RuntimeStream
from apploop.session_protocol import SessionError, private_directory, validate
from test_runtime_stream import APP, PID, PROCESS, AppClient, snapshot, until


SID = "e" * 32


class DebugIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        env = patch.dict(os.environ, APPLOOP_HOME=str(self.project / "cache"))
        env.start()
        self.addCleanup(env.stop)
        self.store = sessions.Store(self.project)
        self.folder = private_directory(self.store.root / SID, create=True)
        sessions.save(self.folder, {"session": {"id": SID, "state": "running", "stage": "running",
            "expiresAt": time.time() + 120, "media": {}}, "params": {"demo": False}})
        self.history = timeline.Timeline(self.folder)
        self.addCleanup(self.history.close)

    def test_paused_waiter_interrupted_rpc_and_late_reply(self):
        with patch("apploop.runtime_stream._IDLE_TIMEOUT", 0.12), RuntimeStream(
                "ios", APP, on_state=self.history.observe) as channel, ThreadPoolExecutor(2) as pool:
            channel.bind_pid(PID)
            client = AppClient(channel)
            self.addCleanup(client.close)
            client.authenticate()
            until(lambda: channel.connected)
            worker = SimpleNamespace(stream=channel, timeline=self.history)
            debugger = debug_session.SessionDebugger(worker)
            trace = self.history.begin("runtime", {"operation": "reset"})
            answer = pool.submit(channel.request, "one", "reset", {}, trace_id=trace)
            waiting = pool.submit(channel.wait, "storage.daily", 1, 1, PROCESS, 5000)
            packet = client.receive()
            self.assertEqual(packet["id"], trace)
            debugger._event({"state": "stopped", "stopId": SID, "reason": "breakpoint"})
            self.assertFalse(waiting.result(1)["matched"])
            with self.assertRaises(SessionError) as error:
                answer.result(1)
            self.assertEqual(error.exception.code, "DEBUGGER_STOPPED")
            self.assertEqual(channel.snapshot()["state"], "paused")
            time.sleep(.28)  # longer than the test transport's entire idle budget
            self.assertTrue(channel.connected)
            debugger._event({"state": "running"})
            self.assertEqual(channel.status().get("staleReason"), "resuming")
            client.reply(packet, ok=True, snapshot=snapshot())
            client.heartbeat(2)
            client.state(2, storage={"daily": 1})
            until(lambda: channel.status()["seq"] == 2)
            self.assertEqual(channel.status()["freshness"], "fresh")
            with self.assertRaises(SessionError) as replay:
                channel.request("one", "reset", {})
            self.assertEqual(replay.exception.code, "SDK_DUPLICATE_REQUEST")
            self.assertEqual(self.history.query("incident")["incident"], None)

    def test_resuming_keeps_the_same_stream_until_the_main_thread_advances(self):
        with patch.multiple("apploop.runtime_stream", _IDLE_TIMEOUT=0.25,
                            _RESUME_TIMEOUT=2), RuntimeStream(
                "ios", APP, on_state=self.history.observe,
                on_disconnect=self.history.runtime_disconnected) as channel:
            client = self._resume_stream(channel)

            # DAP has continued but the SDK sends nothing for over two ordinary idle windows.
            pending = channel.changes(1, timeout_ms=650, process_instance=PROCESS)
            self.assertTrue(pending["connected"])
            self.assertEqual((pending["state"], pending["freshness"], pending["staleReason"]),
                             ("stale", "stale", "resuming"))
            self.assertFalse(pending["gap"])
            self.assertEqual(pending["events"], [])

            client.heartbeat(1)
            client.state(2, storage={"daily": 1})
            until(lambda: channel.status()["seq"] == 2)
            self.assertEqual(channel.status().get("staleReason"), "resuming")

            client.heartbeat(2)
            client.state(3, storage={"daily": 2})
            until(lambda: channel.status()["seq"] == 3)
            updated = channel.changes(1, process_instance=PROCESS)
            self.assertEqual(updated["freshness"], "fresh")
            self.assertFalse(updated["gap"])
            self.assertEqual(updated["events"], [
                {"seq": 2, "changes": {"storage": {"daily": 1}}},
                {"seq": 3, "changes": {"storage": {"daily": 2}}},
            ])
            events = self.history.query("list")["events"]
            self.assertEqual([event["runtimeSeq"] for event in events
                              if event["kind"] == "runtime.changed"], [2, 3])
            self.assertFalse(any(event["kind"] in ("runtime.gap", "runtime.disconnected") for event in events))

            # An advancing tick restores the ordinary idle timeout.
            until(lambda: not channel.connected, timeout=0.8)
            self.assertEqual(self.history.query("list")["events"][-1]["reason"], "idleTimeout")

    def test_resuming_stream_disconnects_on_timeout_or_eof(self):
        for reason in ("idleTimeout", "peerClosed"):
            with self.subTest(reason=reason), patch.multiple(
                    "apploop.runtime_stream", _IDLE_TIMEOUT=0.25, _RESUME_TIMEOUT=1.2):
                disconnect = Mock()
                with RuntimeStream("ios", APP, on_disconnect=disconnect) as channel:
                    client = self._resume_stream(channel)
                    if reason == "peerClosed":
                        client.close()
                        until(lambda: not channel.connected, timeout=0.8)
                    else:
                        pending = channel.changes(1, timeout_ms=650, process_instance=PROCESS)
                        self.assertTrue(pending["connected"])
                        until(lambda: not channel.connected)
                    disconnect.assert_called_once_with(reason, False)

    def _resume_stream(self, channel):
        channel.bind_pid(PID)
        client = AppClient(channel)
        self.addCleanup(client.close)
        self.assertIsNotNone(client.authenticate(first_seq=None))
        client.heartbeat(1)
        client.state(1)
        until(lambda: channel.connected)
        debugger = debug_session.SessionDebugger(SimpleNamespace(stream=channel, timeline=self.history))
        debugger._event({"state": "stopped", "stopId": SID, "reason": "breakpoint"})
        debugger._event({"state": "running"})
        return client

    def test_receipt_and_replay_of_interrupted_ui(self):
        worker = session_worker.Worker(self.store, SID)
        worker.timeline = self.history
        worker.debugger._event({"state": "stopped", "reason": "breakpoint"})
        args = {"sessionId": SID, "requestId": "run", "target": "lesson"}
        reply = worker.handle("tap", args)
        self.assertEqual(reply["error"]["code"], "DEBUGGER_STOPPED")
        worker.debugger._event({"state": "running"})
        self.assertEqual(worker.handle("tap", args), reply)
        self.assertEqual(self.history.query("explain", {"actionId":reply["actionId"]})
                         ["action"]["result"]["code"], "DEBUGGER_STOPPED")
        self.assertIsNone(self.history.query("incident")["incident"])

    def test_opaque_rpc_ids_and_new_action_end_inference(self):
        self.history.observe(1, PROCESS, snapshot())
        one = self.history.begin("tap", {"target": "lesson"})
        self.history.finish(one, ok=True)
        two = self.history.begin("runtime", {"operation": "perform"})
        logs = [{"sequence": 1, "event": "network.request.completed", "level": "info", "traceId": two,
                 "fields": {"endpoint": "lessons", "latencyMs": 59, "mockMatched": True,
                            "token": "private", "statusClass": "2xx", "traceId": "trace-" + one}}]
        self.history.observe(2, PROCESS, snapshot(logs=logs))
        self.history.finish(two, ok=True)
        self.assertFalse(self.history.query("explain", {"actionId": one})["evidence"])
        evidence = self.history.query("explain", {"actionId": two})["evidence"]
        self.assertEqual(evidence[0]["association"], "explicit")
        self.assertEqual(evidence[0]["event"]["statusClass"], "2xx")
        self.assertNotIn("private", json.dumps(evidence))

    def test_crash_survives_long_inspection_and_offline_query(self):
        with patch.object(timeline, "_now", return_value=1000) as now:
            marker = self.history.begin("tap", {"target":"finish"})
            self.history.freeze("DEBUGGER_STOPPED")
            now.return_value = 110000
            self.history.event("debugger.detached", {})
            self.history.freeze("APP_EXITED")
            self.history.freeze("APP_CRASHED")
        self.history.close()
        record = self.store.load(SID)[1]
        sessions.finish(self.folder, record, "complete")
        reply = sessions.call(self.project, "timeline", {"sessionId": SID, "operation": "incident"})
        self.assertEqual(reply["incident"]["reason"], "APP_CRASHED")
        self.assertEqual(reply["incident"]["events"][0]["actionId"], marker)
        self.assertEqual(reply["incident"]["ts"], 1000)
        self.assertEqual(reply["incident"]["confirmedAt"], 110000)

    def test_android_legacy_parent_and_private_boundary(self):
        from apploop.android_stream import _directory
        home = self.store.root.parent
        target = _directory(home, "emulator-5554", APP, SID)
        target.parent.mkdir(parents=True, mode=0o700)
        target.parent.parent.chmod(0o755)
        with timeline.Timeline(target) as history:
            history.begin("tap", {})
        args = dict(operation="list", serial="emulator-5554", package=APP, leaseId=SID)
        self.assertTrue(trace_tools.handle("android_timeline", args, self.project, home)["events"])
        target.chmod(0o755)
        with self.assertRaises(SessionError):
            trace_tools.handle("android_timeline", args, self.project, home)

    def test_invalid_external_pid_native_and_stop_operations(self):
        for operation, params in [("attach", {"pid": PID}), ("attach", {"waitForDebugger": True}),
                                  ("evaluate", {"expression": "test"}), ("stack", {"stopId": False}),
                                  ("breakpoints", {"breakpoints":[{"path":"../x","line":2}]})]:
            with self.subTest(operation=operation, params=params), self.assertRaises(SessionError):
                validate("debug", dict(operation=operation, sessionId=SID, params=params, requestId="r"))
        for operation in ("attach", "continue", "pause"):
            with self.assertRaises(SessionError):
                validate("debug", dict(operation=operation, sessionId=SID))
        with self.assertRaises(SessionError):
            validate("start", dict(requestId="bad", stopOnEntry=True))
        with patch("sys.stdin.isatty", return_value=False), patch("apploop.sessions._contact") as contact:
            result = sessions.local_lldb(self.project, SID, True)
            self.assertEqual(result["error"]["code"], "LOCAL_CONSENT_REQUIRED")
            contact.assert_not_called()

    def test_local_evaluation_is_bound_to_the_stop_and_requires_two_interactive_steps(self):
        stop = "9" * 32
        state = {"ok": True, "debugger": {"state": "stopped", "stopId": stop}}
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("apploop.sessions.call", return_value=state), patch("builtins.print"), \
                patch("apploop.sessions._contact", return_value={"output": "42"}) as contact:
            with patch("builtins.input", side_effect=["21 * 2", "no"]):
                refusal = sessions.local_lldb(self.project, SID, True, expression=True)
            self.assertEqual(refusal["error"]["code"], "LOCAL_CONSENT_REQUIRED")
            contact.assert_not_called()
            with patch("builtins.input", side_effect=["21 * 2", "EVALUATE " + stop[:8]]):
                self.assertEqual(sessions.local_lldb(self.project, SID, True, expression=True)["output"], "42")
            contact.assert_called_once_with(self.folder, "_native_lldb",
                                            {"sessionId": SID, "stopId": stop, "expression": "21 * 2"})

    def test_only_native_command_category_and_stop_are_retained(self):
        stop = "8" * 32
        owner = Mock()
        debugger = debug_session.SessionDebugger(owner)
        debugger.client = Mock()
        debugger.client.status.return_value = {"state": "stopped", "stopId": stop}
        debugger.client.local_expression.return_value = {"output": "private-result"}
        debugger.stopped.set()
        with patch("apploop.debug_session.verify_target"):
            with self.assertRaises(SessionError):
                debugger.local(None, expression="21 * 2", stop_id="2" * 32)
            debugger.client.local_expression.assert_not_called()
            output = debugger.local(None, expression="21 * 2", stop_id=stop)
        self.assertEqual(output["output"], "private-result")
        owner.timeline.event.assert_called_once_with("debugger.native", {"stopId": stop, "operation": "expression"})
        self.assertTrue(debugger.status()["nativeCommandUsed"])

    def test_target_must_be_process_from_owned_simulator(self):
        import plistlib
        app = self.folder / "work" / "derived" / "Lab.app"
        app.mkdir(parents=True)
        (app / "Lab").write_bytes(b"simulator-debug")
        (app / "Info.plist").write_bytes(plistlib.dumps(dict(CFBundleExecutable="Lab",CFBundleIdentifier=APP)))
        device = Mock(udid="own-device")
        owner = SimpleNamespace(work=self.folder / "work", device=device,
                             launch=SimpleNamespace(pid=47899, bundle=APP, app=app, udid=device.udid))
        expected = self.project / device.udid / "data/Containers/Bundle/Application/uuid/Lab.app/Lab"
        expected.parent.mkdir(parents=True)
        expected.write_bytes(b"simulator-debug")
        with patch.object(debug_session, "_process_binary", return_value=expected):
            self.assertEqual(debug_session.verify_target(owner), expected)
            expected.write_bytes(b"different")
            with self.assertRaises(SessionError):
                debug_session.verify_target(owner)
        with patch.object(debug_session, "_process_binary", return_value=app / "Lab"):
            with self.assertRaises(SessionError):
                debug_session.verify_target(owner)

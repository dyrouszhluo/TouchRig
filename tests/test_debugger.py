import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apploop import debugger as module
from apploop.debug_dap import MAX_FRAME, read_message, timeout_error
from apploop.session_protocol import SessionError


class FakeAdapter:
    def __init__(self, emit, closed):
        self.emit = emit
        self.on_close = closed
        self.calls = []
        self.closed = False
        self.timeout_on = None
        self.stop_during_resume = False
        self.fail_attach = False
        self.next_id = 1

    def start(self):
        pass

    def send(self, command, arguments, deadline):
        self.calls.append((command, arguments))
        if command == "attach":
            self.stop_at_entry = arguments["stopOnEntry"]
            if not self.fail_attach:
                self.emit("initialized", {})
                self.emit("process", {"isLocalProcess": True, "systemProcessId": arguments["pid"]})
        return 1

    def receive(self, seq, command, deadline):
        if self.fail_attach:
            raise SessionError("DEBUGGER_REQUEST_FAILED", "LLDB could not attach.")
        return {}

    def peek(self, seq):
        return {"success": not self.fail_attach}

    def cancel(self, seq):
        pass

    def request(self, command, arguments, deadline):
        self.calls.append((command, arguments))
        if command == self.timeout_on:
            raise timeout_error()
        if command == "initialize":
            return {"supportsConfigurationDoneRequest": True}
        if command == "configurationDone" and self.stop_at_entry:
            self.emit("stopped", {"reason": "exception", "description": "signal SIGSTOP", "threadId": 10})
        if command == "pause":
            self.emit("stopped", {"reason": "exception", "description": "signal SIGSTOP", "threadId": 10})
        if command in {"continue", "next", "stepIn", "stepOut"} and self.stop_during_resume:
            self.emit("continued", {})
            self.emit("stopped", {"reason": "step", "threadId": 10})
        if command in {"setBreakpoints", "setFunctionBreakpoints"}:
            return {"breakpoints": [{"id": index, "verified": True}
                                    for index, _ in enumerate(arguments["breakpoints"], 1)]}
        if command == "threads":
            return {"threads": [{"id": 10, "name": "private thread name"}]}
        if command == "stackTrace":
            return {"stackFrames": [
                {"id": 12, "name": "calculate", "instructionPointerReference": "0x123456789",
                 "source": {"path": str(self.source)}, "line": 8},
                {"id": 13, "name": "0x12345678", "source": {"path": "/private/home/user.c"}, "line": 12},
            ]}
        if command == "scopes":
            return {"scopes": [{"name": "Locals", "variablesReference": 42},
                               {"name": "Registers", "variablesReference": 43},
                               {"name": "Globals", "variablesReference": 44}]}
        if command == "variables":
            return {"variables": [
                {"name": "count", "type": "const int", "value": "12"},
                {"name": "done", "type": "Swift.Bool", "value": "true"},
                {"name": "ratio", "type": "double", "value": "1.25e-2"},
                {"name": "accessToken", "type": "unsigned int", "value": "987654321", "variablesReference": 17},
                {"name": "deviceId", "type": "UInt", "value": "987654321"},
                {"name": "host", "type": "char *", "value": "/Users/fixture/private", "memoryReference": "0x12"},
                {"name": "maybePointer", "type": "void *", "value": "12345"},
                {"name": "string", "type": "Swift.String", "value": "\"private\""},
                {"name": "data", "type": "int", "value": "0x12345678", "evaluateName": "read_memory()"},
                {"name": "metric", "type": "double", "value": "NaN"},
            ]}
        if command == "evaluate":
            return {"result": "bounded local-only output"}
        return {}

    def close(self):
        self.closed = True


class DebuggerTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = self.project / "source.c"
        self.source.touch()
        self.executable = self.root / "child"
        self.executable.touch()
        self.events = []
        identity = patch.object(module, "_identity", return_value=(10, 23))
        self.identity = identity.start()
        self.addCleanup(identity.stop)
        adapter = patch.object(module, "Adapter", side_effect=self._adapter)
        self.adapter_factory = adapter.start()
        self.addCleanup(adapter.stop)
        self.debugger = module.Debugger(self.project, 23456, self.executable, self.events.append)
        self.addCleanup(self.debugger.close)

    def _adapter(self, emit, closed):
        self.adapter = FakeAdapter(emit, closed)
        self.adapter.source = self.source
        return self.adapter

    def invoke(self, operation, **params):
        return self.debugger.invoke(operation, params)

    def assert_error(self, code, operation, **params):
        with self.assertRaises(SessionError) as raised:
            self.invoke(operation, **params)
        self.assertEqual(raised.exception.code, code)

    def test_attach_and_replace_breakpoints_for_bound_pid(self):
        points = [{"path": "source.c", "line": 8}, {"symbol": "-[AppDelegate applicationDidFinishLaunching:]"}]
        attached = self.invoke("attach", breakpoints=points, waitForDebugger=True)
        self.assertEqual(attached["state"], "running")
        attach = dict(self.adapter.calls)["attach"]
        self.assertEqual(attach["pid"], 23456)
        self.assertEqual(attach["program"], str(self.executable.resolve()))
        self.assertFalse(attach["waitFor"])
        self.assertFalse(dict(self.adapter.calls)["initialize"]["sourceInitFile"])
        self.assertEqual(self.invoke("breakpoints")["breakpoints"], attached["breakpoints"])
        cleared = self.invoke("breakpoints", breakpoints=[])
        self.assertEqual(cleared["breakpoints"], [])
        calls = dict(self.adapter.calls)
        self.assertEqual(calls["setBreakpoints"]["breakpoints"], [])
        self.assertEqual(calls["setFunctionBreakpoints"]["breakpoints"], [])

    def test_attaching_rejects_reuse_mismatched_event_and_unbound_paths(self):
        outside = self.root / "outside.c"
        outside.touch()
        (self.project / "link.c").symlink_to(outside)
        for path in (str(outside), "../outside.c", "link.c"):
            self.assert_error("INVALID_ARGUMENTS", "attach", breakpoints=[{"path": path, "line": 1}])
        self.identity.return_value = (11, 23)
        self.assert_error("DEBUGGER_TARGET_CHANGED", "attach")
        self.adapter_factory.assert_not_called()
        self.identity.return_value = (10, 23)
        self.invoke("attach")
        with self.assertRaises(ValueError):
            self.adapter.emit("process", {"systemProcessId": 42})
        self.assertEqual(self.debugger.status()["reason"], "targetChanged")

    def test_stop_ids_and_scoped_references_and_sanitized_values(self):
        attached = self.invoke("attach", stopOnEntry=True)
        stop = attached["stopId"]
        self.assertEqual(attached["reason"], "entry")
        self.assertEqual(self.invoke("threads", stopId=stop)["threads"], [{"id": 10}])
        self.assert_error("DEBUGGER_STALE_REFERENCE", "scopes", stopId=stop, frameId=12)
        frames = self.invoke("stack", stopId=stop)["frames"]
        self.assertEqual(frames, [{"id": 12, "name": "calculate", "path": "source.c", "line": 8},
                                  {"id": 13, "name": "<unavailable>"}])
        self.assert_error("DEBUGGER_STALE_REFERENCE", "variables", stopId=stop, variablesReference=42)
        scopes = self.invoke("scopes", stopId=stop, frameId=12)["scopes"]
        self.assertEqual(scopes, [{"name": "Locals", "variablesReference": 42}])
        self.assert_error("DEBUGGER_STALE_REFERENCE", "variables", stopId=stop, variablesReference=43)
        result = self.invoke("variables", stopId=stop, variablesReference=42)
        values = {item["name"]: item["value"] for item in result["variables"]}
        self.assertEqual(values.pop("count"), 12)
        self.assertIs(values.pop("done"), True)
        self.assertEqual(values.pop("ratio"), .0125)
        self.assertEqual(set(values.values()), {"<redacted>"})
        self.assertTrue(all(item["variablesReference"] == 0 for item in result["variables"]))
        for private in ("987654321", "/Users", "0x12345678", "read_memory", '"private"'):
            self.assertNotIn(private, json.dumps(result))

        self.adapter.stop_during_resume = True
        stepped = self.invoke("stepIn", stopId=stop)
        self.assertEqual(stepped["state"], "stopped")
        self.assertNotEqual(stepped["stopId"], stop)
        self.assert_error("DEBUGGER_STALE_STOP", "threads", stopId=stop)
        self.assert_error("DEBUGGER_STALE_REFERENCE", "variables", stopId=stepped["stopId"], variablesReference=42)
        self.adapter.stop_during_resume = False
        running = self.invoke("continue", stopId=stepped["stopId"])
        self.assertEqual((running["state"], running["stopId"]), ("running", None))
        self.assertEqual(self.invoke("pause")["reason"], "pause")

    def test_event_shape_crash_stops_until_exit_and_old_adapter_events_are_ignored(self):
        self.invoke("attach")
        self.adapter.emit("output", {"output": "/private/file"})
        self.adapter.emit("stopped", {
            "reason": "exception", "description": "EXC_BAD_ACCESS (code=1, address=0x012345)",
            "threadId": 10, "hitBreakpointIds": list(range(99)),
        })
        stopped = self.events[-1]
        self.assertEqual((stopped["state"], stopped["exception"]), ("stopped", "EXC_BAD_ACCESS"))
        self.assertEqual(len(stopped["hitBreakpointIds"]), module.MAX_RESULTS)
        stopped["hitBreakpointIds"].clear()
        self.assertTrue(self.debugger.status()["hitBreakpointIds"])
        self.adapter.emit("exited", {"exitCode": 11})
        self.adapter.emit("terminated", {})
        self.assertEqual(self.debugger.status()["exitCode"], 11)
        self.assertNotIn("private", json.dumps(self.events))
        self.assertNotIn("0x012345", json.dumps(self.events))
        previous = self.adapter
        self.invoke("detach")
        self.invoke("attach")
        previous.emit("stopped", {"reason": "pause"})
        self.assertEqual(self.debugger.status()["state"], "running")

    def test_timeout_disconnects_and_close_is_idempotent(self):
        self.invoke("attach")
        self.adapter.timeout_on = "pause"
        self.assert_error("DEBUGGER_TIMEOUT", "pause")
        self.assertEqual(self.debugger.status()["reason"], "timeout")
        self.assertTrue(self.adapter.closed)
        self.assertEqual(dict(self.adapter.calls)["disconnect"],
                         {"terminateDebuggee": False, "suspendDebuggee": False})
        self.debugger.close()
        calls = list(self.adapter.calls)
        self.debugger.close()
        self.assertEqual(calls, self.adapter.calls)

    def test_no_arbitrary_adapter_commands_or_expressions(self):
        for args in ({"pid": 42}, {"initCommands": ["script 7"]}, {"waitForDebugger": "true"},
                     {"breakpoints": [{"symbol": "main", "condition": "script"}]},
                     {"breakpoints": [{"symbol": "main\nscript"}]}):
            self.assert_error("INVALID_ARGUMENTS", "attach", **args)
        for operation in ("evaluate", "local_command", "readMemory", "writeMemory", "setVariable", "launch"):
            self.assert_error("UNKNOWN_DEBUGGER_OPERATION", operation)
        self.adapter_factory.assert_not_called()
        self.invoke("attach", stopOnEntry=True)
        with self.assertRaises(SessionError):
            self.debugger.local_command("process attach --pid 42")
        with self.assertRaises(SessionError):
            self.debugger.local_command("thread info\nscript 7")
        self.assertEqual(self.debugger.local_command("thread info")["output"], "bounded local-only output")
        active = self.debugger.status()["stopId"]
        for expression in ("", "\n", "1\nthread list", "a" * 2049, "1" + chr(96)):
            with self.assertRaises(SessionError):
                self.debugger.local_expression(expression, active)
        with self.assertRaises(SessionError) as wrong_stop:
            self.debugger.local_expression("21 * 2", "1" * 32)
        self.assertEqual(wrong_stop.exception.code, "DEBUGGER_STALE_STOP")
        self.assertEqual(self.debugger.local_expression("21 * 2", active)["output"], "bounded local-only output")
        self.assert_error("UNKNOWN_DEBUGGER_OPERATION", "local_expression")


class ReadMessageTests(unittest.TestCase):
    def test_frame_length_counts_bytes_and_reads_exactly_one_message(self):
        payload = json.dumps({"type": "event", "body": {"value": "中文"}}, ensure_ascii=False).encode()
        frame = f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
        stream = io.BytesIO(frame + frame)
        for _ in range(2):
            self.assertEqual(read_message(stream)["body"]["value"], "中文")

    def test_rejects_oversize_duplicate_truncated_and_non_object_frames(self):
        for invalid in (
            b"Content-Length: 2\r\ncontent-length: 2\r\n\r\n{}",
            b"Content-Length: 3\r\n\r\n{}",
            b"Content-Length: 2\r\n\r\n[]",
            f"Content-Length: {MAX_FRAME + 1}\r\n\r\n".encode(),
            b"a" * 1025 + b"\r\n\r\n",
        ):
            with self.subTest(frame=invalid[:40]), self.assertRaises(ValueError):
                read_message(io.BytesIO(invalid))


if __name__ == "__main__":
    unittest.main()

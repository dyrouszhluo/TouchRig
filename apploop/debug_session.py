"""Session-owned debugger. No PID, executable or interpreter is accepted from a tool call."""
from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path
import plistlib
import threading
import time

from .session_protocol import SessionError, invalid


OPERATIONS = ("status", "attach", "breakpoints", "pause", "continue", "stepIn", "stepOut", "next",
              "threads", "stack", "scopes", "variables", "detach")
READS = frozenset(("status", "threads", "stack", "scopes", "variables"))
BREAKPOINTS = {
    "type": "array", "maxItems": 32, "items": {
        "type": "object",
        "properties": {"path": {"type": "string"}, "line": {"type": "integer", "minimum": 1},
                       "symbol": {"type": "string"}}, "additionalProperties": False,
    },
}
PARAMS = {"type": "object", "description":
          "Attach or replace breakpoints with breakpoints:[{path,line}|{symbol}]. Use the current stopId "
          "for stopped operations. Optional threadId for stack/step, frameId for scopes, "
          "variablesReference for variables. No arbitrary command, PID, executable or expression."}


def writes(operation, params):
    return operation not in READS and (operation != "breakpoints" or "breakpoints" in params)


def validate(args):
    from .debugger import validate as check
    op, params = args.get("operation"), args.get("params", {})
    if op not in OPERATIONS or type(params) is not dict or "waitForDebugger" in params:
        raise invalid("debug operation")
    check(op, params)
    if writes(op, params) != ("requestId" in args):
        raise invalid("requestId for debugger mutations only")
    return params


def startup(args):
    from .debugger import validate as check
    if not args.get("debug") and ("breakpoints" in args or "stopOnEntry" in args):
        raise invalid("debug")
    check("attach", {k: args[k] for k in ("breakpoints", "stopOnEntry") if k in args})


def _denied():
    return SessionError("DEBUG_TARGET_MISMATCH", "Cannot verify the session's launched Debug process.", 3)


def _process_binary(pid):
    # proc_pidpath uses the kernel's executable path, not argv supplied by an app.
    proc = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath
    proc.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    proc.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    if proc(pid, buffer, len(buffer)) <= 0:
        raise _denied()
    return Path(os.fsdecode(buffer.value)).resolve(strict=True)


def _file_digest(path):
    if path.is_symlink() or not path.is_file():
        raise _denied()
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def verify_target(worker):
    launch = worker.launch
    if (not launch or launch.udid != worker.device.udid or type(launch.pid) is not int
            or launch.pid <= 1 or worker.work.resolve() not in launch.app.resolve().parents):
        raise _denied()
    worker.device.verify_ownership()
    try:
        meta = launch.app / "Info.plist"
        if meta.is_symlink() or meta.stat().st_size > 1024 * 1024:
            raise _denied()
        info = plistlib.loads(meta.read_bytes())
        program = info.get("CFBundleExecutable")
        if (not isinstance(program, str) or Path(program).name != program or program in ("", ".", "..")
                or info.get("CFBundleIdentifier") != launch.bundle):
            raise _denied()
        binary = launch.app / program
        actual = _process_binary(launch.pid)
        # Only the exact app installed in this worker's disposable simulator.
        components = actual.parts
        if (len(components) < 8 or components[-8].lower() != launch.udid.lower()
                or components[-7:-3] != ("data", "Containers", "Bundle", "Application")
                or actual.parent.name != launch.app.name or actual.name != program
                or _file_digest(binary) != _file_digest(actual)):
            raise _denied()
        return actual
    except (OSError, AttributeError, ValueError, plistlib.InvalidFileException, RuntimeError):
        raise _denied() from None


class SessionDebugger:
    """Callbacks wake an interrupted bridge operation without waiting on LLDB."""
    def __init__(self, owner):
        self.owner = owner
        self.client = None
        self.stopped = threading.Event()
        self.used = False
        self.native_used = False
        self.attach_ms = None
        self._first_frames = None
        self._gate = threading.Lock()

    def _event(self, status):
        state = status.get("state")
        if state == "stopped":
            started = time.monotonic()
            self._first_frames = None
            self.stopped.set()
        elif state in ("running", "detached", "exited", "error"):
            self.stopped.clear()
            self._first_frames = None
        stream = self.owner.stream
        if stream is not None:
            stream.set_paused(self.stopped.is_set())
        timeline = self.owner.timeline
        if timeline is not None:
            event = {k: status[k] for k in ("stopId", "reason", "threadId") if k in status}
            if stream is not None:
                event["processInstance"] = stream.status().get("processInstance")
            timeline.event("debugger." + str(state), event)
            if state == "stopped" and status.get("reason") in ("exception", "signal"):
                timeline.freeze("DEBUGGER_STOPPED")
        if state == "stopped" and self.client and status.get("stopId"):
            # Never block the DAP reader on a request that it must itself deliver.
            threading.Thread(target=self._peek_stack, args=(self.client, status["stopId"], started),
                             daemon=True).start()

    def _peek_stack(self, client, stop_id, started):
        try:
            result = client.invoke("stack", {"stopId": stop_id, "levels": 8})
        except SessionError:
            return
        if client is self.client and client.status().get("stopId") == stop_id:
            frames = [{k: value for k, value in row.items() if k in ("name", "path", "line")}
                      for row in result.get("frames", [])]
            self._first_frames = stop_id, frames, round((time.monotonic() - started) * 1000, 2)

    def status(self):
        status = dict(self.client.status()) if self.client else {"state": "detached"}
        peek = self._first_frames
        if peek and peek[0] == status.get("stopId") and self.stopped.is_set():
            status.update(stackSummary=peek[1], firstStackMs=peek[2])
        if self.attach_ms is not None:
            status["attachMs"] = self.attach_ms
        return {**status, "used": self.used, "nativeCommandUsed": self.native_used}

    def require_running(self):
        if self.stopped.is_set():
            raise SessionError("DEBUGGER_STOPPED", "App paused in LLDB. Inspect the current stopId or continue.", 3)

    def invoke(self, op, params):
        if not self._gate.acquire(blocking=False):
            raise SessionError("DEBUGGER_BUSY", "Another debugger operation is in progress.", 3)
        try:
            if op == "status":
                return {}
            if op == "attach":
                if self.client and self.status()["state"] not in ("detached", "exited", "error"):
                    raise SessionError("DEBUGGER_ATTACHED", "A debugger is already attached.", 3)
                if self.client:
                    self.client.close()
                from .debugger import Debugger
                binary = verify_target(self.owner)
                self.client = Debugger(self.owner.store.project, self.owner.launch.pid, binary, self._event)
                self.used = True
            if not self.client:
                raise SessionError("DEBUGGER_NOT_ATTACHED", "Attach LLDB to this session first.", 3)
            result = self.client.invoke(op, params)
            if op == "attach":
                self.attach_ms = result.get("attachMs")
            return result
        finally:
            self._gate.release()

    def local(self, command, *, expression=None, stop_id=None):
        if not self.client or not self.stopped.is_set():
            raise SessionError("DEBUGGER_NOT_STOPPED", "Pause this session before sending an LLDB command.", 3)
        from .debugger import LOCAL_COMMANDS, validate_local_expression
        if expression is not None:
            validate_local_expression(expression)
            if command is not None or not stop_id:
                raise invalid("native debugger expression")
        elif type(command) is not str or command not in LOCAL_COMMANDS:
            raise invalid("native debugger command")
        with self._gate:
            verify_target(self.owner)
            state = self.client.status()
            if state.get("state") != "stopped" or not stop_id or state.get("stopId") != stop_id:
                raise SessionError("DEBUGGER_STALE_STOP", "The app is no longer at the authorized stop.", 3)
            self.native_used = True
            # Neither the typed expression nor LLDB output enters the timeline.
            self.owner.timeline.event("debugger.native", {"stopId": stop_id,
                                      "operation": "expression" if expression is not None else "inspect"})
            if expression is not None:
                return self.client.local_expression(expression, stop_id)
            return self.client.local_command(command)

    def close(self):
        if self.client:
            self.client.close()
        self.stopped.clear()

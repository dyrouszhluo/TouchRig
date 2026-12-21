"""An LLDB session bound to a single host-owned Debug process."""

from __future__ import annotations

import ctypes
import math
import os
import re
import signal
import sys
import threading
import time
import uuid
from pathlib import Path

from .debug_dap import Adapter, timeout_error
from .session_protocol import SessionError, invalid


# The first simulator attach after a runtime update can populate LLDB's
# system symbol cache. This budget is separate from stopped-process reads.
ATTACH_TIMEOUT = 75
REQUEST_TIMEOUT = 4
CLEANUP_TIMEOUT = 1
MAX_RESULTS = 64
MAX_BREAKPOINTS = 32
MAX_STOP_REFERENCES = 4096
MAX_DAP_ID = 2**53 - 1
STOP_ID = re.compile(r"[0-9a-f]{32}")
SYMBOL = re.compile(r"[A-Za-z_.$+-][A-Za-z0-9_.$:+<>~() \[\]-]{0,159}")
DISPLAY_NAME = re.compile(r"[\w.$:+<>()\[\], &*?!'~+-]{1,160}")
HEX_ADDRESS = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
DECIMAL_INTEGER = re.compile(r"[+-]?[0-9]{1,16}")
DECIMAL_FLOAT = re.compile(r"[+-]?(?:[0-9]{1,16}(?:\.[0-9]{0,16})?|\.[0-9]{1,16})(?:[eE][+-]?[0-9]{1,3})?")
SCALAR_INTEGER = {
    "char", "signed char", "unsigned char", "short", "short int", "unsigned short",
    "unsigned short int", "int", "unsigned", "unsigned int", "long", "long int",
    "unsigned long", "unsigned long int", "long long", "long long int", "unsigned long long",
    "unsigned long long int", "int8_t", "int16_t", "int32_t", "int64_t", "uint8_t", "uint16_t",
    "uint32_t", "uint64_t", "NSInteger", "NSUInteger", "size_t", "ssize_t", "Int", "UInt",
    "Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16", "UInt32", "UInt64",
}
SCALAR_FLOAT = {"float", "double", "long double", "Float", "Double", "CGFloat", "Float32", "Float64"}
SCALAR_BOOLEAN = {"bool", "_Bool", "BOOL", "Bool"}
PRIVATE_NAME = re.compile(
    r"pass(?:word|code|phrase)?|pwd|token|secret|credential|auth|cookie|session|api.?key|private|"
    r"email|address|phone|user|account|ssn|birth|card|payment|name|location|latitude|longitude|"
    r"identifier|license|serial|iban",
    re.IGNORECASE,
)
SIGNAL = re.compile(r"\b(?:SIGABRT|SIGALRM|SIGBUS|SIGFPE|SIGHUP|SIGILL|SIGINT|SIGKILL|SIGPIPE|"
                    r"SIGQUIT|SIGSEGV|SIGSTOP|SIGTERM|SIGTRAP|SIGUSR1|SIGUSR2)\b")
MACH_EXCEPTION = re.compile(r"\bEXC_(?:BAD_ACCESS|BAD_INSTRUCTION|ARITHMETIC|BREAKPOINT|CRASH|GUARD|RESOURCE|SOFTWARE)\b")
REASONS = {"step", "breakpoint", "exception", "pause", "entry", "goto", "function breakpoint",
           "data breakpoint", "instruction breakpoint"}
LOCAL_COMMANDS = frozenset({
    "thread info", "thread list", "thread backtrace", "thread backtrace all", "frame info", "frame variable",
    "breakpoint list", "register read", "disassemble --frame", "source list", "image list", "process status",
})


def validate_local_expression(text):
    # Never parse this string as a line of LLDB commands. It is the operand
    # of a single expression in an explicitly authorized, disposable app.
    if (type(text) is not str or not text.strip() or len(text) > 2048
            or not text.isprintable() or chr(96) in text):
        raise invalid("local expression")
    return text

REQUIRED = {
    "attach": set(), "status": set(), "detach": set(), "pause": set(), "breakpoints": set(),
    "continue": {"stopId"}, "next": {"stopId"}, "stepIn": {"stopId"}, "stepOut": {"stopId"},
    "threads": {"stopId"}, "stack": {"stopId"}, "scopes": {"stopId", "frameId"},
    "variables": {"stopId", "variablesReference"},
}
OPTIONAL = {
    "attach": {"breakpoints", "stopOnEntry", "waitForDebugger"}, "breakpoints": {"breakpoints"},
    "continue": {"threadId"}, "next": {"threadId"}, "stepIn": {"threadId"}, "stepOut": {"threadId"},
    "stack": {"threadId", "startFrame", "levels"}, "variables": {"start", "count"},
}


def validate(operation, params):
    if type(operation) is not str or operation not in REQUIRED:
        raise SessionError("UNKNOWN_DEBUGGER_OPERATION", "Unknown debugger operation.")
    required = REQUIRED[operation]
    if type(params) is not dict or not required <= params.keys() <= required | OPTIONAL.get(operation, set()):
        raise SessionError("INVALID_ARGUMENTS", "Missing or unsupported debugger arguments.")
    for key, value in params.items():
        if key == "breakpoints":
            if type(value) is not list or len(value) > MAX_BREAKPOINTS:
                raise invalid(key)
            for breakpoint in value:
                if type(breakpoint) is not dict:
                    raise invalid(key)
                if breakpoint.keys() == {"path", "line"}:
                    path = breakpoint["path"]
                    if (type(path) is not str or not 1 <= len(path) <= 1024
                            or not all(c.isprintable() for c in path) or "\\" in path
                            or ".." in Path(path).parts or Path(path) == Path(".")):
                        raise invalid("breakpoint path")
                    if not _int(breakpoint["line"], 1, 10**7):
                        raise invalid("breakpoint line")
                elif breakpoint.keys() == {"symbol"}:
                    if type(breakpoint["symbol"]) is not str or not SYMBOL.fullmatch(breakpoint["symbol"]):
                        raise invalid("breakpoint symbol")
                else:
                    raise invalid(key)
        elif key in {"stopOnEntry", "waitForDebugger"}:
            if type(value) is not bool:
                raise invalid(key)
        elif key == "stopId":
            if type(value) is not str or not STOP_ID.fullmatch(value):
                raise invalid(key)
        else:
            lo, hi = {
                "threadId": (1, MAX_DAP_ID), "frameId": (0, MAX_DAP_ID),
                "variablesReference": (1, MAX_DAP_ID), "start": (0, 4096),
                "startFrame": (0, 4096), "levels": (1, MAX_RESULTS), "count": (1, MAX_RESULTS),
            }[key]
            if not _int(value, lo, hi):
                raise invalid(key)
    return params


def _int(value, lo, hi):
    return type(value) is int and lo <= value <= hi


def _records(body, key, limit=MAX_RESULTS):
    values = body.get(key)
    if type(values) is not list:
        return []
    return [record for record in values[:limit] if type(record) is dict]


def _display(value):
    if (type(value) is str and DISPLAY_NAME.fullmatch(value)
            and not HEX_ADDRESS.search(value)):
        return value
    return "<unavailable>"


def _variable(record):
    name = _display(record.get("name"))
    type_name = _display(record.get("type"))
    raw = record.get("value")
    value = "<redacted>"
    private = PRIVATE_NAME.search(name) or re.search(r"(?:^|_)(?:id|key|pin)(?:_|$)|Id$|ID$|Key$|PIN$", name)
    if name != "<unavailable>" and not private and type(raw) is str:
        scalar_type = type_name.removeprefix("const ").removeprefix("volatile ").removeprefix("Swift.")
        if scalar_type in SCALAR_BOOLEAN and raw.lower() in {"true", "false", "yes", "no", "0", "1"}:
            value = raw.lower() in {"true", "yes", "1"}
        elif scalar_type in SCALAR_INTEGER and DECIMAL_INTEGER.fullmatch(raw):
            number = int(raw)
            if abs(number) <= MAX_DAP_ID:
                value = number
        elif scalar_type in SCALAR_FLOAT and DECIMAL_FLOAT.fullmatch(raw):
            number = float(raw)
            if math.isfinite(number):
                value = number
    return {"name": name, "type": type_name, "value": value, "variablesReference": 0}


class _BsdInfo(ctypes.Structure):
    # Darwin's proc_bsdinfo from the SDK sys/proc_info.h.
    _fields_ = [
        ("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("xstatus", ctypes.c_uint32),
        ("pid", ctypes.c_uint32), ("ppid", ctypes.c_uint32), ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32), ("ruid", ctypes.c_uint32), ("rgid", ctypes.c_uint32),
        ("svuid", ctypes.c_uint32), ("svgid", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
        ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
        ("nfiles", ctypes.c_uint32), ("pgid", ctypes.c_uint32), ("pjobc", ctypes.c_uint32),
        ("terminal", ctypes.c_uint32), ("terminal_pgid", ctypes.c_uint32), ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64), ("start_micros", ctypes.c_uint64),
    ]


def _identity(pid, executable):
    if sys.platform != "darwin":
        raise SessionError("DEBUGGER_UNAVAILABLE", "This debugger requires macOS and Xcode.", 3)
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    libproc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    size = ctypes.sizeof(_BsdInfo)
    first, second = _BsdInfo(), _BsdInfo()
    path = ctypes.create_string_buffer(4096)
    try:
        if (libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(first), size) == size
                and libproc.proc_pidpath(pid, path, len(path)) > 0
                and libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(second), size) == size
                and first.pid == second.pid == pid and first.uid == second.uid == os.geteuid()
                and (first.start_seconds, first.start_micros) == (second.start_seconds, second.start_micros)
                and Path(os.fsdecode(path.value)).resolve() == executable):
            return first.start_seconds, first.start_micros
    except (OSError, ValueError, RuntimeError):
        pass
    raise SessionError("DEBUGGER_TARGET_CHANGED", "The expected Debug process is no longer available.", 3)


class Debugger:
    """Handle debugger requests for the exact PID and executable bound by the worker."""

    def __init__(self, project: Path, pid: int, executable: Path, on_event):
        try:
            self.project = Path(project).resolve()
            self.executable = Path(executable).resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            raise SessionError("DEBUGGER_TARGET_CHANGED", "No eligible Debug executable was bound.", 3) from None
        if not _int(pid, 2, 2**31 - 1) or pid == os.getpid() or not self.executable.is_file():
            raise SessionError("DEBUGGER_TARGET_CHANGED", "No eligible Debug process was bound.", 3)
        self.pid = pid
        self._identity = _identity(pid, self.executable)
        self._on_event = on_event
        self._operations = threading.RLock()
        self._condition = threading.Condition()
        self._notifications = threading.Lock()
        self._status = {"state": "detached", "stopId": None, "reason": None, "threadId": None}
        self._adapter = None
        self._token = None
        self._initialized = False
        self._stop_intent = None
        self._closed = False
        self._frames = set()
        self._variables = set()
        self._sources = {}
        self._functions = ()
        self._breakpoints = []
        self._breakpoint_updates = {}

    def status(self):
        with self._condition:
            result = dict(self._status)
            if "hitBreakpointIds" in result:
                result["hitBreakpointIds"] = list(result["hitBreakpointIds"])
            return result

    def _publish(self, state, reason=None, thread=None, *, token=None, if_stop=None, if_state=None, **fields):
        with self._notifications:
            with self._condition:
                if (token is not None and token is not self._token
                        or if_stop is not None and self._status["stopId"] != if_stop
                        or if_state is not None and self._status["state"] != if_state):
                    return
                stop = uuid.uuid4().hex if state == "stopped" else None
                result = {"state": state, "stopId": stop, "reason": reason, "threadId": thread, **fields}
                if result == self._status:
                    return
                self._status = result
                self._frames.clear()
                self._variables.clear()
                self._condition.notify_all()
            try:
                self._on_event(self.status())
            except Exception:
                # A subscriber failure cannot strand the debuggee or stop DAP reads.
                pass

    def _event(self, token, event, body):
        with self._condition:
            if token is not self._token:
                return
            state = self._status["state"]
        if event == "initialized":
            with self._condition:
                if token is self._token:
                    self._initialized = True
                    self._condition.notify_all()
        elif event == "process":
            pid = body.get("systemProcessId")
            if body.get("isLocalProcess") is False or pid is not None and pid != self.pid:
                self._publish("error", "targetChanged", token=token)
                raise ValueError("Unexpected DAP process")
        elif event == "breakpoint" and body.get("reason") == "changed":
            breakpoint = body.get("breakpoint")
            if type(breakpoint) is dict and _int(breakpoint.get("id"), 0, MAX_DAP_ID):
                update = self._breakpoint_result(breakpoint)
                if _int(breakpoint.get("line"), 1, 10**7):
                    update["resolvedLine"] = breakpoint["line"]
                with self._condition:
                    if token is self._token:
                        if len(self._breakpoint_updates) >= MAX_BREAKPOINTS * 2:
                            self._breakpoint_updates.clear()
                        self._breakpoint_updates[breakpoint["id"]] = update
        elif event == "stopped" and state in {"attaching", "running", "stopped"}:
            reason = body.get("reason")
            reason = reason if type(reason) is str and reason in REASONS else "unknown"
            thread = body.get("threadId")
            thread = thread if _int(thread, 1, MAX_DAP_ID) else None
            fields = {}
            description = body.get("description")
            if type(description) is str and reason == "exception":
                signal = SIGNAL.search(description[:160])
                exception = MACH_EXCEPTION.search(description[:160])
                if exception:
                    fields["exception"] = exception.group()
            else:
                signal = None
            with self._condition:
                if token is not self._token:
                    return
                intent, self._stop_intent = self._stop_intent, None
            if signal and signal.group() == "SIGSTOP" and intent is not None:
                reason = intent
            elif signal:
                fields["signal"] = signal.group()
            hits = body.get("hitBreakpointIds")
            if type(hits) is list:
                fields["hitBreakpointIds"] = [hit for hit in hits[:MAX_RESULTS] if _int(hit, 0, MAX_DAP_ID)]
            self._publish("stopped", reason, thread, token=token, **fields)
        elif event == "continued" and state in {"attaching", "stopped"}:
            self._publish("running", token=token)
        elif event == "exited" and state != "error":
            code = body.get("exitCode")
            fields = {"exitCode": code} if _int(code, -2**31, 2**31 - 1) else {}
            self._publish("exited", token=token, **fields)
        elif event == "terminated" and state not in {"exited", "error"}:
            self._publish("exited", token=token)

    def _adapter_closed(self, token):
        if self.status()["state"] not in {"error", "exited"}:
            self._publish("error", "adapterClosed", token=token)

    def _check_identity(self):
        if _identity(self.pid, self.executable) != self._identity:
            raise SessionError("DEBUGGER_TARGET_CHANGED", "The expected Debug process changed.", 3)

    def _path(self, raw, *, require_file=False):
        try:
            path = (self.project / raw).resolve()
            relative = path.relative_to(self.project).as_posix()
            if relative != "." and len(relative) <= 1024 and all(c.isprintable() for c in relative):
                if not require_file or path.is_file():
                    return path, relative
        except (OSError, ValueError, RuntimeError):
            pass
        if require_file:
            raise invalid("breakpoint path")
        return None, None

    def _breakpoint_plan(self, breakpoints):
        sources, functions = {}, []
        for item in breakpoints:
            if "symbol" in item:
                if item["symbol"] not in functions:
                    functions.append(item["symbol"])
            else:
                path, relative = self._path(item["path"], require_file=True)
                lines = sources.setdefault((path, relative), [])
                if item["line"] not in lines:
                    lines.append(item["line"])
        return sources, tuple(functions)

    def _request(self, command, arguments, deadline):
        return self._adapter.request(command, arguments, deadline)

    def _install_breakpoints(self, plan, deadline):
        sources, functions = plan
        results = []
        for path, relative in dict.fromkeys([*self._sources, *sources]):
            lines = sources.get((path, relative), [])
            body = self._request("setBreakpoints", {
                "source": {"path": str(path)}, "breakpoints": [{"line": line} for line in lines],
            }, deadline)
            records = _records(body, "breakpoints")
            for index, line in enumerate(lines):
                record = records[index] if index < len(records) else {}
                results.append(self._breakpoint_result(record, path=relative, line=line))
        if self._functions or functions:
            body = self._request("setFunctionBreakpoints", {
                "breakpoints": [{"name": name} for name in functions],
            }, deadline)
            records = _records(body, "breakpoints")
            for index, symbol in enumerate(functions):
                record = records[index] if index < len(records) else {}
                results.append(self._breakpoint_result(record, symbol=symbol))
        self._sources, self._functions, self._breakpoints = sources, functions, results

    @staticmethod
    def _breakpoint_result(record, **details):
        result = {**details, "verified": record.get("verified") is True}
        if _int(record.get("id"), 0, MAX_DAP_ID):
            result["id"] = record["id"]
        if "line" in details and _int(record.get("line"), 1, 10**7):
            result["resolvedLine"] = record["line"]
        return result

    def _wait_for_initialized(self, adapter, sequence, deadline):
        with self._condition:
            while not self._initialized:
                reply = adapter.peek(sequence)
                if (reply and reply.get("success") is not True) or self._status["state"] == "error":
                    adapter.receive(sequence, "attach", deadline)
                    raise SessionError("DEBUGGER_REQUEST_FAILED", "LLDB could not initialize the target.", 3)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise timeout_error()
                self._condition.wait(min(remaining, 0.05))

    def _attach(self, params):
        if self._adapter is not None:
            raise SessionError("DEBUGGER_ALREADY_ATTACHED", "Detach the current adapter before attaching again.")
        plan = self._breakpoint_plan(params.get("breakpoints", []))
        self._check_identity()
        self._initialized = False
        token = object()
        started = time.monotonic()
        phase = "initialization"
        deadline = started + ATTACH_TIMEOUT
        self._token = token
        self._publish("attaching")
        try:
            adapter = Adapter(lambda event, body: self._event(token, event, body),
                              lambda: self._adapter_closed(token))
            self._adapter = adapter
            adapter.start()
            initialize = self._request("initialize", {
                "adapterID": "lldb-dap", "clientID": "apploop", "pathFormat": "path",
                "linesStartAt1": True, "columnsStartAt1": True, "supportsRunInTerminalRequest": False,
                "supportsVariablePaging": True, "sourceInitFile": False,
            }, deadline)
            self._check_identity()
            stop = params.get("stopOnEntry", False)
            self._stop_intent = "entry" if stop else None
            # simctl has already started the exact PID, including when waiting for a debugger.
            # DAP waitFor would search for a future process and is deliberately disabled.
            phase = "target attachment"
            sequence = adapter.send("attach", {
                "pid": self.pid, "program": str(self.executable), "stopOnEntry": stop,
                "waitFor": False, "timeout": ATTACH_TIMEOUT - 2, "enableAutoVariableSummaries": False,
                "enableSyntheticChildDebugging": False, "displayExtendedBacktrace": False,
                "initCommands": ["settings set target.load-script-from-symbol-file false",
                                 "settings set target.enable-synthetic-value false"],
            }, deadline)
            try:
                self._wait_for_initialized(adapter, sequence, deadline)
                self._check_identity()
                phase = "breakpoint resolution"
                self._install_breakpoints(plan, deadline)
                phase = "target configuration"
                if initialize.get("supportsConfigurationDoneRequest") is not True:
                    raise SessionError("DEBUGGER_UNAVAILABLE", "LLDB does not support session configuration.", 3)
                self._request("configurationDone", {}, deadline)
                adapter.receive(sequence, "attach", deadline)
                if stop:
                    phase = "entry stop"
                    self._wait_for_stop(deadline)
                else:
                    self._publish("running", if_state="attaching")
            finally:
                adapter.cancel(sequence)
            return {**self._with_breakpoints(), "attachMs": int((time.monotonic() - started) * 1000)}
        except SessionError as error:
            self._close_adapter()
            self._publish("error", "attachFailed")
            if error.code == "DEBUGGER_TIMEOUT":
                raise SessionError(error.code, f"LLDB timed out during {phase}.", 3) from None
            raise

    def _wait_for_stop(self, deadline):
        with self._condition:
            while self._status["state"] in {"attaching", "running"}:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise timeout_error()
                self._condition.wait(remaining)
            if self._status["state"] == "error":
                raise SessionError("DEBUGGER_UNAVAILABLE", "The LLDB adapter connection closed.", 3)

    def _with_breakpoints(self):
        with self._condition:
            breakpoints = []
            for item in self._breakpoints:
                update = self._breakpoint_updates.get(item.get("id"), {})
                if "symbol" in item:
                    update = {field: value for field, value in update.items() if field != "resolvedLine"}
                breakpoints.append({**item, **update})
            return {**self.status(), "breakpoints": breakpoints}

    def _resume_detached(self):
        """Recover only our own untraced SSTOP left behind by simctl's startup suspend."""
        if sys.platform != "darwin":
            return
        try:
            info = _BsdInfo()
            size = ctypes.sizeof(info)
            lib = ctypes.CDLL("/usr/lib/libproc.dylib")
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                        ctypes.c_void_p, ctypes.c_int]
            if (lib.proc_pidinfo(self.pid, 3, 0, ctypes.byref(info), size) == size
                    and info.pid == self.pid and info.uid == os.geteuid()
                    and (info.start_seconds, info.start_micros) == self._identity
                    and info.status == 4 and not info.flags & 6):  # SSTOP, neither TRACED nor INEXIT
                self._check_identity()
                os.kill(self.pid, signal.SIGCONT)
        except (OSError, SessionError):
            # Exiting while detaching is a normal race. The worker diagnoses it.
            return

    def _close_adapter(self, *, strict=False):
        with self._condition:
            self._token = None
            self._stop_intent = None
            self._breakpoint_updates.clear()
        adapter, self._adapter = self._adapter, None
        error = None
        if adapter is not None:
            try:
                adapter.request("disconnect", {"terminateDebuggee": False, "suspendDebuggee": False},
                                time.monotonic() + CLEANUP_TIMEOUT)
            except SessionError as caught:
                error = caught
            finally:
                adapter.close()
                self._resume_detached()
        self._sources, self._functions, self._breakpoints = {}, (), []
        if strict and error is not None:
            raise error

    def close(self):
        with self._operations:
            if not self._closed:
                self._closed = True
                self._close_adapter()
                self._publish("detached")

    def _require_stop(self, stop_id):
        state = self.status()
        if state["state"] != "stopped" or stop_id != state["stopId"]:
            raise SessionError("DEBUGGER_STALE_STOP", "The debugger stop is no longer current.")
        return state

    def _threads(self, deadline):
        body = self._request("threads", {}, deadline)
        return [{"id": item["id"]} for item in _records(body, "threads") if _int(item.get("id"), 1, MAX_DAP_ID)]

    def _thread(self, params, state, deadline):
        default = state["threadId"]
        thread = params.get("threadId", default)
        if thread is not None and thread == default:
            return thread
        threads = self._threads(deadline)
        if thread is None and threads:
            return threads[0]["id"]
        if any(item["id"] == thread for item in threads):
            return thread
        raise SessionError("DEBUGGER_THREAD_UNAVAILABLE", "The requested thread is unavailable.")

    def _stack(self, thread, params, deadline):
        body = self._request("stackTrace", {
            "threadId": thread, "startFrame": params.get("startFrame", 0), "levels": params.get("levels", 16),
        }, deadline)
        result = []
        for item in _records(body, "stackFrames", params.get("levels", 16)):
            frame_id = item.get("id")
            if not _int(frame_id, 0, MAX_DAP_ID):
                continue
            frame = {"id": frame_id, "name": _display(item.get("name"))}
            source = item.get("source")
            if type(source) is dict and type(source.get("path")) is str and len(source["path"]) <= 4096:
                _, relative = self._path(source["path"])
                if relative:
                    frame["path"] = relative
                    for field in ("line", "column"):
                        if _int(item.get(field), 1, 10**7):
                            frame[field] = item[field]
            result.append(frame)
        return result

    def _scopes(self, frame, deadline):
        body = self._request("scopes", {"frameId": frame}, deadline)
        scopes = []
        for item in _records(body, "scopes"):
            reference = item.get("variablesReference")
            if not _int(reference, 1, MAX_DAP_ID):
                continue
            if item.get("presentationHint") in ("locals", "arguments") or item.get("name") in ("Locals", "Arguments"):
                scopes.append({"name": "Arguments" if item.get("name") == "Arguments" else "Locals",
                               "variablesReference": reference})
        return scopes

    def _inspect(self, operation, params, state, deadline):
        stop_id = state["stopId"]
        if operation == "threads":
            key, result = "threads", self._threads(deadline)
        elif operation == "stack":
            thread = self._thread(params, state, deadline)
            key, result = "frames", self._stack(thread, params, deadline)
        elif operation == "scopes":
            if params["frameId"] not in self._frames:
                raise SessionError("DEBUGGER_STALE_REFERENCE", "Query the current stack before requesting scopes.")
            key, result = "scopes", self._scopes(params["frameId"], deadline)
        else:
            reference = params["variablesReference"]
            if reference not in self._variables:
                raise SessionError("DEBUGGER_STALE_REFERENCE", "Query the current scopes before requesting variables.")
            count = params.get("count", MAX_RESULTS)
            body = self._request("variables", {
                "variablesReference": reference, "start": params.get("start", 0), "count": count,
            }, deadline)
            key, result = "variables", [_variable(record) for record in _records(body, "variables", count)]
        with self._condition:
            self._require_stop(stop_id)
            if operation == "stack":
                if len(self._frames) + len(result) > MAX_STOP_REFERENCES:
                    self._frames.clear()
                self._frames.update(item["id"] for item in result)
            elif operation == "scopes":
                if len(self._variables) + len(result) > MAX_STOP_REFERENCES:
                    self._variables.clear()
                self._variables.update(item["variablesReference"] for item in result)
            return {**self.status(), key: result}

    def _invoke(self, operation, params, deadline):
        if operation == "attach":
            return self._attach(params)
        if operation == "detach":
            try:
                self._close_adapter(strict=self.status()["state"] in {"running", "stopped"})
            except SessionError:
                self._publish("error", "detachFailed")
                raise
            self._publish("detached")
            return self.status()
        if operation == "breakpoints" and "breakpoints" not in params:
            return self._with_breakpoints()
        if self.status()["state"] not in {"running", "stopped"}:
            if "stopId" in params:
                self._require_stop(params["stopId"])
            raise SessionError("DEBUGGER_NOT_ATTACHED", "No live LLDB attachment is available.")
        if operation == "breakpoints":
            plan = self._breakpoint_plan(params["breakpoints"])
            try:
                self._install_breakpoints(plan, deadline)
            except SessionError:
                self._close_adapter()
                self._publish("error", "breakpointsFailed")
                raise
            return self._with_breakpoints()
        if operation == "pause":
            if self.status()["state"] == "running":
                # LLDB suspends the whole process and ignores the DAP thread selection for pause.
                with self._condition:
                    self._stop_intent = "pause"
                try:
                    self._request("pause", {"threadId": 0}, deadline)
                    self._wait_for_stop(deadline)
                finally:
                    with self._condition:
                        self._stop_intent = None
            return self.status()
        state = self._require_stop(params["stopId"])
        if operation in {"threads", "stack", "scopes", "variables"}:
            return self._inspect(operation, params, state, deadline)
        thread = self._thread(params, state, deadline)
        self._require_stop(params["stopId"])
        self._request(operation, {"threadId": thread}, deadline)
        self._publish("running", if_stop=state["stopId"])
        return self.status()

    def invoke(self, operation: str, params: dict) -> dict:
        validate(operation, params)
        if operation == "status":
            return self.status()
        with self._operations:
            if self._closed and operation != "detach":
                raise SessionError("DEBUGGER_NOT_ATTACHED", "The debugger was closed.")
            try:
                return self._invoke(operation, params, time.monotonic() + REQUEST_TIMEOUT)
            except SessionError as error:
                if self._adapter is not None and error.code in {"DEBUGGER_TIMEOUT", "DEBUGGER_UNAVAILABLE"}:
                    self._close_adapter()
                    self._publish("error", "timeout" if error.code == "DEBUGGER_TIMEOUT" else "adapterClosed")
                raise

    def local_command(self, command: str) -> dict:
        """Execute a read-only native command after the worker authorizes a local caller."""
        if type(command) is not str or command not in LOCAL_COMMANDS:
            raise SessionError("DEBUGGER_COMMAND_FORBIDDEN", "The native debugger command is not allowed.", 3)
        return self._local_repl(command, stop_id=None)

    def local_expression(self, expression: str, stop_id: str) -> dict:
        """Private terminal path, deliberately absent from invoke() and the tool schema."""
        if type(stop_id) is not str or not STOP_ID.fullmatch(stop_id):
            raise invalid("stopId")
        return self._local_repl("expression -- " + validate_local_expression(expression), stop_id)

    def _local_repl(self, command, stop_id):
        with self._operations:
            state = self._require_stop(stop_id if stop_id is not None else self.status()["stopId"])
            if stop_id is not None:
                # A side effect can invalidate previous stack and variable references.
                with self._condition:
                    self._frames.clear()
                    self._variables.clear()
            try:
                result = self._request("evaluate", {"expression": chr(96) + command, "context": "repl"},
                                       time.monotonic() + REQUEST_TIMEOUT)
            except SessionError as exc:
                if exc.code == "DEBUGGER_TIMEOUT":
                    self._close_adapter()
                    self._publish("error", "timeout")
                raise
            self._require_stop(state["stopId"])
            output = result.get("result")
            return {**state, "output": output[:8192] if type(output) is str else ""}

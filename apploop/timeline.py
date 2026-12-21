"""Bounded, lease-local evidence from the worker and its RuntimeKit stream."""

from collections import deque
from copy import deepcopy
import json
import os
from pathlib import Path
import re
from threading import Condition, Thread
import time
from uuid import uuid4

from .runtime_contract import ENDPOINTS, OPERATIONS, _safe
from .session_protocol import MEDIA_MESSAGES, SESSION_ID, SessionError, invalid, open_private, private_directory
from .ui_checks import LAYOUT_CHECKS


CHECKPOINT = "timeline.json"
_VERSION = 1
_FLUSH_SECONDS = 0.5
_WINDOW_MS = 30_000
_RETAIN_MS = 300_000
_TAIL_MS = 2_000
_HISTORY_LIMIT = 8192
_HISTORY_BYTES = 4 * 1024 * 1024
_FILE_BYTES = 2 * _HISTORY_BYTES + 256 * 1024
_PAGE_BYTES = 256 * 1024
_PAGE_LIMIT = 200
_MAX_SEQUENCE = 2**53 - 1
_UNKNOWN = object()
_ACTIONS = set("tap tapPoint swipe runtime gallery source pencil gatt snapshot debug review handoff start stop install".split())
_LIFECYCLE = set("starting running stopping stopped error exited disconnected stale connected reconnected".split())
_DISCONNECT_REASONS = {"peerClosed", "ioError", "protocol", "idleTimeout"}
_DEBUG_EVENTS = set("debugger.stopped debugger.running debugger.attached debugger.detached debugger.exited "
                    "debugger.attaching debugger.error debugger.native".split())
_STOP_REASONS = set("pause breakpoint exception signal step entry unknown".split())
_DEBUG_OPERATIONS = set("launch attach breakpoint breakpoints continue pause step next step-in step-out stepIn stepOut "
                        "stack variables detach status".split())
_SYMBOL = r"[A-Za-z_][A-Za-z0-9_.-]{0,63}"
_RESOURCE_ID = re.compile(rf"{_SYMBOL}:id/({_SYMBOL})")
_PRIVATE_NAMES = {"key", "nonce", "account", "user", "identity", "alias", "pin", "otp", "authorization"}
_CODES = set(MEDIA_MESSAGES) | set("""
    ACTION_FAILED APP_CRASHED APP_EXITED ANDROID_ASSERTION_FAILED ANDROID_COMMAND_TIMEOUT
    ANDROID_DEVICE_UNAVAILABLE ANDROID_RUNTIME_BUSY ANDROID_RUNTIME_INVALID_PACKET
    ANDROID_RUNTIME_REQUEST_CONFLICT ANDROID_RUNTIME_TIMEOUT ANDROID_RUNTIME_UNAVAILABLE
    ANDROID_RUNTIME_UNCONFIRMED ANDROID_STREAM_EXPIRED ANDROID_STREAM_UNAVAILABLE
    ANDROID_TAP_FAILED ANDROID_TAP_TARGET_UNAVAILABLE ANDROID_UI_UNAVAILABLE
    ASSERTION_FAILED BRIDGE_REJECTED BRIDGE_TIMEOUT
    BRIDGE_UNAVAILABLE BUILD_FAILED CANCELLED CONTROL_FAILED CONTROL_INTERRUPTED
    DEVICE_UNAVAILABLE INVALID_ARGUMENTS INVALID_SNAPSHOT LAUNCH_FAILED
    MISSING_CAPABILITY PROCESS_EXITED REQUEST_CONFLICT RUNTIME_REJECTED RUNTIME_TIMEOUT
    RUNTIME_UNAVAILABLE SDK_BUSY SDK_CAPACITY SDK_DUPLICATE_REQUEST SDK_NO_RECEIPT
    SDK_STALE SDK_STORAGE_IN_USE SDK_UNAVAILABLE SESSION_ERROR SESSION_NOT_RUNNING
    SOURCE_UNAVAILABLE TARGET_NOT_FOUND UI_UNAVAILABLE UNKNOWN_ACTION UNKNOWN_ENDPOINT
    WORKER_ERROR WORKER_LOST DEBUGGER_FAILED DEBUGGER_UNAVAILABLE DEBUGGER_STOPPED DEBUGGER_BUSY
""".split())
_FREEZE_PRIORITY = {"APP_CRASHED": 3, "APP_EXITED": 2, "PROCESS_EXITED": 2}
_PERSISTENCE_LOGS = {
    "storage.save.succeeded": "persistence",
    "storage.save.failed": "persistence",
    "storage.readback": "readback",
}


def _object(value):
    return value if type(value) is dict else {}


def _choice(value, choices, fallback=None):
    return value if type(value) is str and value in choices else fallback


def _integer(value, start=0):
    return type(value) is int and start <= value <= _MAX_SEQUENCE


def _identity(value):
    return type(value) is str and SESSION_ID.fullmatch(value) is not None


def _symbol(value):
    return (_safe(value) and re.fullmatch(_SYMBOL, value) is not None
            and value.lower() not in _PRIVATE_NAMES)


def _code(value):
    return _choice(value, _CODES, "UNKNOWN")


def _target(value):
    if _symbol(value):
        return value
    resource = _RESOURCE_ID.fullmatch(value) if type(value) is str and len(value) <= 132 else None
    if resource and _symbol(value.split(":", 1)[0]) and _symbol(resource[1]):
        return value
    return None


def _action_fields(action, raw):
    raw = _object(raw)
    fields = {}
    if action in ("tap", "snapshot"):
        for key in ("target", "resourceId"):
            value = _target(raw.get(key))
            if value is not None:
                fields[key] = value
        if action == "snapshot":
            check = _choice(raw.get("check"), LAYOUT_CHECKS)
            if check:
                fields["check"] = check
    elif action in ("tapPoint", "swipe"):
        for key in ("x", "y", "endX", "endY"):
            value = raw.get(key)
            if type(value) in (int, float) and 0 <= value <= 1:
                fields[key + "Permille"] = round(value * 1000)
    elif action in OPERATIONS:
        operation = _choice(raw.get("operation"), OPERATIONS[action])
        if operation:
            fields["operation"] = operation
        params = _object(raw.get("params"))
        key = {"perform": "name", "mock": "endpoint"}.get(operation)
        if key and _symbol(params.get(key)):
            fields[key] = params[key]
        if operation == "mock":
            outcome = _choice(params.get("outcome"), (*ENDPOINTS, "clear"))
            if outcome:
                fields["outcome"] = outcome
    elif action == "pencil":
        value = _choice(raw.get("action"), ("stroke", "clear", "undo", "status"))
        if value:
            fields["operation"] = value
    elif action == "source":
        for key in ("camera", "microphone"):
            value = _choice(raw.get(key), ("off", "synthetic", "device"))
            if value:
                fields[key] = value
    elif action == "debug":
        value = _choice(raw.get("operation"), _DEBUG_OPERATIONS)
        if value:
            fields["operation"] = value
    return fields


def _section_diff(previous, current):
    delta = {}
    for key in sorted(previous.keys() | current.keys()):
        before, after = previous.get(key, _UNKNOWN), current.get(key, _UNKNOWN)
        if type(before) is type(after) and before == after:
            continue
        delta[key] = {}
        if before is not _UNKNOWN:
            delta[key]["before"] = before
        if after is not _UNKNOWN:
            delta[key]["after"] = after
    return delta


def _state(snapshot):
    storage = {}
    for key, value in _object(snapshot.get("storage")).items():
        if _symbol(key) and (type(value) is bool or _integer(value, -_MAX_SEQUENCE)):
            storage[key] = value
        if len(storage) == 64:
            break
    network = {}
    for key, entry in _object(snapshot.get("network")).items():
        if _symbol(key) and type(entry) is dict and all(_integer(entry.get(n)) for n in ("hits", "misses")):
            network[key] = {"hits": entry["hits"], "misses": entry["misses"],
                            "outcome": _choice(entry.get("outcome"), ENDPOINTS)}
        if len(network) == 64:
            break
    route = snapshot.get("route")
    status = _choice(_object(snapshot.get("login")).get("status"),
                     ("signed-out", "signed-in", "expired", "unknown"), "unknown")
    return {"route": {"id": route if _symbol(route) else None}, "login": {"status": status},
            "storage": storage, "network": network}


def _empty():
    return {"version": _VERSION, "cursor": 0, "floor": 0, "lostAt": None, "loss": False,
            "latest": {}, "retired": [], "incident": None, "events": []}


def _invalid_number(_value):
    raise ValueError


def _load(directory):
    data = _empty()
    try:
        private_directory(directory)
        fd = open_private(directory / CHECKPOINT)
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(_FILE_BYTES + 1)
        if len(raw) > _FILE_BYTES:
            raise ValueError
        data = json.loads(raw, parse_float=_invalid_number, parse_constant=_invalid_number)
        if (type(data) is not dict or data.keys() != _empty().keys()
                or data["version"] != _VERSION or not _integer(data["cursor"])
                or not _integer(data["floor"]) or data["floor"] > data["cursor"]
                or type(data["latest"]) is not dict or type(data["retired"]) is not list
                or type(data["events"]) is not list or len(data["events"]) > _HISTORY_LIMIT
                or type(data["loss"]) is not bool
                or (data["lostAt"] is not None and not _integer(data["lostAt"]))):
            raise ValueError
        latest = data["latest"]
        if latest and (not _identity(latest.get("processInstance")) or not _integer(latest.get("runtimeSeq"), 1)
                       or not _integer(latest.get("logSeq"), -1) or type(latest.get("state")) is not dict
                       or any(type(value) is not dict for value in latest["state"].values())):
            raise ValueError
        if len(data["retired"]) > 32 or not all(_identity(item) for item in data["retired"]):
            raise ValueError
        _check_events(data["events"], data["floor"], data["cursor"])
        incident = data["incident"]
        if incident is not None:
            if (type(incident) is not dict or not _integer(incident.get("cursor"), 1)
                    or not _integer(incident.get("after")) or not _integer(incident.get("ts"))
                    or type(incident.get("events")) is not list or len(incident["events"]) > _HISTORY_LIMIT
                    or not _integer(incident.get("since")) or type(incident.get("gap")) is not bool
                    or incident.get("reason") not in _CODES | {"UNKNOWN"}):
                raise ValueError
            _check_events(incident["events"], incident["after"], incident["cursor"])
    except FileNotFoundError:
        return _empty(), "missing"
    except (OSError, SessionError, ValueError, TypeError, RecursionError):
        data = _empty()
        data["loss"] = True
        return data, "unavailable"
    return data, "ready"


def _check_events(events, after, last):
    for row in events:
        if (type(row) is not dict or not _integer(row.get("cursor"), after + 1) or row["cursor"] > last
                or not _integer(row.get("ts")) or type(row.get("kind")) is not str):
            raise ValueError
        kind = row["kind"]
        if kind == "action.started" and (not _identity(row.get("actionId")) or "action" not in row):
            raise ValueError
        if kind == "runtime.changed" and type(row.get("changes")) is not dict:
            raise ValueError
        if kind == "runtime.log" and not _symbol(row.get("event")):
            raise ValueError
        after = row["cursor"]


def _write(directory, data):
    private_directory(directory, create=True)
    path = directory / CHECKPOINT
    pending = directory / ("." + CHECKPOINT + ".tmp")
    try:
        pending.unlink(missing_ok=True)
        fd = open_private(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(data, separators=(",", ":"), allow_nan=False).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        pending.unlink(missing_ok=True)


def _now():
    return time.time_ns() // 1_000_000


def _size(item):
    return len(json.dumps(item, allow_nan=False)) + 2


class Timeline:
    """Thread-safe writes and immediate in-process reads. Persist on one background thread."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        data, self._persistence = _load(self.directory)
        self._events = deque((event, _size(event)) for event in data["events"])
        self._size = sum(size for _, size in self._events)
        self._actions = {event["actionId"]: event for event in data["events"]
                         if event["kind"] == "action.started" and _identity(event.get("actionId"))}
        self._finished = {event["actionId"] for event in data["events"] if event["kind"] == "action.finished"
                          and _identity(event.get("actionId")) and event["actionId"] in self._actions}
        self._cursor, self._floor, self._lost_at = data["cursor"], data["floor"], data["lostAt"]
        self._loss = data["loss"]
        self._latest = data["latest"]
        self._retired = deque(data["retired"], maxlen=32)
        self._incident = data["incident"]
        self._changed = Condition()
        self._closed = self._dirty = self._urgent = self._writing = False
        self._writer = Thread(target=self._run_writer, name="apploop-timeline", daemon=True)
        self._writer.start()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._writer.join()

    def _mark_dirty(self, *, urgent=False):
        if not self._dirty or urgent:
            self._changed.notify()
        self._dirty = True
        self._urgent |= urgent

    def _state_for_read(self):
        return {"version": _VERSION, "cursor": self._cursor, "floor": self._floor,
                "lostAt": self._lost_at, "loss": self._loss, "latest": self._latest,
                "retired": list(self._retired), "incident": self._incident,
                "events": [event for event, _ in self._events]}

    def _run_writer(self):
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._dirty or self._closed)
                if not self._dirty:
                    return
                self._changed.wait_for(lambda: self._urgent or self._closed, _FLUSH_SECONDS)
                data = self._state_for_read()
                self._dirty = self._urgent = False
                self._writing = True
            try:
                _write(self.directory, data)
            except (OSError, SessionError, ValueError, RecursionError):
                with self._changed:
                    self._persistence = "unavailable"
                    self._writing = False
                    if self._closed:
                        return
                    self._dirty = True
            else:
                with self._changed:
                    self._persistence = "ready"
                    self._writing = False

    def _append(self, kind, **fields):
        self._cursor += 1
        now = _now()
        row = {"cursor": self._cursor, "ts": now, "kind": kind, **fields}
        size = _size(row)
        self._events.append((row, size))
        self._size += size
        while self._events and (len(self._events) > _HISTORY_LIMIT or self._size > _HISTORY_BYTES
                                or self._events[0][0]["ts"] < now - _RETAIN_MS):
            old, size = self._events.popleft()
            self._size -= size
            self._floor = old["cursor"]
            self._lost_at = old["ts"]
            if old["kind"] == "action.started":
                self._actions.pop(old["actionId"], None)
                self._finished.discard(old["actionId"])
        self._mark_dirty()
        return row

    def _position(self):
        return {key: self._latest[key] for key in ("processInstance", "runtimeSeq") if key in self._latest}

    def begin(self, action: str, args: dict) -> str:
        action_id = uuid4().hex
        name = _choice(action, _ACTIONS, "unknown")
        fields = _action_fields(name, args)
        with self._changed:
            if not self._closed:
                row = self._append("action.started", actionId=action_id, action=name, args=fields, **self._position())
                self._actions[action_id] = row
        return action_id

    def finish(self, action_id, *, ok: bool, code=None):
        if not _identity(action_id) or type(ok) is not bool:
            return
        with self._changed:
            if self._closed or action_id not in self._actions or action_id in self._finished:
                return
            fields = {} if ok else {"code": _code(code)}
            self._append("action.finished", actionId=action_id, ok=ok, **fields, **self._position())
            if action_id in self._actions:
                self._finished.add(action_id)
            if not ok and code != "DEBUGGER_STOPPED":
                self._freeze(fields["code"])

    def observe(self, seq: int, process_instance: str, snapshot: dict, *, gap=False):
        if not _integer(seq, 1) or not _identity(process_instance) or type(snapshot) is not dict:
            return
        state = _state(snapshot)
        with self._changed:
            if self._closed or process_instance in self._retired:
                return
            previous = self._latest
            prior_instance = previous.get("processInstance")
            prior_seq = previous.get("runtimeSeq", 0)
            changed_process = prior_instance is not None and process_instance != prior_instance
            if changed_process:
                self._retired.append(prior_instance)
                prior_seq = 0
            if seq <= prior_seq:
                return

            position = {"processInstance": process_instance, "runtimeSeq": seq}
            baseline = prior_seq == 0
            if changed_process:
                self._append("runtime.process-changed", previousProcessInstance=prior_instance, **position)
            if gap or seq > prior_seq + 1:
                fields = {"reason": "reconnect" if gap else "sequence"}
                if seq > prior_seq + 1:
                    fields.update({"fromSeq": prior_seq + 1, "throughSeq": seq - 1})
                self._append("runtime.gap", **fields, **position)
                baseline = True
            if baseline:
                self._append("runtime.baseline", state=state, **position)
            else:
                delta = {}
                for key, values in state.items():
                    changes = _section_diff(previous["state"].get(key, {}), values)
                    if changes:
                        delta[key] = changes
                if delta:
                    self._append("runtime.changed", changes=delta, **position)
            logs = snapshot.get("logs")
            log_seq = -1 if changed_process else previous.get("logSeq", -1)
            for log in logs[:100] if type(logs) is list else ():
                log = _object(log)
                number, name, level = log.get("sequence"), log.get("event"), log.get("level")
                if not _integer(number) or number <= log_seq or not _symbol(name):
                    continue
                next_log = max(1, log_seq + 1)
                if number > next_log:
                    self._append("runtime.log-gap", fromLogSeq=next_log, throughLogSeq=number - 1, **position)
                fields = {}
                trace = log.get("traceId")
                if _identity(trace) and trace in self._actions:
                    fields["traceId"] = "trace-" + trace
                values = _object(log.get("fields"))
                if name in ("network.request.started", "network.request.completed"):
                    if _symbol(values.get("endpoint")):
                        fields["endpoint"] = values["endpoint"]
                    if _choice(values.get("statusClass"), ("1xx", "2xx", "3xx", "4xx", "5xx", "none")):
                        fields["statusClass"] = values["statusClass"]
                    for key, limit in (("latencyMs", 3600000), ("retries", 100)):
                        if _integer(values.get(key)) and values[key] <= limit:
                            fields[key] = values[key]
                    for key in ("cancelled", "mockMatched"):
                        if type(values.get(key)) is bool:
                            fields[key] = values[key]
                if name in _PERSISTENCE_LOGS:
                    if _symbol(values.get("storageKey")):
                        fields["storageKey"] = values["storageKey"]
                    if type(values.get("matched")) is bool:
                        fields["matched"] = values["matched"]
                self._append("runtime.log", logSeq=number, event=name,
                             level=_choice(level, ("info", "warning", "error"), "unknown"), **fields, **position)
                log_seq = number
            self._latest = {**position, "state": state, "logSeq": log_seq}
            self._mark_dirty()

    def runtime_disconnected(self, reason: str, awaiting_receipt: bool):
        if _choice(reason, _DISCONNECT_REASONS) is None or type(awaiting_receipt) is not bool:
            return
        with self._changed:
            if not self._closed:
                self._append("runtime.disconnected", reason=reason, awaitingReceipt=awaiting_receipt,
                             **self._position())

    def event(self, kind: str, data: dict):
        if type(kind) is not str or kind not in _DEBUG_EVENTS | {"lifecycle"}:
            return
        data = _object(data)
        fields = {}
        if kind == "lifecycle":
            fields["state"] = _choice(data.get("state"), _LIFECYCLE, "unknown")
            if "code" in data:
                fields["code"] = _code(data["code"])
        elif kind == "debugger.stopped":
            fields["reason"] = _choice(data.get("reason"), _STOP_REASONS, "unknown")
        elif kind == "debugger.native":
            fields["operation"] = _choice(data.get("operation"), ("inspect", "expression"), "unknown")
        if kind in _DEBUG_EVENTS:
            stop_id = data.get("stopId")
            if _identity(stop_id) or _integer(stop_id):
                fields["stopId"] = stop_id
        instance = data.get("processInstance")
        action_id = data.get("actionId")
        with self._changed:
            if self._closed:
                return
            position = self._position()
            if _identity(instance) and instance != position.get("processInstance"):
                position = {"processInstance": instance}
            if _identity(action_id) and action_id in self._actions:
                fields["actionId"] = action_id
            self._append(kind, **fields, **position)

    def _freeze(self, reason):
        existing = self._incident
        position = self._position()
        instance = position.get("processInstance")
        if existing:
            same_process = existing.get("processInstance") == instance
            old_reason = existing["reason"]
            if _FREEZE_PRIORITY.get(old_reason, 0) > _FREEZE_PRIORITY.get(reason, 0):
                return
            if same_process and old_reason == reason and existing["cursor"] == self._cursor:
                return
            # Time spent inspecting an exception must not age the triggering
            # action out of the incident. A later user operation starts a new episode.
            if (same_process and old_reason == "DEBUGGER_STOPPED" and reason == "APP_EXITED"
                    and not any(row["cursor"] > existing["cursor"] and row["kind"] == "action.started"
                                and row.get("action") != "debug" for row, _ in self._events)):
                self._incident = {**existing, "reason": reason}
                self._mark_dirty(urgent=True)
                return
            if same_process and old_reason in ("APP_EXITED", "PROCESS_EXITED") and reason == "APP_CRASHED":
                confirmation = self._append("incident.confirmed", reason=reason, **position)
                self._incident = {**existing, "reason": reason, "confirmedAt": confirmation["ts"]}
                self._mark_dirty(urgent=True)
                return
        marker = self._append("incident.frozen", reason=reason, **position)
        since = max(0, marker["ts"] - _WINDOW_MS)
        events = [event for event, _ in self._events if event["ts"] >= since]
        after = events[0]["cursor"] - 1 if events else self._floor
        overflow = self._lost_at is not None and self._lost_at >= since
        loss = self._loss or overflow or any(
            event["kind"] in ("runtime.gap", "runtime.log-gap") for event in events)
        self._incident = {"reason": reason, "ts": marker["ts"], "since": since, "after": after,
                          "cursor": marker["cursor"], "processInstance": instance, "gap": loss, "events": events}
        if overflow:
            self._incident["lostThroughCursor"] = self._floor
        self._mark_dirty(urgent=True)

    def freeze(self, reason: str):
        with self._changed:
            if not self._closed:
                self._freeze(_code(reason))

    def review(self):
        """Read a small tail and derive a step number only for complete, current history."""
        with self._changed:
            instance = self._position().get("processInstance")
            rows = [row for row, _ in self._events
                    if not instance or row.get("processInstance") == instance]
            controls = [row for row in rows if row["kind"] == "action.started"
                        and row.get("action") in {"tap", "tapPoint", "swipe", "runtime", "gatt", "gallery", "pencil"}
                        and row.get("args", {}).get("operation") not in ("inspect", "status")]
            unbound = any(row["kind"] == "action.started" and not row.get("processInstance")
                          and row.get("action") in {"tap", "tapPoint", "swipe", "runtime", "gatt", "gallery", "pencil"}
                          and row.get("args", {}).get("operation") not in ("inspect", "status")
                          for row, _ in self._events)
            gap = bool(self._loss or self._floor or unbound or any(
                row["kind"] in ("runtime.gap", "runtime.log-gap") for row in rows))
            events, size = [], 0
            for item in reversed(rows[-32:]):
                size += _size(item)
                if size > 64000:
                    break
                events.append(item)
            result = {"cursor": self._cursor, "gap": gap, "truncated": len(events) < len(rows),
                      "events": list(reversed(events)), "step": None if gap else len(controls),
                      "actionId": controls[-1]["actionId"] if controls else None}
            if self._incident and self._incident.get("processInstance") == instance:
                result["incident"] = {k: self._incident[k] for k in ("reason", "ts", "gap", "cursor")}
            return deepcopy(result)

    def query(self, operation, args=None):
        params = _validate(operation, args)
        with self._changed:
            data = self._state_for_read()
            persistence = self._persistence
            if (self._dirty or self._writing) and persistence != "unavailable":
                persistence = "pending"
        return _query(data, persistence, operation, params)


def _validate(operation, args):
    if type(operation) is not str or operation not in ("list", "explain", "incident"):
        raise invalid("operation")
    args = {} if args is None else args
    if type(args) is not dict:
        raise invalid("timeline arguments")
    if operation == "explain":
        if args.keys() != {"actionId"} or not _identity(args.get("actionId")):
            raise invalid("actionId")
        return args
    if args.keys() - {"after", "limit"}:
        raise invalid("timeline arguments")
    after, limit = args.get("after", 0), args.get("limit", 100)
    if not _integer(after):
        raise invalid("after")
    if not _integer(limit, 1) or limit > _PAGE_LIMIT:
        raise invalid("limit")
    return {"after": after, "limit": limit}


def _page(events, after, limit):
    visible = []
    remaining = _PAGE_BYTES
    for event in events:
        if event["cursor"] <= after:
            continue
        remaining -= _size(event)
        if remaining <= 0 or len(visible) == limit:
            break
        visible.append(event)
    else:
        return visible, visible[-1]["cursor"] if visible else after, False
    return visible, visible[-1]["cursor"] if visible else after, True


def _explain(data, action_id):
    incident = data["incident"]
    events = {event["cursor"]: event for event in incident["events"]} if incident else {}
    events.update((event["cursor"], event) for event in data["events"])
    ordered = [events[cursor] for cursor in sorted(events)]
    action = next((row for row in ordered if row["kind"] == "action.started"
                   and row.get("actionId") == action_id), None)
    if action is None:
        return {"actionId": action_id, "action": None, "evidence": [], "missing": ["action"],
                "gap": data["loss"] or data["floor"] > 0, "truncated": False}
    result = next((row for row in ordered if row["kind"] == "action.finished"
                   and row.get("actionId") == action_id), None)
    instance = action.get("processInstance") or (result or {}).get("processInstance")
    evidence = []
    observed = set()
    truncated = False
    remaining = _PAGE_BYTES - _size(action) - _size(result)
    if action["action"] in ("tap", "tapPoint", "swipe", "snapshot", "pencil"):
        observed.add("ui")
    gap = data["loss"]
    previous_cursor = action["cursor"]
    # Without an acknowledged result, the inference window ends two seconds
    # after the start. Explicit traces can arrive later or on another process.
    cutoff = (result or action)["ts"] + _TAIL_MS
    intervened = False
    for row in ordered:
        if row["cursor"] <= action["cursor"]:
            continue
        kind = row["kind"]
        if row["kind"] == "action.started" and row.get("actionId") != action_id:
            intervened = True
        nearby = not intervened and action["ts"] <= row["ts"] <= cutoff
        if nearby:
            gap |= (row["cursor"] > previous_cursor + 1 or
                    kind in ("runtime.gap", "runtime.log-gap", "runtime.process-changed"))
        previous_cursor = row["cursor"]
        if kind.startswith("action.") or kind == "incident.frozen":
            continue
        explicit = row.get("actionId") == action_id or row.get("traceId") == f"trace-{action_id}"
        same_process = instance is not None and row.get("processInstance") == instance
        if not explicit and (row.get("traceId") or row.get("actionId") or not (nearby and same_process)):
            continue
        if kind == "runtime.changed":
            observed.update(row["changes"])
        elif kind == "runtime.log":
            observed.add("logs")
            if row["event"] in ("network.request.started", "network.request.completed"):
                observed.add("network")
            if row["event"] in _PERSISTENCE_LOGS:
                observed.add(_PERSISTENCE_LOGS[row["event"]])
        elif kind == "debugger.stopped":
            observed.add("debugger")
        wrapped = {"association": "explicit" if explicit else "inferred", "event": row}
        size = _size(wrapped)
        if len(evidence) == _PAGE_LIMIT or size > remaining:
            truncated = True
        else:
            evidence.append(wrapped)
            remaining -= size
    missing = [kind for kind in ("ui", "route", "login", "storage", "network", "logs",
                                  "persistence", "readback", "debugger") if kind not in observed]
    if result is None:
        missing.append("outcome")
    return {"actionId": action_id, "action": {**action, "result": result}, "evidence": evidence,
            "missing": missing, "gap": gap, "truncated": truncated}


def _query(data, persistence, operation, args):
    if operation == "explain":
        result = _explain(data, args["actionId"])
    elif operation == "incident":
        incident = data["incident"]
        if incident is not None:
            after = max(incident["after"], args["after"])
            events, cursor, more = _page(incident["events"], after, args["limit"])
            incident = {**incident, "events": events, "nextCursor": cursor, "hasMore": more}
        result = {"incident": incident}
    else:
        after = args["after"]
        cursor_gap = after < data["floor"] or after > data["cursor"]
        lost = {"fromCursor": after + 1, "throughCursor": data["floor"]} if after < data["floor"] else None
        if cursor_gap:
            after = data["floor"]
        events, cursor, more = _page(data["events"], after, args["limit"])
        gap = cursor_gap or data["loss"] or any(
            event["kind"] in ("runtime.gap", "runtime.log-gap") for event in events)
        result = {"events": events, "nextCursor": cursor, "latestCursor": data["cursor"],
                  "earliestCursor": data["floor"] + 1 if data["events"] else None,
                  "hasMore": more, "gap": gap, "cursorGap": cursor_gap}
        if lost:
            result["lost"] = lost
    return deepcopy({**result, "persistence": persistence})


def read(directory: Path, operation, args=None):
    """Read the last complete checkpoint without starting a writer."""
    params = _validate(operation, args)
    data, persistence = _load(Path(directory))
    return _query(data, persistence, operation, params)

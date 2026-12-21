"""Read bounded, package-scoped Android crash and ANR evidence."""

import json
from pathlib import Path
import re
import struct
from tempfile import NamedTemporaryFile
import time
from uuid import uuid4

from .android import _match, _target, _target_tool
from .android_diagnostics_log import SECOND, collect, exited, owns_process, read_records
from .android_emulator import Leases
from .android_ui import PACKAGE
from .android_wire import adb
from .extension_api import Fault
from .session_protocol import lease, private_directory, read_json


_ID = re.compile(r"[0-9a-f]{32}")
_PID_MAX = 2**31 - 1
_DEFAULT_LIMIT = 10
_MAX_LIMIT = 20
_RECENT_SECONDS = 120
_CHECKPOINT_MAX_AGE = 15 * 60
_CHECKPOINT_CAPACITY = 128
_CLOCK_TOLERANCE = 2 * SECOND
_BUFFER_LIMIT = 2 * 1024 * 1024
_PACKAGE_LINE = re.compile(rb"package:([A-Za-z0-9_.]+)[ \t]+uid:([0-9]{1,10})")
_SUGGESTIONS = {
    "javaCrash": "Reproduce with the same Debug build and inspect the uncaught exception in the JVM debugger.",
    "nativeCrash": "Reproduce with matching native symbols and inspect the stopping signal in LLDB.",
    "anr": "Reproduce the blocked operation and capture the main thread while the app is unresponsive.",
}
_TOOLS_NAME = "android_diagnostics"

TOOLS = [
    _target_tool("diagnostics", "Create a checkpoint or read scoped Android crash and ANR evidence.", {
        "package": {"type": "string", "minLength": 1, "maxLength": 240, "pattern": PACKAGE},
        "checkpoint": {"type": "boolean", "description": "Create a checkpoint before reproducing the failure."},
        "checkpointId": {"type": "string", "pattern": _ID.pattern,
                         "description": "Only return failures recorded after this checkpoint."},
        "pid": {"type": "integer", "minimum": 1, "maximum": _PID_MAX,
                "description": "Limit results to a PID with verified package attribution."},
        "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT, "default": _DEFAULT_LIMIT},
    }, ("package",)),
]


def _shell(serial, *args, timeout=5, limit=4096):
    # Fixed commands only. The shared adb wrapper selects the serial, bounds I/O,
    # discards stderr and prevents inherited transport environment overrides.
    return adb("shell", "-T", *args, serial=serial, timeout=timeout, limit=limit)


def _scope(serial, package):
    status, current = _shell(serial, "am", "get-current-user")
    if status or not re.fullmatch(rb"[0-9]{1,5}", current.strip()):
        raise Fault("ANDROID_DIAGNOSTICS_USER_UNAVAILABLE", "The current Android user could not be determined.")
    user = int(current)
    status, output = _shell(serial, "cmd", "package", "list", "packages", "-U", "--user", str(user),
                            limit=512 * 1024)
    entries = [_PACKAGE_LINE.fullmatch(line) for line in output.splitlines() if line]
    if status or any(entry is None for entry in entries):
        raise Fault("ANDROID_DIAGNOSTICS_PACKAGE_UNAVAILABLE", "Android package identity could not be verified.")
    installed = [(entry[1], int(entry[2])) for entry in entries]
    matching = [uid for name, uid in installed if name == package]
    if len(matching) != 1:
        raise Fault("ANDROID_DIAGNOSTICS_PACKAGE_UNAVAILABLE",
                    "The selected package must be installed for the current Android user.")
    uid = matching[0]
    if uid // 100000 != user or not 10000 <= uid % 100000 <= 19999 or (
            sum(other_uid == uid for _, other_uid in installed) != 1):
        raise Fault("ANDROID_DIAGNOSTICS_UID_AMBIGUOUS",
                    "Android diagnostics requires a dedicated application UID for the selected package.")
    return uid


def _clock(serial):
    boot_status, boot = _shell(serial, "settings", "get", "global", "boot_count")
    up_status, uptime = _shell(serial, "cat", "/proc/uptime")
    date_status, wall = _shell(serial, "date", "-u", "+%s.%N")
    match = re.fullmatch(rb"([0-9]{1,10})\.([0-9]{2}) [0-9]{1,16}\.[0-9]{2}", uptime.strip())
    if (boot_status or up_status or date_status or not match
            or not re.fullmatch(rb"[0-9]{1,10}", boot.strip())
            or not re.fullmatch(rb"[0-9]{10}\.[0-9]{9}", wall.strip())):
        raise Fault("ANDROID_DIAGNOSTICS_CLOCK_UNAVAILABLE",
                    "Android boot and clock evidence is unavailable for the diagnostic window.")
    up_ns = int(match[1]) * SECOND + int(match[2]) * 10_000_000
    wall_ns = int(wall.strip().replace(b".", b""))
    return {"boot": int(boot), "uptime": up_ns, "wall": wall_ns}


def _check_clock(first, latest):
    if (latest["boot"] != first["boot"] or latest["uptime"] < first["uptime"]
            or latest["wall"] < first["wall"]
            or abs((latest["wall"] - first["wall"]) - (latest["uptime"] - first["uptime"])) > _CLOCK_TOLERANCE):
        raise Fault("ANDROID_DIAGNOSTICS_CLOCK_CHANGED",
                    "The Android boot or clock changed. Create a new checkpoint before reproducing the failure.")


def _checkpoints(home, *, mark=None, checkpoint_id=None):
    root = private_directory(Path(home) / "android-diagnostics", create=True)
    path = root / "checkpoints.json"
    now = int(time.time())
    with lease(root / ".lock"):
        stored = read_json(path, max_bytes=128 * 1024) or {}
        active = {key: value for key, value in stored.items()
                  if _ID.fullmatch(key) and isinstance(value, dict)
                  and type(value.get("created")) is int and 0 <= now - value["created"] <= _CHECKPOINT_MAX_AGE}
        if mark is None:
            return active.get(checkpoint_id)
        key = uuid4().hex
        active = dict(sorted(active.items(), key=lambda row: row[1]["created"])[-(_CHECKPOINT_CAPACITY - 1):])
        active[key] = {**mark, "created": now}
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as stream:
            pending = Path(stream.name)
            try:
                json.dump(active, stream, separators=(",", ":"))
                stream.flush()
                pending.replace(path)
            finally:
                pending.unlink(missing_ok=True)
        return key


def _processes(serial, package, uid, selected_pid):
    try:
        status, data = _shell(serial, "ps", "-w", "-u", str(uid), "-o", "PID,UID,ARGS", limit=128 * 1024)
    except Fault:
        return {"status": "unknown", "pids": []}
    lines = data.splitlines()
    headings = ([b"PID", b"UID", column] for column in (b"COMMAND", b"CMD", b"ARGS"))
    if status or not lines or lines[0].split() not in headings:
        return {"status": "unknown", "pids": []}
    pids = set()
    for line in lines[1:]:
        parts = line.split(maxsplit=2)
        if len(parts) != 3 or parts[1] != str(uid).encode() or not re.fullmatch(rb"[0-9]{1,10}", parts[0]):
            continue
        pid = int(parts[0])
        argv0 = parts[2].split(maxsplit=1)[0]
        if (0 < pid <= _PID_MAX and (selected_pid is None or selected_pid == pid)
                and owns_process(argv0, package)):
            pids.add(pid)
    return {"status": "running" if pids else "notObserved", "pids": sorted(pids)[:32],
            "truncated": len(pids) > 32}


def _buffer(serial, name, buffer_id, uids, since):
    sec, ns = divmod(since, SECOND)
    arguments = ("logcat", "-B", "-d", "-b", name, "--uid=" + ",".join(map(str, sorted(uids))))
    state = "available"
    try:
        try:
            status, output = _shell(serial, *arguments, "-t", f"{sec}.{ns:09d}", timeout=8, limit=_BUFFER_LIMIT)
        except Fault as error:
            if error.code != "ANDROID_OUTPUT_LIMIT":
                raise
            state = "limited"
            status, output = _shell(serial, *arguments, "-t", "256", timeout=8, limit=_BUFFER_LIMIT)
        if not status:
            return state, read_records(output, buffer_id, uids)
    except (Fault, ValueError, struct.error):
        pass
    return "unavailable", []


def _public(event, package, lifetimes):
    evidence = {
        "kind": event.kind,
        "pid": event.pid,
        "processRole": ("main" if event.process == package else "secondary" if event.process else "unknown"),
        "processStatus": "exited" if exited(event, lifetimes.get(event.pid, ())) else "unknown",
        "timestampMs": event.time // 1_000_000,
        "sources": sorted(event.sources),
        "suggestion": _SUGGESTIONS[event.kind],
    }
    details = {
        "javaCrash": {"exceptionType": event.exception, "stackFrameCount": event.frames},
        "nativeCrash": {"signal": event.signal, "stackFrameCount": event.frames, "recoverable": event.recoverable},
        "anr": {"anrCategory": event.anr_reason},
    }[event.kind]
    evidence.update(details)
    evidence["missing"] = [key for key, value in details.items() if value is None]
    if evidence["processStatus"] == "unknown":
        evidence["missing"].append("matchingProcessExit")
    return evidence


def handle(name, args, project, home):
    if name != _TOOLS_NAME:
        raise Fault("UNKNOWN_TOOL", "Unknown Android diagnostic tool.", 2)
    package = _match(args.get("package"), PACKAGE, "package name")
    mark = args.get("checkpoint", False)
    checkpoint_id = args.get("checkpointId")
    pid = args.get("pid")
    limit = args.get("limit", _DEFAULT_LIMIT)
    if (type(mark) is not bool or type(limit) is not int or not 1 <= limit <= _MAX_LIMIT
            or (pid is not None and (type(pid) is not int or not 1 <= pid <= _PID_MAX))
            or (checkpoint_id is not None and (not isinstance(checkpoint_id, str) or not _ID.fullmatch(checkpoint_id)))
            or (mark and (checkpoint_id is not None or pid is not None or "limit" in args))):
        raise Fault("INVALID_ARGUMENTS", "Invalid Android diagnostic checkpoint or collection arguments.", 2)
    package_bytes = package.encode("ascii")
    with _target(Leases(home), args) as serial:
        uid = _scope(serial, package_bytes)
        scope = {"serial": serial, "package": package, "leaseId": args.get("leaseId"), "uid": uid}
        base = {"platform": "android", "serial": serial, "package": package}
        now = _clock(serial)
        if mark:
            checkpoint_id = _checkpoints(home, mark={"scope": scope, "clock": now})
            return {**base, "checkpointId": checkpoint_id}
        start = max(0, now["wall"] - _RECENT_SECONDS * SECOND)
        window = {"mode": "recent", "seconds": _RECENT_SECONDS}
        if checkpoint_id is not None:
            receipt = _checkpoints(home, checkpoint_id=checkpoint_id)
            if not receipt or receipt.get("scope") != scope:
                raise Fault("ANDROID_DIAGNOSTICS_CHECKPOINT_UNAVAILABLE",
                            "The diagnostic checkpoint is missing, expired or belongs to another target.")
            _check_clock(receipt["clock"], now)
            start = receipt["clock"]["wall"]
            window = {"mode": "checkpoint", "checkpointId": checkpoint_id}

        # Read a small lead-in so that a system notification immediately following
        # a pre-window crash can be coalesced with its earlier source.
        since = max(0, start - 5 * SECOND)
        ownership_since = max(0, start - _RECENT_SECONDS * SECOND)
        event_status, events = _buffer(serial, "events", 2, {1000}, ownership_since)
        crash_status, crash = _buffer(serial, "crash", 4, {0, 1000, uid}, since)
        processes = _processes(serial, package_bytes, uid, pid)
        later = _clock(serial)
        _check_clock(now, later)
        if _scope(serial, package_bytes) != uid:
            raise Fault("ANDROID_DIAGNOSTICS_SCOPE_CHANGED", "The Android package identity changed during collection.")

    evidence, lifetimes = collect(
        [record for record in events if ownership_since <= record.time <= later["wall"]],
        [record for record in crash if since <= record.time <= later["wall"]],
        package_bytes, uid,
    )
    matches = [event for event in reversed(evidence) if event.time > start and (pid is None or pid == event.pid)]
    buffers = {"events": event_status, "crash": crash_status}
    gaps = [f"{buffer}Buffer" for buffer, state in buffers.items() if state != "available"]
    if processes["status"] == "unknown":
        gaps.append("processSnapshot")
    found = "found" if matches else "unknown" if event_status != "available" or crash_status != "available" else "notObserved"
    return {
        **base, "window": {**window, "retention": "bestEffort"}, "evidenceStatus": found,
        "processes": processes, "buffers": buffers, "missing": gaps,
        "truncated": len(matches) > limit or "limited" in buffers.values(),
        "events": [_public(event, package_bytes, lifetimes) for event in matches[:limit]],
    }

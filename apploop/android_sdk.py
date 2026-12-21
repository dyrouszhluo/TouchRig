"""Durable operation receipts for Android RuntimeKit streams and legacy mailboxes."""

from contextlib import closing, contextmanager, ExitStack
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shlex
import sqlite3
import tempfile
import time

from .android import _match, _target, _target_tool
from .android_emulator import Leases
from .android_ui import PACKAGE
from .android_wire import adb
from .extension_api import Fault
from .runtime_contract import OPERATIONS, public_snapshot, validate_params
from .session_protocol import SessionError


TOOLS = [
    _target_tool("runtime", "Use the RuntimeKit bridge in an opted-in Android Debug app.",
                 {"package": {"type": "string", "minLength": 1},
                  "operation": {"type": "string", "enum": list(OPERATIONS["runtime"])},
                  "params": {"type": "object"},
                  "requestId": {"type": "string", "minLength": 1}}, ("package", "operation", "requestId")),
]

_ROOT = "files/AppLoopRuntime"
_REQUEST_LIMIT = 16 * 1024
_RESPONSE_LIMIT = 256 * 1024
_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_RUNTIME_ERRORS = {"INVALID_REQUEST", "INVALID_ARGUMENTS", "UNKNOWN_ACTION", "UNKNOWN_ENDPOINT", "ACTION_FAILED"}
_WRITE = (
    "umask 077; "
    f'[ -d "{_ROOT}" ] && [ ! -L files ] && [ ! -L "{_ROOT}" ] && '
    f'[ ! -d "{_ROOT}/request.json" ] || exit 1; '
    f'temporary=$(mktemp "{_ROOT}/.host-request.XXXXXX") || exit 1; '
    """trap 'rm -f "$temporary"' EXIT; """
    f'cat > "$temporary" && mv -f "$temporary" "{_ROOT}/request.json"'
)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _decode(data):
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return value if type(value) is dict else None


def _remaining(deadline):
    return max(0, min(3, deadline - time.monotonic()))


def _read(serial, package, filename, deadline, limit):
    path = f"{_ROOT}/{filename}.json"
    script = f'[ ! -L files ] && [ ! -L "{_ROOT}" ] && [ -f "{path}" ] && [ ! -L "{path}" ] && cat "{path}"'
    try:
        status, output = adb("shell", "-T", "run-as", package, "sh", "-c", shlex.quote(script),
                             serial=serial, timeout=_remaining(deadline), limit=limit)
    except Fault as error:
        if error.code == "ANDROID_COMMAND_TIMEOUT":
            return None
        raise
    if status:
        return None
    document = _decode(output)
    if document is None:
        raise Fault("ANDROID_RUNTIME_INVALID_PACKET", "The Android Debug SDK returned an invalid packet.", 4)
    return document


def _write(serial, package, packet, deadline):
    try:
        with tempfile.TemporaryFile() as stream:
            stream.write(packet)
            stream.seek(0)
            status, _ = adb("shell", "-T", "run-as", package, "sh", "-c", shlex.quote(_WRITE),
                            serial=serial, timeout=_remaining(deadline), limit=4096, input_file=stream)
    except Fault as error:
        if error.code == "ANDROID_COMMAND_TIMEOUT":
            raise Fault("ANDROID_RUNTIME_TIMEOUT", "The Android Debug app did not acknowledge the request.", 3) from None
        raise
    if status:
        raise Fault("ANDROID_RUNTIME_WRITE_FAILED", "Could not deliver the Android runtime request.", 4)


def _public(reply):
    if reply.get("ok") is True:
        return {"snapshot": public_snapshot("runtime", reply.get("snapshot"))}
    if reply.get("ok") is not False:
        raise Fault("ANDROID_RUNTIME_INVALID_PACKET", "The Android Debug SDK returned an invalid receipt.", 4)
    error = reply.get("error")
    code = error.get("code") if type(error) is dict else None
    return {"error": code if type(code) is str and code in _RUNTIME_ERRORS else "ACTION_FAILED"}


def _result(result):
    if result.get("error") == "ANDROID_RUNTIME_UNCONFIRMED":
        raise Fault("ANDROID_RUNTIME_UNCONFIRMED", "No reliable receipt. Inspect state before another action.", 4)
    if "error" in result:
        raise Fault(result["error"], "The Android Debug app rejected the runtime request.", 4)
    return result


@contextmanager
def _shared_lock(home, serial, package, deadline):
    directory = Path(home).resolve().parent / "android-runtime-locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = hashlib.sha256(f"{serial}\0{package}".encode()).hexdigest()
    with (directory / name).open("a+b") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = _remaining(deadline)
                if not remaining:
                    raise Fault("ANDROID_RUNTIME_BUSY", "Another Android runtime request is in progress.", 3)
                time.sleep(min(0.1, remaining))
        yield


def _exchange(home, serial, package, lease_id, packet, timeout=8, *, stream_only=False):
    request_id = packet["id"]
    encoded = _encode(packet)
    if len(encoded) > _REQUEST_LIMIT:
        raise Fault("INVALID_ARGUMENTS", "The Android runtime request is too large.", 2)
    fingerprint = hashlib.sha256(encoded).hexdigest()
    target = _encode([serial, package, lease_id]).decode()
    deadline = time.monotonic() + timeout
    directory = Path(home).resolve() / "android"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _shared_lock(home, serial, package, deadline), closing(
            sqlite3.connect(directory / "runtime.sqlite3", timeout=3)) as database, ExitStack() as locks:
        database.execute(
            "CREATE TABLE IF NOT EXISTS receipts ("
            "target TEXT, id TEXT, fingerprint TEXT NOT NULL, result TEXT, PRIMARY KEY(target, id))"
        )
        entry = database.execute("SELECT fingerprint, result FROM receipts WHERE target = ? AND id = ?",
                                 (target, request_id)).fetchone()
        if entry and entry[0] != fingerprint:
            raise Fault("ANDROID_RUNTIME_REQUEST_CONFLICT",
                        "This Android runtime request ID already names a different operation.", 2)
        if entry and entry[1] is not None:
            return _result(json.loads(entry[1]))
        from .android_stream import _ownership, rpc, rpc_directory
        folder = rpc_directory(home, serial, package, lease_id)
        if stream_only and folder is None:
            raise Fault("ANDROID_STREAM_UNAVAILABLE", "The Android SDK stream ended before dispatch.", 3)
        if folder is not None:
            if entry:
                # An outstanding mailbox command must not be replayed via RPC.
                raise Fault("ANDROID_RUNTIME_BUSY", "Inspect the previous mailbox request first.", 3)
            # A durable tombstone survives a lost reply or client termination. Never
            # reissue a possible write, even after closing the stream or restarting.
            database.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                             (target, request_id, fingerprint,
                              _encode({"error": "ANDROID_RUNTIME_UNCONFIRMED"}).decode()))
            database.commit()
            try:
                result = rpc(folder, packet)
            except Fault as error:
                # A negative SDK reply is conclusive. Keep it replayable with
                # the same public error code as the legacy mailbox. Transport
                # failures keep the unconfirmed marker instead.
                code = error.code.removeprefix("RUNTIME_")
                if not error.code.startswith("RUNTIME_") or code not in _RUNTIME_ERRORS:
                    raise
                result = {"error": code}
            database.execute("UPDATE receipts SET result = ? WHERE target = ? AND id = ?",
                             (_encode(result).decode(), target, request_id))
            database.commit()
            return _result(result)
        # Another project's connected SDK must never receive a competing
        # mailbox action via --allow-device on the same target.
        locks.enter_context(_ownership(home, serial, package))
        while time.monotonic() < deadline:
            ready = _read(serial, package, "ready", deadline, 4096)
            if ready and type(ready.get("version")) is int and ready["version"] == 1:
                break
            time.sleep(max(0, min(0.15, deadline - time.monotonic())))
        else:
            raise Fault("ANDROID_RUNTIME_UNAVAILABLE", "The opted-in Android Debug SDK did not become ready.", 3)

        previous = _read(serial, package, "request", deadline, _REQUEST_LIMIT)
        reply = _read(serial, package, "response", deadline, _RESPONSE_LIMIT)
        previous_id = previous.get("id") if previous else None
        reply_id = reply.get("id") if reply else None
        if previous_id == request_id and previous != packet:
            raise Fault("ANDROID_RUNTIME_REQUEST_CONFLICT",
                        "The Android app already received different parameters for this request ID.", 2)
        if not entry:
            if reply_id == request_id and previous_id != request_id:
                raise Fault("ANDROID_RUNTIME_REQUEST_CONFLICT",
                            "This Android runtime request ID was already used by the selected app.", 2)
            if previous_id and previous_id not in (request_id, reply_id):
                raise Fault("ANDROID_RUNTIME_BUSY", "The app has an Android runtime request awaiting a receipt.", 3)
            database.execute("INSERT INTO receipts VALUES (?, ?, ?, NULL)", (target, request_id, fingerprint))
            database.commit()
            if previous_id != request_id:
                _write(serial, package, encoded, deadline)
        while True:
            if reply and reply.get("id") == request_id:
                result = _public(reply)
                database.execute("UPDATE receipts SET result = ? WHERE target = ? AND id = ?",
                                 (_encode(result).decode(), target, request_id))
                database.commit()
                return _result(result)
            remaining = _remaining(deadline)
            if not remaining:
                raise Fault("ANDROID_RUNTIME_TIMEOUT", "The Android Debug app did not acknowledge the request.", 3)
            time.sleep(min(0.15, remaining))
            reply = _read(serial, package, "response", deadline, _RESPONSE_LIMIT)


def handle(name, args, project, home):
    if name != "android_runtime":
        raise Fault("UNKNOWN_TOOL", "Unknown Android Debug SDK tool.", 2)
    package = _match(args.get("package"), PACKAGE, "package name")
    request_id = _match(args.get("requestId"), _REQUEST_ID, "runtime request ID")
    operation = args.get("operation")
    try:
        params = validate_params("runtime", operation, args.get("params", {}))
        from .android_stream import existing
        packet = {"id": request_id, "action": operation, "params": params}
        if existing(home, args, package):
            serial = args["serial"]
            result = _exchange(home, serial, package, args.get("leaseId"), packet, stream_only=True)
        else:
            with _target(Leases(home), args) as serial:
                result = _exchange(home, serial, package, args.get("leaseId"), packet)
        return {"platform": "android", "serial": serial, "package": package,
                "operation": operation, "requestId": request_id, **result}
    except SessionError as error:
        raise Fault(error.code, str(error), error.exit_code) from None
    except (OSError, sqlite3.Error):
        raise Fault("ANDROID_RUNTIME_STORAGE_FAILED", "Could not persist the Android runtime receipt.", 4) from None

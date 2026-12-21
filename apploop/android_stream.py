"""Project-scoped Android RuntimeKit leases. The worker owns its ADB reverse mapping."""

from contextlib import contextmanager
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

from .android import _match, _target, _target_tool
from .android_emulator import Leases, SERIAL
from .android_ui import PACKAGE
from .extension_api import Fault
from .session_protocol import DIGEST, SESSION_ID, SessionError, digest, lease, private_directory, read_json
from .stream_query import DESCRIPTION, FIELDS, READS, validate_query


TOOLS = [
    _target_tool("stream", "Connect a running opted-in Debug app or disconnect its stream. " + DESCRIPTION,
                 {"package": {"type": "string", "minLength": 1},
                  "operation": {"type": "string", "enum": ["connect", "disconnect", *READS]},
                  **FIELDS}, ("package", "operation")),
]


def _directory(home, serial, package, lease_id):
    return Path(home) / "android" / "streams" / digest([serial, package, lease_id])


def _unavailable():
    return Fault("ANDROID_STREAM_UNAVAILABLE", "Start an opted-in Debug app and connect its stream.", 3)


def _contact(directory, action, args):
    from .sessions import _contact as contact
    result = contact(directory, action, args)
    if not result.get("ok"):
        error = result["error"]
        raise Fault(error["code"], error["message"], result["exitCode"])
    return result["stream"]


def rpc_directory(home, serial, package, lease_id):
    """Don't silently route a formerly connected app back to a file write."""
    folder = _directory(home, serial, package, lease_id)
    if (folder / ".endpoint").exists():
        return private_directory(folder)
    return None


def existing(home, args, package):
    """Fast path only to the previously authenticated channel. Never starts ADB or a new transport."""
    serial = _match(args.get("serial"), SERIAL, "device serial")
    lease_id = args.get("leaseId")
    if lease_id is None and args.get("allowDevice") is not True:
        raise Fault("ANDROID_DEVICE_CONSENT_REQUIRED", "Pass allowDevice=true to access an existing device.", 3)
    folder = rpc_directory(home, serial, package, lease_id)
    if folder is not None and lease_id is not None:
        leases = Leases(home)
        with leases.lock(lease_id):
            receipt = leases._load(lease_id)
            if receipt["serial"] != serial or leases._process_state(receipt) != "owned":
                raise Fault("ANDROID_LEASE_MISMATCH", "The Android emulator lease has changed.", 3)
    return folder


def _links(home, serial, lease_id, *, cleanup=False):
    root = Path(home) / "android" / "streams"
    if not root.is_dir():
        return
    for path in private_directory(root).iterdir():
        if not DIGEST.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
            continue
        try:
            data = read_json(private_directory(path) / ".link", 2048)
            if not data and cleanup:
                data = read_json(path / ".mapping", 1024)
            if not data:
                continue
            package = _match(data.get("package"), PACKAGE, "package")
            if path != _directory(home, serial, package, lease_id):
                continue
            if not cleanup and not (path / ".endpoint").is_file():
                continue
            yield package, data
        except (SessionError, Fault, OSError):
            continue


def inventory(home, rows):
    """Expose only a small, recent device-bound summary, never the worker endpoint."""
    now = time.time()
    for row in rows:
        if row.get("state") != "device":
            continue
        links = []
        for package, data in _links(home, row["serial"], row.get("leaseId")):
            if (type(data.get("updatedAt")) not in (float, int) or not 0 <= now - data["updatedAt"] <= 8
                    or type(data.get("expiresAt")) is not int or now >= data["expiresAt"]
                    or type(data.get("seq")) is not int or not 0 <= data["seq"] < 2**53
                    or type(data.get("connected")) is not bool
                    or data.get("state") not in ("connected", "stale", "disconnected")
                    or data.get("freshness") not in ("fresh", "stale", "unknown")
                    or type(data.get("processInstance")) is not str
                    or not SESSION_ID.fullmatch(data["processInstance"])):
                continue
            links.append({k: data[k] for k in ("package", "expiresAt", "state", "connected",
                                                "freshness", "processInstance", "seq")})
            if len(links) == 16:
                break
        if links:
            row["runtimeStreams"] = links
    return rows


def stop_lease(leases, receipt):
    home, lease_id, serial = leases.root.parent.parent, receipt["leaseId"], receipt["serial"]
    for package, _ in _links(home, serial, lease_id, cleanup=True):
        state = leases._process_state(receipt)
        if state == "owned":
            disconnect(home, serial, package, lease_id)
        elif state == "gone":
            # The emulator and its reverse table have gone. Never call ADB
            # against a possibly reused serial to clean a dead lease.
            folder = _directory(home, serial, package, lease_id)
            for filename in (".mapping", ".link", ".endpoint"):
                (folder / filename).unlink(missing_ok=True)


def rpc(directory, packet):
    return _contact(directory, "request", packet)


@contextmanager
def _ownership(home, serial, package):
    root = private_directory(Path(home).parent / "android-stream-locks", create=True)
    try:
        with lease(root / digest([serial, package]), nonblocking=True) as fd:
            yield fd
    except BlockingIOError:
        raise Fault("ANDROID_STREAM_BUSY", "An existing stream owns this device and package.", 3) from None


def _start(home, serial, package, lease_id):
    # A single inherited file description holds the cross-project lock until close.
    reader, writer = socket.socketpair()
    with reader, writer, _ownership(home, serial, package) as lock:
        reader.settimeout(24)
        child = subprocess.Popen(
            [sys.executable, "-B", "-m", "apploop.android_stream_worker",
             str(home), serial, package, lease_id or "", str(writer.fileno())],
            cwd=Path(__file__).resolve().parents[1], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            pass_fds=(lock, writer.fileno()))
        writer.close()
        threading.Thread(target=child.wait, daemon=True).start()
        try:
            with reader.makefile("rb") as stream:
                response = json.loads(stream.readline(4096))
        except (OSError, ValueError):
            raise _unavailable() from None
        if "error" in response:
            raise Fault(response["error"]["code"], response["error"]["message"], 3)
        return response["stream"]


def _stop(folder):
    if not (folder / ".endpoint").exists():
        return {"state": "disconnected", "connected": False}
    _contact(folder, "disconnect", {})
    deadline = time.monotonic() + 8
    while (folder / ".endpoint").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    if (folder / ".endpoint").exists() or (folder / ".mapping").exists():
        raise Fault("ANDROID_STREAM_CLEANUP", "Could not confirm removal of this stream's mapping.", 3)
    return {"state": "disconnected", "connected": False, "cleanup": "complete"}


def disconnect(home, serial, package, lease_id):
    from .android_sdk import _shared_lock
    folder = _directory(home, serial, package, lease_id)
    if folder.is_dir():
        with _shared_lock(home, serial, package, time.monotonic() + 5):
            folder = private_directory(folder)
            try:
                result = _stop(folder)
                if not (folder / ".mapping").exists() and not (folder / ".link").exists():
                    return result
            except SessionError as error:
                if error.code != "SESSION_UNAVAILABLE":
                    raise
            # Only recover abandoned files after proving no live worker owns
            # this package. Remove the exact recorded pair, never all routes.
            from .android_stream_worker import _release_mapping
            with _ownership(home, serial, package):
                _release_mapping(folder, serial)
                (folder / ".link").unlink(missing_ok=True)
                (folder / ".endpoint").unlink(missing_ok=True)
            return {"state": "disconnected", "connected": False, "cleanup": "complete"}
    return {"state": "disconnected", "connected": False}


def connect(home, serial, package, lease_id):
    from .android_sdk import _shared_lock
    folder = _directory(home, serial, package, lease_id)
    with _shared_lock(home, serial, package, time.monotonic() + 8):
        folder.parent.parent.mkdir(mode=0o700, exist_ok=True)
        private_directory(folder.parent, create=True)
        private_directory(folder, create=True)
        if (folder / ".endpoint").exists():
            try:
                current = _contact(folder, "read", {"operation": "status"})
                if current["connected"]:
                    return current
                _stop(folder)
            except SessionError as error:
                if error.code != "SESSION_UNAVAILABLE":
                    raise
        return _start(home, serial, package, lease_id)


def handle(name, args, project, home):
    validate_query(args, android=True)
    package = _match(args.get("package"), PACKAGE, "package name")
    op, lease_id = args["operation"], args.get("leaseId")
    if op in READS:
        folder = existing(home, args, package)
        if folder:
            options = {key: args[key] for key in FIELDS.keys() & args.keys()}
            return {"platform": "android", "serial": args["serial"], "package": package,
                    **_contact(folder, "read", {"operation": op, **options})}
        if op != "status":
            # A canvas refresh after disconnect must not wake up ADB.
            raise _unavailable()
    with _target(Leases(home), args) as serial:
        identity = {"platform": "android", "serial": serial, "package": package}
        if op == "connect":
            return {**identity, **connect(home, serial, package, lease_id)}
        if op == "disconnect":
            return {**identity, **disconnect(home, serial, package, lease_id)}
        if op == "status":
            return {**identity, "state": "disconnected", "connected": False, "freshness": "unknown"}
        raise _unavailable()

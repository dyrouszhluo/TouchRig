"""Debug RuntimeKit connection selection and legacy RuntimeKit/GATT mailboxes."""
import json
import os
import stat
import time
import uuid
from contextlib import contextmanager, suppress

from .runtime_contract import public_snapshot
from .session_protocol import SessionError

_FOLDERS = {"runtime": "AppLoopRuntime", "gatt": "AppLoopGATT"}
_PLUGIN_ERRORS = {
    "INVALID_REQUEST", "UNKNOWN_ACTION", "INVALID_ARGUMENTS", "UNKNOWN_ENDPOINT", "ACTION_FAILED",
    "INVALID_ACTION", "INVALID_PARAMS", "INVALID_STATE", "NOT_WRITABLE", "NOT_SUBSCRIBED",
    "UNKNOWN_CHARACTERISTIC",
}


@contextmanager
def _folder(worker, channel):
    # Keep an open directory fd through each command. Do not follow app-created links.
    worker._check_docs()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(worker.docs, flags)
    try:
        meta = os.fstat(parent)
        if worker.docs_identity != (meta.st_dev, meta.st_ino):
            raise OSError("Documents changed")
        fd = os.open(_FOLDERS[channel], flags, dir_fd=parent)
        try:
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _read(fd, name):
    try:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(file, "rb") as stream:
        meta = os.fstat(file)
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink > 1 or meta.st_size > 192 * 1024:
            raise OSError("Invalid mailbox")
        if meta.st_nlink == 0:
            # The SDK atomically replaced the file after open. Poll the new
            # name within the same deadline, without publishing another request.
            return None
        try:
            value = json.loads(stream.read(192 * 1024 + 1))
            return value if type(value) is dict else None
        except (ValueError, RecursionError):
            return None


def prepare(worker):
    # Every session installs into a fresh disposable device. Never delete an
    # existing app's files just because they share the SDK directory name.
    for channel in _FOLDERS:
        try:
            with _folder(worker, channel) as fd:
                if any(name in os.listdir(fd) for name in ("request.json", "response.json", "ready.json")):
                    raise SessionError("SDK_STORAGE_IN_USE", "The Debug SDK mailbox is already in use.", 3)
        except FileNotFoundError:
            continue
        except OSError:
            raise SessionError("SDK_UNAVAILABLE", "Cannot verify the app's Debug SDK directory.", 3) from None


def legacy_ready(worker):
    """A legacy bridge can respond to commands but cannot attest to liveness."""
    if worker.docs is None:
        return False
    try:
        with _folder(worker, "runtime") as fd:
            return _read(fd, "ready.json") == {"version": 1}
    except (OSError, SessionError):
        return False


def request(worker, channel, args):
    deadline = time.monotonic() + 5
    while True:
        worker.check_app()
        if getattr(worker, "debugger", None):
            worker.debugger.require_running()
        stream = getattr(worker, "stream", None) if channel == "runtime" else None
        if stream is not None and stream.status()["state"] != "waiting":
            # Use the existing request reservation. Never fall through to the
            # legacy mailbox after a send, a disconnect or an ambiguous timeout.
            trace = getattr(worker, "action_id", None)
            options = {"trace_id": trace} if isinstance(trace, str) else {}
            snapshot = stream.request(args["requestId"], args["operation"], args["params"], **options)
            return {"layer": "runtime-kit", "operation": args["operation"],
                    "transport": "stream", "snapshot": snapshot}
        try:
            with _folder(worker, channel) as fd:
                if _read(fd, "ready.json") == {"version": 1}:
                    return _exchange(fd, worker, channel, args, deadline)
        except FileNotFoundError:
            pass
        except OSError:
            raise SessionError("SDK_UNAVAILABLE", "The app's Debug SDK channel is unavailable.", 3) from None
        if time.monotonic() >= deadline:
            raise SessionError("SDK_UNAVAILABLE", f"Enable the {channel} Debug SDK in the target app.", 3)
        time.sleep(0.05)


def _exchange(fd, worker, channel, args, deadline):
    identity = uuid.uuid4().hex
    pending = "." + identity
    tmp = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(tmp, "w") as stream:
            json.dump({"id": identity, "action": args["operation"], "params": args["params"]},
                      stream, allow_nan=False)
        os.replace(pending, "request.json", src_dir_fd=fd, dst_dir_fd=fd)
        while time.monotonic() < deadline:
            worker.check_app()
            if getattr(worker, "debugger", None):
                worker.debugger.require_running()
            data = _read(fd, "response.json")
            if data and data.get("id") == identity:
                if data.get("ok") is not True:
                    error = data.get("error")
                    code = error.get("code") if type(error) is dict else None
                    code = code.upper() if type(code) is str else ""
                    code = code if code in _PLUGIN_ERRORS else "REJECTED"
                    raise SessionError(channel.upper() + "_" + code,
                                       f"The {channel} Debug SDK rejected this operation.", 2)
                snapshot = public_snapshot(channel, data.get("snapshot"))
                return {"layer": "runtime-kit" if channel == "runtime" else "virtual-gatt",
                        "operation": args["operation"], "snapshot": snapshot}
            time.sleep(0.04)
        raise SessionError("SDK_NO_RECEIPT", "The app did not confirm the operation. Inspect before retrying.", 4)
    finally:
        for file in (pending, "request.json"):
            with suppress(FileNotFoundError):
                os.unlink(file, dir_fd=fd)

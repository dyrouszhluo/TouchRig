"""One listener and bounded, projected evidence for an opted-in Android process."""

from contextlib import suppress
import hmac
import json
from pathlib import Path
import re
import secrets
import shlex
import socket
import sys
import tempfile
import threading
import time

from .android_emulator import Leases
from .android_sdk import _read
from .android_stream import _directory, _unavailable
from .android_wire import adb
from .core import _atomic_json
from .extension_api import Fault
from .runtime_contract import validate_params
from .runtime_stream import RuntimeStream
from .session_protocol import SESSION_ID, SessionError, failure, invalid, ok, private_directory, read_json
from .stream_query import query
from .timeline import Timeline


_TTL = 1200
# Only write under the opted-in app's private storage. Credentials are passed via
# stdin, never argv, shell interpolation, an Intent, or a public device path.
_ENROLL = """umask 077
d=files/AppLoopRuntime
[ ! -L files ] && [ ! -L "$d" ] && [ -d "$d" ] || exit 1
f=$(mktemp "$d/.stream-XXXXXX") || exit 1
trap 'rm -f "$f"' EXIT
cat > "$f" && [ ! -d "$d/stream.json" ] && mv -f "$f" "$d/stream.json"
"""
_WITHDRAW = """d=files/AppLoopRuntime
[ ! -L files ] && [ ! -L "$d" ] && [ -d "$d" ] || exit 1
f="$d/stream.json"
[ -f "$f" ] && [ ! -L "$f" ] && cmp -s "$f" - && rm -f "$f"
exit 0
"""


def _send_config(serial, package, port, key, *, withdraw=False):
    script = _WITHDRAW if withdraw else _ENROLL
    with tempfile.TemporaryFile() as handle:
        handle.write(json.dumps({"port": port, "key": key}).encode())
        handle.seek(0)
        status, _ = adb("shell", "-T", "run-as", package, "sh", "-c", shlex.quote(script),
                        input_file=handle, serial=serial, timeout=3, limit=1024)
    if status:
        raise _unavailable()


def _app_pid(serial, package):
    code, raw = adb("shell", "pidof", package, serial=serial, limit=128, timeout=3)
    if code or not re.fullmatch(rb"[1-9][0-9]{0,8}", raw.strip()):
        raise _unavailable()
    return int(raw)


def _opted_in(serial, package):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        ready = _read(serial, package, "ready", deadline, 4096)
        if (ready and type(ready.get("pid")) is int
                and all(type(ready.get(k)) is int and ready[k] == 1 for k in ("version", "stream"))):
            pid = _app_pid(serial, package)
            if pid == ready["pid"]:
                instance = ready.get("processInstance")
                supported = (type(ready.get("debuggerProbe")) is int and ready["debuggerProbe"] == 1
                             and isinstance(instance, str) and SESSION_ID.fullmatch(instance))
                return pid, instance if supported else None
        time.sleep(.15)
    raise _unavailable()


def _release_mapping(folder, serial):
    """Never remove a forwarding rule replaced by a different client."""
    marker = folder / ".mapping"
    record = read_json(marker, 1024)
    if not record:
        return
    ports = [record.get(field) for field in ("devicePort", "hostPort")]
    if not all(type(p) is int and 1 <= p <= 65535 for p in ports):
        raise _unavailable()
    remote, local = [f"tcp:{p}" for p in ports]
    code, rows = adb("reverse", "--list", serial=serial, timeout=3)
    if code:
        raise _unavailable()
    if any(row.split()[-2:] == [remote.encode(), local.encode()] for row in rows.splitlines()):
        code, _ = adb("reverse", "--remove", remote, serial=serial, timeout=3)
        if code:
            raise _unavailable()
    marker.unlink(missing_ok=True)


def _map(folder, serial, port, package):
    _release_mapping(folder, serial)
    for _ in range(4):
        device_port = 40000 + secrets.randbelow(20000)
        code, _ = adb("reverse", "--no-rebind", f"tcp:{device_port}", f"tcp:{port}",
                      serial=serial, timeout=2)
        if not code:
            _atomic_json(folder / ".mapping", {"devicePort": device_port, "hostPort": port, "package": package})
            return device_port
    raise Fault("ANDROID_REVERSE_FAILED", "Could not allocate a private ADB reverse route.", 3)


class AndroidRuntimeStream(RuntimeStream):
    """Review-only probe for the matching opted-in Android stream process."""

    def __init__(self, package, probe_instance, *, on_state, on_disconnect=None):
        super().__init__("android", package, on_state=on_state, on_disconnect=on_disconnect)
        self.probe_instance = probe_instance
        self._debugger_probe = None
        self._debugger_state = None

    def _receive(self, peer, packet):
        if packet.get("type") != "androidDebuggerSample":
            return super()._receive(peer, packet)
        if (packet.keys() != {"type", "id", "state"}
                or not isinstance(packet["id"], str) or not SESSION_ID.fullmatch(packet["id"])
                or packet["state"] not in ("detached", "observed", "unavailable")):
            raise ValueError
        with self._changed:
            if self._peer is peer and self._debugger_probe == packet["id"]:
                self._debugger_state = packet["state"]
                self._changed.notify_all()

    def review_state(self, include_snapshot):
        state = self.status()
        sample = "unavailable"
        # Serialize probes separately from the snapshot RPCs. A concurrent review
        # can still freeze a frame with unknown debugger evidence.
        with self._changed:
            peer = self._peer
            if (self.probe_instance is None or self.probe_instance != self._instance
                    or not self._status()["connected"] or self._debugger_probe is not None):
                peer = None
            else:
                identity = secrets.token_hex(16)
                self._debugger_probe = identity
                self._debugger_state = None
        if peer is not None:
            try:
                if peer.writes.acquire(blocking=False):
                    try:
                        packet = {"type": "androidDebuggerProbe", "id": identity}
                        peer.conn.sendall(json.dumps(packet).encode() + b"\n")
                    finally:
                        peer.writes.release()
                    with self._changed:
                        self._changed.wait_for(lambda: self._debugger_state is not None or self._peer is not peer, .75)
                        if self._peer is peer and self._debugger_state is not None:
                            sample = self._debugger_state
            except OSError:
                pass
            finally:
                with self._changed:
                    self._debugger_probe = self._debugger_state = None

        with self._changed:
            status = self.snapshot() if include_snapshot else self.status()
            if self._peer is not peer or state["processInstance"] != status["processInstance"]:
                sample = "unavailable"
            return {**status, "debuggerSample": sample, "debuggerPid": self._pid}


class Worker:
    def __init__(self, home, serial, package, lease_id):
        self.home = home
        self.serial = serial
        self.package = package
        self.lease_id = lease_id
        self.folder = private_directory(_directory(home, serial, package, lease_id))
        self.token = secrets.token_hex(32)
        self.stop = threading.Event()
        self.slots = threading.BoundedSemaphore(8)
        self.expires = int(time.time()) + _TTL

    def serve(self, conn, stream):
        try:
            with conn:
                conn.settimeout(2)
                with conn.makefile("rb") as src:
                    raw = src.readline(32769)
                if len(raw) > 32768:
                    return
                doc = json.loads(raw)
                if not isinstance(doc, dict) or not isinstance(doc.get("token"), str) or not hmac.compare_digest(
                        self.token, doc["token"]):
                    return
                try:
                    result = self.invoke(doc.get("action"), doc.get("args"), stream)
                    response = ok(stream={**result, "expiresAt": self.expires})
                except SessionError as error:
                    response = failure(error)
                conn.sendall(json.dumps(response, allow_nan=False).encode() + b"\n")
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        finally:
            self.slots.release()

    def invoke(self, action, args, stream):
        if type(args) is not dict or self.stop.is_set() or time.time() >= self.expires:
            raise SessionError("ANDROID_STREAM_EXPIRED", "The Android stream has ended.", 3)
        if action == "disconnect":
            self.stop.set()
            return {"connected": False}
        if action == "read":
            return query(stream, args)
        if action == "review_state":
            if args.keys() != {"snapshot"} or type(args["snapshot"]) is not bool:
                raise invalid("snapshot")
            return stream.review_state(args["snapshot"])
        if action == "review_timeline":
            return self.timeline.review()
        if action == "timeline":
            from .trace_tools import read
            return read(self.folder, args, self.timeline)
        if action == "trace_begin":
            return {"actionId": self.timeline.begin(args.get("action"), args)}
        if action == "trace_finish":
            self.timeline.finish(args.get("actionId"), ok=args.get("ok"), code=args.get("code"))
            return {}
        if action != "request" or not isinstance(args.get("id"), str) or not SESSION_ID.fullmatch(args["id"]):
            raise invalid("id")
        params = validate_params("runtime", args.get("action"), args.get("params"))
        identity = self.timeline.begin("runtime", {"operation": args["action"], "params": params})
        try:
            snapshot = stream.request(args["id"], args["action"], params, trace_id=identity)
        except SessionError as error:
            self.timeline.finish(identity, ok=False, code=error.code)
            raise
        self.timeline.finish(identity, ok=True)
        return {"snapshot": snapshot, "transport": "stream", "actionId": identity}

    def publish(self, stream):
        status = stream.status()
        summary = {field: status[field] for field in ("state", "connected", "seq", "processInstance", "freshness")}
        if summary["state"] != getattr(self, "_last", {}).get("state"):
            self.timeline.event("lifecycle", {"state": summary["state"]})
        if summary != getattr(self, "_last", None) or time.monotonic() - self._updated >= 3:
            _atomic_json(self.folder / ".link", {**summary, "updatedAt": time.time(), "expiresAt": self.expires,
                                                "package": self.package})
            self._last, self._updated = summary, time.monotonic()

    def run(self, parent):
        self.pid, probe_instance = _opted_in(self.serial, self.package)
        with Timeline(self.folder) as timeline, socket.socket() as control, AndroidRuntimeStream(
                self.package, probe_instance, on_state=timeline.observe,
                on_disconnect=timeline.runtime_disconnected) as stream:
            self.timeline = timeline
            self.timeline.event("lifecycle", {"state": "starting"})
            control.bind(("127.0.0.1", 0))
            control.listen(8)
            control.settimeout(.2)
            stream.bind_pid(self.pid)
            port = _map(self.folder, self.serial, stream.port, self.package)
            _send_config(self.serial, self.package, port, stream.key)
            deadline = time.monotonic() + 8
            while not stream.connected:
                if time.monotonic() > deadline:
                    _send_config(self.serial, self.package, port, stream.key, withdraw=True)
                    raise _unavailable()
                time.sleep(.03)
            _atomic_json(self.folder / ".endpoint", {"port": control.getsockname()[1], "token": self.token})
            self.publish(stream)
            parent.sendall(json.dumps({"stream": {**stream.status(), "expiresAt": self.expires}}).encode() + b"\n")
            parent.close()
            check_at = time.monotonic() + 2
            while not self.stop.is_set() and time.time() < self.expires:
                self.publish(stream)
                if time.monotonic() >= check_at:
                    if not self.owns_device():
                        return
                    try:
                        current_pid = _app_pid(self.serial, self.package)
                    except Fault:
                        # A missing pidof reply alone may also mean a broken transport.
                        self.timeline.event("lifecycle", {"state": "disconnected"})
                        self.timeline.freeze("ANDROID_STREAM_UNAVAILABLE")
                        return
                    if current_pid != self.pid:
                        self.timeline.event("lifecycle", {"state": "exited"})
                        self.timeline.freeze("PROCESS_EXITED")
                        return
                    check_at = time.monotonic() + 3
                try:
                    conn, _ = control.accept()
                except socket.timeout:
                    continue
                if self.slots.acquire(blocking=False):
                    threading.Thread(target=self.serve, args=(conn, stream), daemon=True).start()
                else:
                    conn.close()
            self.timeline.event("lifecycle", {"state": "stopped"})

    def owns_device(self):
        if not self.lease_id:
            return True
        leases = Leases(self.home)
        receipt = leases._load(self.lease_id)
        return receipt["serial"] == self.serial and leases._process_state(receipt) == "owned"


def main():
    home, serial, package, lease_id, fd = sys.argv[1:]
    with socket.socket(fileno=int(fd)) as parent:
        worker = Worker(Path(home), serial, package, lease_id or None)
        endpoint = worker.folder / ".endpoint"
        endpoint.unlink(missing_ok=True)
        error = _unavailable()
        try:
            worker.run(parent)
        except (Fault, SessionError) as exc:
            error = exc
        except (OSError, ValueError):
            pass
        finally:
            with suppress(Fault, OSError, SessionError):
                if worker.owns_device():
                    _release_mapping(worker.folder, serial)
            (worker.folder / ".link").unlink(missing_ok=True)
            endpoint.unlink(missing_ok=True)
            if parent.fileno() >= 0:
                with suppress(OSError):
                    public = SessionError(error.code, str(error), error.exit_code)
                    parent.sendall(json.dumps(failure(public)).encode() + b"\n")


if __name__ == "__main__":
    main()

"""Lease-scoped, authenticated loopback transport for the opted-in Debug SDK."""

from collections import deque
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from _thread import LockType
import hmac
import json
import math
import re
import secrets
import socket
from threading import Condition, Lock, Thread
from time import monotonic
from typing import Optional

from .runtime_contract import _safe, public_snapshot, validate_params
from .session_protocol import DIGEST, SESSION_ID, SessionError, invalid

_MAX_LINE = 256 * 1024
_MAX_REQUEST = 16 * 1024
_MAX_SEQUENCE = 2**53 - 1
_MAX_PEERS = 8
_MAX_MUTATIONS = 16384
_HISTORY_COUNT = 64
_HISTORY_BYTES = 2 * 1024 * 1024
# Leave room for response metadata and the enclosing session response.
_PAGE_BYTES = 320 * 1024
_IO_TIMEOUT = 0.2
_HANDSHAKE_TIMEOUT = 3
_BIND_TIMEOUT = 8
_FRESH_FOR = 3.5
_IDLE_TIMEOUT = 12
_RESUME_TIMEOUT = 60
_APP_ID = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_PRIVATE_FIELDS = {"key", "token", "nonce"}
_SDK_ERRORS = {
    "INVALID_REQUEST", "INVALID_ARGUMENTS", "UNKNOWN_ACTION", "UNKNOWN_ENDPOINT", "ACTION_FAILED",
}


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _reject_constant(_value):
    raise ValueError


def _parse_int(value):
    if len(value) > 20:
        raise ValueError
    return int(value)


def _parse_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


class _Frames:
    def __init__(self, conn):
        self.conn = conn
        self.buffer = bytearray()
        self.scanned = 0

    def read(self, deadline):
        while monotonic() < deadline:
            end = self.buffer.find(b"\n", self.scanned)
            if end >= 0:
                if end > _MAX_LINE:
                    raise ValueError
                line = self.buffer[:end]
                del self.buffer[:end + 1]
                self.scanned = 0
                packet = json.loads(line.decode("utf-8"), object_pairs_hook=_json_object,
                                    parse_constant=_reject_constant, parse_int=_parse_int,
                                    parse_float=_parse_float)
                if type(packet) is not dict or b"\r" in line:
                    raise ValueError
                return packet
            self.scanned = len(self.buffer)
            if self.scanned > _MAX_LINE:
                raise ValueError
            try:
                data = self.conn.recv(min(16384, _MAX_LINE + 1 - self.scanned))
            except socket.timeout:
                continue
            if not data:
                raise EOFError
            self.buffer.extend(data)
        raise TimeoutError


@dataclass(eq=False)
class _Peer:
    conn: socket.socket
    writes: LockType = field(default_factory=Lock)
    ready: bool = False
    heartbeat: float = 0
    advanced: float = 0
    tick: Optional[int] = None


@dataclass
class _Update:
    event: dict
    snapshot: dict
    size: int
    event_size: int


@dataclass
class _Pending:
    peer: _Peer
    identity: str
    reply: Optional[dict] = None


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _count(value, minimum=0):
    return type(value) is int and minimum <= value <= _MAX_SEQUENCE


def _project(raw):
    snapshot = public_snapshot("runtime", raw)
    if ("route" not in raw or "alias" not in raw["login"]
            or any(type(log.get("fields")) is not dict or len(log["fields"]) > 64 for log in raw["logs"])):
        raise ValueError
    for record in (snapshot["storage"], snapshot["network"], *(row["fields"] for row in snapshot["logs"])):
        for name in list(record):
            if name.lower() in _PRIVATE_FIELDS:
                del record[name]
    return snapshot


def _shutdown(conn):
    with suppress(OSError):
        conn.shutdown(socket.SHUT_RDWR)


def _unknown():
    return SessionError("SDK_NO_RECEIPT", "The Debug SDK did not confirm the request. Its outcome is unknown.", 4)


def condition_path(name):
    if type(name) is str:
        if name == "route":
            return ("route",)
        if name in ("login.status", "login.alias"):
            return tuple(name.split("."))
        section, _, rest = name.partition(".")
        if section == "storage" and _safe(rest):
            return section, rest
        symbol, _, metric = rest.rpartition(".")
        if section == "network" and _safe(symbol) and metric in ("hits", "misses", "outcome"):
            return section, symbol, metric
    raise invalid("field")


def _value_at(snapshot, path):
    value = snapshot
    for field_name in path:
        if type(value) is not dict:
            return None
        value = value.get(field_name)
    return value


class RuntimeStream:
    """Own the listener, authenticated app connection and memory-only history for one target lease."""

    def __init__(self, platform: str, app_id: str, *, on_state=None, on_disconnect=None):
        if type(platform) is not str or platform not in ("ios", "android"):
            raise invalid("platform")
        if not _matches(_APP_ID, app_id):
            raise invalid("appId")
        self.platform = platform
        self.app_id = app_id
        self.port = 0
        self.key = secrets.token_hex(32)
        self._changed = Condition()
        self._rpc = Lock()
        self._listener = None
        self._acceptor = None
        self._clients = {}
        self._closed = False
        self._pid = None
        self._instance = None
        self._peer = None
        self._seq = 0
        self._snapshot = None
        self._snapshot_at = None
        self._history = deque()
        self._history_size = 0
        self._history_floor = 0
        self._pending = None
        self._mutations = set()
        self._on_state = on_state
        self._on_disconnect = on_disconnect
        self._paused = False
        self._paused_peer = None
        self._resumed_at = 0
        self._interrupted = deque(maxlen=16)

    def set_paused(self, paused):
        """Debugger stops suspend liveness checks, never the actual age of evidence."""
        with self._changed:
            if paused and not self._paused:
                self._paused_peer = self._peer
            if self._paused and not paused:
                self._resumed_at = monotonic()
            self._paused = paused
            if paused and self._pending is not None and self._pending.reply is None:
                self._interrupted.append(self._pending.identity)
            self._changed.notify_all()

    def __enter__(self):
        with self._changed:
            if self._closed or self._listener is not None:
                raise SessionError("SDK_UNAVAILABLE", "The Debug SDK listener cannot be reopened.", 3)
            listener = None
            try:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(("127.0.0.1", 0))
                listener.listen(_MAX_PEERS)
                listener.settimeout(_IO_TIMEOUT)
            except OSError:
                if listener is not None:
                    listener.close()
                raise SessionError("SDK_UNAVAILABLE", "Could not start the Debug SDK listener.", 3) from None
            self.port = listener.getsockname()[1]
            self._listener = listener
            self._acceptor = Thread(target=self._accept, args=(listener,), name="runtime-listener", daemon=True)
            self._acceptor.start()
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        with self._changed:
            if self._closed:
                return
            self._closed = True
            peer = self._peer
            self._peer = None
            self._paused_peer = None
            clients = list(self._clients.items())
            if self._listener is not None:
                self._listener.close()
            self._changed.notify_all()
        if self.platform == "android" and peer is not None and peer.writes.acquire(blocking=False):
            try:
                with suppress(OSError):
                    peer.conn.sendall(b'{"type":"close"}\n')
            finally:
                peer.writes.release()
        for conn, _thread in clients:
            _shutdown(conn)
        if self._acceptor is not None:
            self._acceptor.join()
        for _conn, thread in clients:
            thread.join()

    def bind_pid(self, pid: int):
        if type(pid) is not int or not 0 < pid <= 2**31 - 1:
            raise invalid("pid")
        with self._changed:
            if self._closed or self._pid not in (None, pid):
                raise SessionError("SDK_UNAVAILABLE", "The Debug SDK lease cannot bind this process.", 3)
            self._pid = pid
            self._changed.notify_all()

    def _accept(self, listener):
        while True:
            try:
                conn, _address = listener.accept()
                conn.settimeout(_IO_TIMEOUT)
            except socket.timeout:
                continue
            except OSError:
                return
            with self._changed:
                if self._closed or len(self._clients) >= _MAX_PEERS:
                    conn.close()
                    if self._closed:
                        return
                    continue
                thread = Thread(target=self._serve, args=(_Peer(conn),), name="runtime-peer", daemon=True)
                self._clients[conn] = thread
                thread.start()

    def _proof(self, role, transcript):
        return hmac.digest(self.key.encode("ascii"), (role + ":" + transcript).encode("utf-8"), "sha256").hex()

    def _authenticate(self, peer, frames):
        hello = frames.read(monotonic() + _HANDSHAKE_TIMEOUT)
        if (hello.keys() != {"type", "version", "platform", "appId", "pid", "processInstance", "nonce"}
                or hello["type"] != "hello" or type(hello["version"]) is not int or hello["version"] != 1
                or hello["platform"] != self.platform or hello["appId"] != self.app_id
                or not _count(hello["pid"], 1) or hello["pid"] > 2**31 - 1
                or not _matches(SESSION_ID, hello["processInstance"])
                or not _matches(SESSION_ID, hello["nonce"])):
            raise ValueError
        pid, instance = hello["pid"], hello["processInstance"]
        with self._changed:
            if self._closed or self._pid not in (None, pid) or self._instance not in (None, instance):
                raise ValueError
        nonce = secrets.token_hex(16)
        transcript = ":".join((hello["nonce"], nonce, instance, str(pid), self.platform, self.app_id))
        peer.conn.sendall(_encode({"type": "challenge", "nonce": nonce, "proof": self._proof("host", transcript)}) + b"\n")
        auth = frames.read(monotonic() + _HANDSHAKE_TIMEOUT)
        if (auth.keys() != {"type", "proof"} or auth["type"] != "auth" or not _matches(DIGEST, auth["proof"])
                or not hmac.compare_digest(auth["proof"], self._proof("app", transcript))):
            raise ValueError
        with self._changed:
            self._changed.wait_for(lambda: self._closed or self._pid is not None, _BIND_TIMEOUT)
            if (self._closed or pid != self._pid or self._instance not in (None, instance)
                    or self._peer is not None):
                raise ValueError
            self._instance = instance
            peer.heartbeat = peer.advanced = monotonic()
            self._peer = peer
            self._changed.notify_all()

    def _serve(self, peer):
        reason = None
        try:
            frames = _Frames(peer.conn)
            self._authenticate(peer, frames)
            deadline = monotonic() + _IDLE_TIMEOUT
            while True:
                try:
                    packet = frames.read(deadline)
                except TimeoutError:
                    with self._changed:
                        if self._peer is not peer or self._closed:
                            raise
                        now = monotonic()
                        if self._paused:
                            deadline = now + _IDLE_TIMEOUT
                            continue
                        # LLDB can report a continue before the SDK threads run again.
                        deadline = self._resumed_at + _RESUME_TIMEOUT
                        if peer is self._paused_peer and peer.advanced < self._resumed_at and now < deadline:
                            continue
                    raise
                self._receive(peer, packet)
                deadline = monotonic() + _IDLE_TIMEOUT
        except EOFError:
            reason = "peerClosed"
        except TimeoutError:
            reason = "idleTimeout"
        except OSError:
            reason = "ioError"
        except (ValueError, RecursionError, SessionError):
            reason = "protocol"
        finally:
            with self._changed:
                peer.conn.close()
                self._clients.pop(peer.conn, None)
                self._detach_peer(peer, reason)

    def _detach_peer(self, peer, reason):
        if self._peer is not peer:
            return
        self._peer = None
        if self._paused_peer is peer:
            self._paused_peer = None
        if reason is not None and peer.ready and self._on_disconnect is not None:
            pending = self._pending
            awaiting_receipt = (pending is not None and pending.peer is peer and pending.reply is None
                                and pending.identity not in self._interrupted)
            # Like on_state, append evidence before waking a request or admitting a new baseline.
            with suppress(Exception):
                self._on_disconnect(reason, awaiting_receipt)
        self._changed.notify_all()

    def _receive(self, peer, packet):
        kind = packet.get("type")
        if kind == "state" and packet.keys() == {"type", "seq", "snapshot"} and _count(packet["seq"], 1):
            self._state(peer, packet["seq"], _project(packet["snapshot"]))
        elif kind == "heartbeat" and packet.keys() == {"type", "tick"} and _count(packet["tick"]):
            with self._changed:
                tick = packet["tick"]
                if self._peer is not peer or peer.tick is not None and tick < peer.tick:
                    raise ValueError
                peer.heartbeat = monotonic()
                if peer.tick is None or tick > peer.tick:
                    peer.advanced = peer.heartbeat
                peer.tick = tick
                self._changed.notify_all()
        elif kind == "reply" and _matches(SESSION_ID, packet.get("id")):
            self._reply(peer, packet)
        else:
            raise ValueError

    def _reply(self, peer, packet):
        if packet.keys() == {"type", "id", "ok", "snapshot"} and packet["ok"] is True:
            reply = {"snapshot": _project(packet["snapshot"])}
        elif (packet.keys() == {"type", "id", "ok", "error"} and packet["ok"] is False
              and type(packet["error"]) is dict and type(packet["error"].get("code")) is str):
            code = packet["error"]["code"]
            reply = {"error": code if code in _SDK_ERRORS else "REJECTED"}
        else:
            raise ValueError
        with self._changed:
            if packet["id"] in self._interrupted and self._peer is peer:
                # An operation already reported as interrupted must never be replayed.
                return
            pending = self._pending
            if (self._peer is not peer or pending is None or pending.peer is not peer
                    or pending.identity != packet["id"] or pending.reply is not None):
                raise ValueError
            pending.reply = reply
            self._changed.notify_all()

    def _state(self, peer, seq, snapshot):
        with self._changed:
            if self._peer is not peer or seq <= self._seq:
                raise ValueError
            # A reconnect always starts with the current state. Publishers
            # may have changed state while offline without assigning a seq.
            # Treat the interval as unobserved even for consecutive numbers.
            gap = seq != self._seq + 1 or (self._seq > 0 and not peer.ready)
            if gap:
                self._history.clear()
                self._history_size = 0
                self._history_floor = seq
            previous = self._snapshot or {}
            changes = {}
            for name, value in snapshot.items():
                if name not in previous or _encode(value) != _encode(previous[name]):
                    changes[name] = value
                else:
                    snapshot[name] = previous[name]
            event = {"seq": seq, "changes": changes}
            # The session worker uses JSON's default whitespace when sending its response.
            size = len(json.dumps(snapshot))
            update = _Update(event, snapshot, size, len(json.dumps(event)) + 2)
            self._history.append(update)
            self._history_size += update.size
            while len(self._history) > 1 and (len(self._history) > _HISTORY_COUNT
                                              or self._history_size > _HISTORY_BYTES):
                removed = self._history.popleft()
                self._history_size -= removed.size
                self._history_floor = max(self._history_floor, removed.event["seq"])
            self._seq, self._snapshot, self._snapshot_at = seq, snapshot, monotonic()
            peer.ready = True
            if self._on_state is not None:
                self._on_state(seq, self._instance, snapshot, gap=gap)
            self._changed.notify_all()

    @property
    def connected(self):
        with self._changed:
            return self._peer is not None and self._peer.ready

    def _status(self):
        now = monotonic()
        peer = self._peer
        connected = peer is not None and peer.ready
        age = None if self._snapshot_at is None else int((now - self._snapshot_at) * 1000)
        if self._paused and not self._closed:
            state, freshness = "paused", "unknown" if age is None else "stale"
        elif connected:
            fresh = (now - min(peer.heartbeat, peer.advanced) <= _FRESH_FOR
                     and peer.advanced >= self._resumed_at)
            state, freshness = ("connected", "fresh") if fresh else ("stale", "stale")
        elif self._instance is not None or self._closed:
            state, freshness = "disconnected", "unknown" if age is None else "stale"
        else:
            state, freshness = "waiting", "unknown" if age is None else "stale"
        details = {}
        if state == "stale":
            details["staleReason"] = ("resuming" if peer.advanced < self._resumed_at else
                                      "heartbeat" if now - peer.heartbeat > _FRESH_FOR else "mainThread")
        return {**details, "state": state, "processInstance": self._instance, "seq": self._seq, "ageMs": age,
                "freshness": freshness, "connected": connected, "gap": self._history_floor > 0}

    def status(self):
        with self._changed:
            return self._status()

    def snapshot(self):
        with self._changed:
            return {**self._status(), "snapshot": deepcopy(self._snapshot)}

    @staticmethod
    def _validate_cursor(after, timeout_ms, process_instance):
        if not _count(after):
            raise invalid("after")
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= 5000:
            raise invalid("timeoutMs")
        if process_instance is not None and not _matches(SESSION_ID, process_instance):
            raise invalid("processInstance")

    def _gap(self, after, process_instance):
        return (process_instance is not None and process_instance != self._instance
                or not self._history_floor <= after <= self._seq)

    def changes(self, after: int, limit: int = 20, timeout_ms: int = 0, process_instance: Optional[str] = None):
        """Read top-level replacements after a cursor, or return a full snapshot for resync."""
        self._validate_cursor(after, timeout_ms, process_instance)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise invalid("limit")
        with self._changed:
            was_connected = self.connected
            self._changed.wait_for(
                lambda: self._closed or self._paused or self._seq != after or self._gap(after, process_instance)
                or self.connected != was_connected, timeout_ms / 1000)
            status = self._status()
            if self._gap(after, process_instance):
                return {**status, "gap": True, "events": [], "nextCursor": self._seq,
                        "snapshot": deepcopy(self._snapshot)}
            events = []
            page_size, cursor = 0, after
            for update in self._history:
                seq = update.event["seq"]
                if seq <= after:
                    continue
                if len(events) >= limit or page_size + update.event_size > _PAGE_BYTES:
                    break
                events.append(update.event)
                page_size += update.event_size
                cursor = seq
            return {**status, "gap": False, "events": deepcopy(events), "nextCursor": cursor}

    def wait(self, field: str, expected, after: int, process_instance: str, timeout_ms: int):
        """Match a published field value at a fresh cursor, including transient states."""
        self._validate_cursor(after, timeout_ms, process_instance)
        if process_instance is None:
            raise invalid("processInstance")
        path = condition_path(field)
        if not (type(expected) is bool or type(expected) is int and abs(expected) <= _MAX_SEQUENCE
                or _safe(expected)):
            raise invalid("expected")
        deadline = monotonic() + timeout_ms / 1000
        with self._changed:
            cursor = after
            while True:
                status = self._status()
                gap = self._gap(cursor, process_instance)
                if not gap and status["freshness"] == "fresh":
                    for update in self._history:
                        seq = update.event["seq"]
                        if seq <= cursor:
                            continue
                        cursor = seq
                        value = _value_at(update.snapshot, path)
                        if type(value) is type(expected) and value == expected:
                            return {**status, "gap": False, "matched": True,
                                    "matchSeq": seq, "nextCursor": cursor}
                remaining = deadline - monotonic()
                if gap or self._closed or self._paused or remaining <= 0:
                    return {**status, "gap": gap, "matched": False, "matchSeq": None,
                            "nextCursor": self._seq if gap else cursor}
                self._changed.wait(remaining)

    def request(self, identity: str, action: str, params: dict, timeout: float = 5, *, trace_id=None):
        """Send one RPC. Any interruption after a write attempt leaves its outcome unknown."""
        if (type(identity) is not str or not identity.strip() or len(identity) > 128
                or not identity.isprintable()):
            raise invalid("requestId")
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise invalid("timeout")
        params = validate_params("runtime", action, params)
        if trace_id is not None and not _matches(SESSION_ID, trace_id):
            raise invalid("traceId")
        wire_id = trace_id or secrets.token_hex(16)
        packet = _encode({"type": "request", "id": wire_id, "action": action, "params": params})
        if len(packet) > _MAX_REQUEST:
            raise invalid("params")
        deadline = monotonic() + timeout
        if not self._rpc.acquire(timeout=timeout):
            raise SessionError("SDK_BUSY", "Another Debug SDK request is in progress.", 3)
        try:
            with self._changed:
                mutation = action != "inspect"
                if mutation and identity in self._mutations:
                    raise SessionError("SDK_DUPLICATE_REQUEST", "This Debug SDK mutation ID was already sent.", 3)
                status = self._status()
                if self._paused:
                    raise SessionError("DEBUGGER_STOPPED", "Continue the current debugger stop first.", 3)
                if not status["connected"]:
                    raise SessionError("SDK_UNAVAILABLE", "The Debug SDK stream is disconnected.", 3)
                if status["freshness"] != "fresh":
                    raise SessionError("SDK_STALE", "The Debug SDK stream has no recent main-thread progress.", 3)
                if monotonic() >= deadline:
                    raise SessionError("SDK_BUSY", "The Debug SDK request expired before sending.", 3)
                if mutation:
                    if len(self._mutations) >= _MAX_MUTATIONS:
                        raise SessionError("SDK_CAPACITY", "The Debug SDK lease reached its mutation limit.", 3)
                    self._mutations.add(identity)
                peer = self._peer
                pending = _Pending(peer, wire_id)
                self._pending = pending
            disconnect_reason = None
            try:
                with peer.writes:
                    peer.conn.sendall(packet + b"\n")
                with self._changed:
                    self._changed.wait_for(lambda: pending.reply is not None or self._peer is not peer
                                           or wire_id in self._interrupted,
                                           max(0, deadline - monotonic()))
                    if wire_id in self._interrupted:
                        raise SessionError("DEBUGGER_STOPPED",
                                           "Paused during a request. Outcome unknown. Inspect state after continuing.", 3)
                    if pending.reply is None:
                        raise _unknown()
            except OSError:
                disconnect_reason = "ioError"
                raise _unknown() from None
            finally:
                with self._changed:
                    if pending.reply is None and self._peer is peer and wire_id not in self._interrupted:
                        self._detach_peer(peer, disconnect_reason)
                        _shutdown(peer.conn)
                    self._pending = None
            if "error" in pending.reply:
                raise SessionError("RUNTIME_" + pending.reply["error"], "The Debug SDK rejected this operation.", 2)
            return pending.reply["snapshot"]
        finally:
            self._rpc.release()

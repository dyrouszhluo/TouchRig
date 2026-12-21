"""Own Studio's temporary Pencil Pad listeners for a single project."""

from __future__ import annotations

import ipaddress
import socket
import threading
import time

from . import pad, sessions
from .session_protocol import SESSION_ID, SessionError, finite, invalid, lease, ok

_LIFETIME = 600
_CHECK_INTERVAL = 0.2


def _request(args):
    action = args.get("action")
    if action not in ("start", "status", "stop"):
        raise invalid("action")
    fields = {"action", "sessionId"}
    if action == "start":
        fields.update(("bind", "allowLan"))
    if args.keys() != fields:
        raise invalid("Pencil Pad request")
    session_id = args["sessionId"]
    if type(session_id) is not str or not SESSION_ID.fullmatch(session_id):
        raise invalid("sessionId")
    if action == "start":
        bind, allow_lan = args["bind"], args["allowLan"]
        if type(allow_lan) is not bool:
            raise invalid("allowLan")
        if type(bind) is not str:
            raise invalid("bind")
        try:
            pad._check_bind(bind, allow_lan)
        except ValueError:
            raise invalid("bind") from None
        address = ipaddress.IPv4Address(bind)
        if bind != "127.0.0.1" and not any(
            net.network_address < address < net.broadcast_address for net in pad.PRIVATE_NETWORKS
        ):
            raise invalid("bind")
    return action, session_id


def _running_deadline(store, session_id):
    # Session records are replaced atomically. An observer need not wait on
    # the project lock or perform the recovery work of the public status API.
    try:
        directory, record = store.load(session_id)
        session = record["session"]
        expires = session.get("expiresAt")
        if (session.get("state") != "running" or not finite(expires) or expires <= time.time()):
            return 0
        try:
            with lease(directory / "worker.lock", nonblocking=True):
                return 0
        except BlockingIOError:
            return time.monotonic() + (expires - time.time())
    except (OSError, SessionError):
        return 0


def _qr(url):
    try:
        from .pad_qr import data_uri
    except ImportError:
        return None
    return data_uri(url)


class _Listener(pad._Server):
    def __init__(self, store, session_id, bind, deadline):
        self._store = store
        self._sockets = set()
        self._sockets_lock = threading.Lock()
        super().__init__((bind, 0), store.project, session_id, pad._load_assets(), 0)
        self.deadline = deadline
        self.thread = threading.Thread(target=self._run, name="apploop-pencil-pad", daemon=True)

    def process_request(self, request, client_address):
        with self._sockets_lock:
            self._sockets.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self._sockets_lock:
                self._sockets.discard(request)

    def server_close(self):
        # Revoke the token and unblock incomplete headers and bodies, including
        # clients sending bytes periodically to keep their read timeout fresh.
        self.deadline = 0
        super().server_close()
        with self._sockets_lock:
            for connection in self._sockets:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()

    def _run(self):
        next_check = time.monotonic() + _CHECK_INTERVAL
        try:
            while True:
                now = time.monotonic()
                if now >= self.deadline:
                    break
                if now >= next_check:
                    if _running_deadline(self._store, self.session_id) <= time.monotonic():
                        break
                    next_check = now + _CHECK_INTERVAL
                    continue
                self.timeout = max(0, min(self.deadline, next_check) - now)
                self.handle_request()
        except Exception:
            # A storage or listener failure ends this pairing.
            pass
        finally:
            self.server_close()

    def revoke(self):
        self.deadline = 0


class Pairings:
    def __init__(self, project):
        self.project = project
        self._lock = threading.Lock()
        self._listeners = {}
        self._closed = False

    def request(self, args):
        action, session_id = _request(args)
        with self._lock:
            if self._closed:
                raise SessionError("STUDIO_CLOSED", "Studio is closing.", 3)
            self._listeners = {key: listener for key, listener in self._listeners.items()
                               if listener.thread.is_alive()}
            listener = self._listeners.get(session_id)
            if action == "start":
                if listener is not None:
                    if time.monotonic() < listener.deadline:
                        raise SessionError(
                            "PAD_ALREADY_ACTIVE", "A Pencil Pad is already paired with this session.", 3,
                        )
                    self._stop(session_id)
                return self._start(session_id, args["bind"])
            if listener is not None and (
                action == "stop" or time.monotonic() >= listener.deadline
                or _running_deadline(listener._store, session_id) <= time.monotonic()
            ):
                self._stop(session_id)
                listener = None
            return self._status(listener)

    @staticmethod
    def _status(listener):
        remaining = listener.deadline - time.monotonic() if listener else 0
        return ok(active=remaining > 0, remainingSeconds=max(0, int(remaining)))

    def _start(self, session_id, bind):
        deadline = time.monotonic() + _LIFETIME
        store = sessions.Store(self.project)
        deadline = min(deadline, _running_deadline(store, session_id))
        if deadline <= time.monotonic():
            raise SessionError("SESSION_NOT_RUNNING", "The selected AppLoop session is not running.", 3)
        try:
            listener = _Listener(store, session_id, bind, deadline)
        except OSError:
            raise SessionError("PAD_UNAVAILABLE", "The Pencil Pad could not open on the requested address.", 3) from None
        try:
            listener.thread.start()
        except BaseException:
            listener.server_close()
            raise
        self._listeners[session_id] = listener
        url = f"{listener.origin}/#token={listener.token}"
        try:
            qr = _qr(url)
            result = self._status(listener)
            if result["active"]:
                return {**result, "url": url, "qr": qr}
        except BaseException:
            self._stop(session_id)
            raise
        self._stop(session_id)
        raise SessionError("SESSION_NOT_RUNNING", "The selected AppLoop session is not running.", 3)

    def stop(self, session_id):
        with self._lock:
            self._stop(session_id)

    def _stop(self, session_id):
        listener = self._listeners.pop(session_id, None)
        if listener is not None:
            listener.revoke()
            listener.thread.join()

    def close(self):
        with self._lock:
            self._closed = True
            for listener in self._listeners.values():
                listener.revoke()
            for listener in self._listeners.values():
                listener.thread.join()
            self._listeners.clear()

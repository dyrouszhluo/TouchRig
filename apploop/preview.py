"""Request per-frame app previews over a private, in-memory loopback channel."""

from __future__ import annotations

import hmac
import secrets
import socket
import struct
import time

_FRAME_LIMIT = 2 * 1024 * 1024
_CAPTURE_TIMEOUT = 1.25
_HANDSHAKE_TIMEOUT = 0.15
_POLL = 0.05


def _remaining(deadline, cancelled):
    if cancelled():
        raise InterruptedError("App preview cancelled.")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(remaining, _POLL)


def _receive(conn, size, deadline, cancelled):
    data = bytearray(size)
    view = memoryview(data)
    while view:
        conn.settimeout(_remaining(deadline, cancelled))
        try:
            count = conn.recv_into(view)
        except socket.timeout:
            continue
        if not count:
            raise ConnectionError
        view = view[count:]
    return bytes(data)


class Preview:
    """One authenticated app connection, owned and used by a single worker."""

    def __init__(self):
        self._child_proof = secrets.token_hex(32).encode("ascii")
        self._host_proof = secrets.token_hex(32).encode("ascii")
        self._listener = None
        self._peer = None

    def __enter__(self) -> Preview:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(4)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        return self

    def __exit__(self, *_exc):
        self._disconnect()
        self._listener.close()
        self._listener = None

    @property
    def env(self):
        return {
            "APPLOOP_PREVIEW_PORT": str(self._listener.getsockname()[1]),
            "APPLOOP_PREVIEW_TOKEN": (self._child_proof + self._host_proof).decode("ascii"),
        }

    def _disconnect(self):
        if self._peer is not None:
            self._peer.close()
            self._peer = None

    def _connect(self, deadline, cancelled):
        while self._peer is None:
            self._listener.settimeout(_remaining(deadline, cancelled))
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            try:
                end = min(deadline, time.monotonic() + _HANDSHAKE_TIMEOUT)
                proof = _receive(conn, len(self._child_proof), end, cancelled)
                if hmac.compare_digest(proof, self._child_proof):
                    conn.settimeout(_remaining(end, cancelled))
                    conn.sendall(self._host_proof)
                    self._peer = conn
            except InterruptedError:
                raise
            except OSError:
                pass
            finally:
                if self._peer is not conn:
                    conn.close()

    def capture(self, cancelled):
        deadline = time.monotonic() + _CAPTURE_TIMEOUT
        try:
            self._connect(deadline, cancelled)
            self._peer.settimeout(_remaining(deadline, cancelled))
            self._peer.sendall(b"J")
            size, = struct.unpack("!I", _receive(self._peer, 4, deadline, cancelled))
            if size:
                if not 5 <= size <= _FRAME_LIMIT:
                    raise ValueError
                frame = _receive(self._peer, size, deadline, cancelled)
                if frame.startswith(b"\xff\xd8\xff") and frame.endswith(b"\xff\xd9"):
                    _remaining(deadline, cancelled)
                    return frame
                raise ValueError
        except InterruptedError:
            self._disconnect()
            raise
        except (OSError, ValueError):
            self._disconnect()
        raise RuntimeError("The app preview is unavailable.")

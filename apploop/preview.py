"""Request per-frame app previews over a private, in-memory loopback channel."""

from __future__ import annotations

import base64
import hmac
import json
import re
import secrets
import socket
import struct
import time
import unicodedata

_FRAME_LIMIT = 2 * 1024 * 1024
_INSPECTION_LIMIT = 3 * 1024 * 1024
_NODE_LIMIT = 350
_VIEWPORT_LIMIT = 16384
_CAPTURE_TIMEOUT = 1.25
_HANDSHAKE_TIMEOUT = 0.15
_POLL = 0.05
_IDENTIFIER = re.compile(
    r"(?!(?:[A-Fa-f0-9]{16,}|[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12})\Z)"
    r"[A-Za-z_][A-Za-z_0-9.-]{0,79}"
)
_FRAME_KEYS = {"mimeType", "data", "width", "height", "unit", "nodes", "truncated", "consistency", "capturedAt"}
_NODE_KEYS = {"index", "parent", "class", "bounds", "clickable", "enabled", "scrollable"}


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


def _is_jpeg(frame):
    return frame.startswith(b"\xff\xd8\xff") and frame.endswith(b"\xff\xd9")


def _validate_preview(frame):
    if not _is_jpeg(frame):
        raise ValueError
    return frame


def _bounded_jpeg(frame):
    """Read dimensions from the SOF0/SOF2 marker emitted by UIKit."""
    if not _is_jpeg(frame):
        return False
    offset = 2
    while offset + 4 <= len(frame) and frame[offset] == 0xFF:
        marker = frame[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker in (0, 0xD8, 0xD9, 0xDA):
            break
        size, = struct.unpack_from("!H", frame, offset + 2)
        if size < 2 or offset + 2 + size > len(frame):
            break
        if marker in (0xC0, 0xC2) and size >= 8:
            height, width = struct.unpack_from("!HH", frame, offset + 5)
            return 0 < width <= 1200 and 0 < height <= 850
        offset += 2 + size
    return False


def _number(value, maximum):
    return type(value) in (int, float) and 0 <= value <= maximum


def _plain_text(value, limit):
    return (
        isinstance(value, str) and 0 < len(value) <= limit
        and all(unicodedata.category(char) not in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in value)
    )


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _validate_inspection(payload):
    record = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(record, dict) or record.keys() != _FRAME_KEYS:
        raise ValueError
    width, height = record["width"], record["height"]
    captured_at = record["capturedAt"]
    if (
        record["mimeType"] != "image/jpeg" or record["unit"] != "pt" or record["consistency"] != "sameTurn"
        or not _number(width, _VIEWPORT_LIMIT) or width == 0
        or not _number(height, _VIEWPORT_LIMIT) or height == 0
        or type(captured_at) is not int or not 0 < captured_at < 2**53
        or type(record["truncated"]) is not bool
    ):
        raise ValueError
    nodes = record["nodes"]
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= _NODE_LIMIT:
        raise ValueError
    for index, node in enumerate(nodes):
        if not isinstance(node, dict) or node.keys() - {"identifier", "label"} != _NODE_KEYS:
            raise ValueError
        parent = node["parent"]
        valid_parent = parent is None if index == 0 else type(parent) is int and 0 <= parent < index
        if (
            type(node["index"]) is not int or node["index"] != index or not valid_parent
            or not _plain_text(node["class"], 160)
            or any(type(node[key]) is not bool for key in ("clickable", "enabled", "scrollable"))
        ):
            raise ValueError
        bounds = node["bounds"]
        if (
            not isinstance(bounds, list) or len(bounds) != 4
            or not all(_number(value, limit) for value, limit in zip(bounds, (width, height, width, height)))
            or not (bounds[0] < bounds[2] and bounds[1] < bounds[3])
            or (index == 0 and bounds != [0, 0, width, height])
        ):
            raise ValueError
        if "identifier" in node:
            identifier = node["identifier"]
            if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
                raise ValueError
        if "label" in node and not _plain_text(node["label"], 96):
            raise ValueError
    encoded = record["data"]
    if not isinstance(encoded, str) or len(encoded) > 4 * ((_FRAME_LIMIT + 2) // 3):
        raise ValueError
    jpeg = base64.b64decode(encoded, validate=True)
    if len(jpeg) > _FRAME_LIMIT or not _bounded_jpeg(jpeg):
        raise ValueError
    return record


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

    def _request(self, opcode, limit, minimum, validate, unavailable, cancelled):
        deadline = time.monotonic() + _CAPTURE_TIMEOUT
        try:
            self._connect(deadline, cancelled)
            self._peer.settimeout(_remaining(deadline, cancelled))
            self._peer.sendall(opcode)
            size, = struct.unpack("!I", _receive(self._peer, 4, deadline, cancelled))
            if size:
                if not minimum <= size <= limit:
                    raise ValueError
                result = validate(_receive(self._peer, size, deadline, cancelled))
                _remaining(deadline, cancelled)
                return result
        except InterruptedError:
            self._disconnect()
            raise
        except (OSError, ValueError, RecursionError):
            self._disconnect()
        raise RuntimeError(unavailable)

    def capture(self, cancelled):
        return self._request(b"J", _FRAME_LIMIT, 5, _validate_preview, "The app preview is unavailable.", cancelled)

    def freeze(self, cancelled):
        """Read one bounded JPEG and hierarchy captured in one app main-queue turn."""
        return self._request(
            b"F", _INSPECTION_LIMIT, 1, _validate_inspection, "The app inspection frame is unavailable.", cancelled
        )

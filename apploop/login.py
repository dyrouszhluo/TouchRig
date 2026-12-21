from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_ALLOWED_STATUS = frozenset({200, 401, 403, 408, 500})
_MAX_BODY_BYTES = 64 * 1024


class LoginServer:
    def __init__(self, status: int, expected: str) -> None:
        if isinstance(status, bool) or not isinstance(status, int) or status not in _ALLOWED_STATUS:
            raise ValueError(f"status must be one of {sorted(_ALLOWED_STATUS)}")
        if not isinstance(expected, str):
            raise ValueError("expected must be a str")

        self._status = status
        self._expected = expected
        self._expected_digest = hashlib.sha256(expected.encode("utf-8")).hexdigest()
        self._route = f"/{secrets.token_hex(8)}/login"
        self._lock = threading.Lock()
        self._count = 0
        self._all_matched = True
        self._events: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    @property
    def matched(self) -> bool:
        with self._lock:
            return self._count > 0 and self._all_matched

    @property
    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)

    def _record(self, method: str, path: str, status: int, matched: bool, code_digest: str | None) -> None:
        with self._lock:
            if method == "POST" and path == self._route:
                self._count += 1
                if not matched:
                    self._all_matched = False
            self._events.append(
                {
                    "ts": round(time.time(), 3),
                    "method": method,
                    "routeMatched": path == self._route,
                    "status": status,
                    "matched": matched,
                    "codeDigest": code_digest,
                }
            )

    def __enter__(self) -> LoginServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                if self.path != parent._route:
                    parent._record("POST", self.path, 404, False, None)
                    self._send_json(404, {"error": "not_found"})
                    return

                length_hdr = self.headers.get("Content-Length", "0")
                try:
                    length = int(length_hdr)
                except ValueError:
                    length = -1
                if length < 0 or length > _MAX_BODY_BYTES:
                    parent._record("POST", self.path, 400, False, None)
                    self._send_json(400, {"error": "invalid_length"})
                    return

                raw = self.rfile.read(length) if length > 0 else b""
                code_digest: str | None = None
                is_match = False
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("code"), str):
                        code_val = parsed["code"]
                        code_digest = hashlib.sha256(code_val.encode("utf-8")).hexdigest()
                        is_match = code_val == parent._expected
                except (UnicodeDecodeError, json.JSONDecodeError):
                    is_match = False

                parent._record("POST", self.path, parent._status, is_match, code_digest)
                self._send_json(parent._status, {"ok": parent._status == 200})

            def do_GET(self) -> None:
                parent._record("GET", self.path, 405, False, None)
                self._send_json(405, {"error": "method_not_allowed"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._httpd.server_address[1]
        self.url = f"http://127.0.0.1:{port}{self._route}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

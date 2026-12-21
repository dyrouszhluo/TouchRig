"""Serve the short-lived Apple Pencil companion for one simulator session."""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import sessions
from .session_protocol import REQUEST_LIMIT, SESSION_ID, SessionError, validate

ROOT = Path(__file__).resolve().parents[1]
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/pad.css": ("pad.css", "text/css; charset=utf-8"),
    "/pad.js": ("pad.js", "text/javascript; charset=utf-8"),
}
PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
MAX_POINT_TIME = 3600
MAX_LIFETIME = 3600
RECEIPT_COUNTS = (
    "strokeCount", "injectedStrokeCount", "pointCount", "sdkPosted",
    "hoverCount", "cancelCount",
)
RECEIPT_FLAGS = ("canvasFound", "cursorVisible", "cancelled", "hover")
SESSION_ERRORS = {
    "SESSION_NOT_FOUND": (410, "The paired session is no longer available."),
    "SESSION_NOT_RUNNING": (410, "The paired session has ended."),
    "SESSION_UNAVAILABLE": (503, "The simulator session did not respond."),
    "MISSING_CAPABILITY": (503, "The Pencil adapter is unavailable."),
    "INVALID_ARGUMENTS": (400, "The Pencil command was invalid."),
    "BRIDGE_UNAVAILABLE": (503, "The Pencil adapter is unavailable."),
    "BRIDGE_REJECTED": (422, "The Pencil adapter rejected the command. Check for a foreground PencilKit canvas."),
    "BRIDGE_TIMEOUT": (504, "The Pencil adapter did not confirm delivery in time."),
}


def _check_bind(bind, allow_lan):
    try:
        address = ipaddress.IPv4Address(bind)
    except (TypeError, ValueError):
        raise ValueError("Choose a specific IPv4 address for the Pencil Pad.") from None
    if str(address) != bind:
        raise ValueError("Choose a specific IPv4 address for the Pencil Pad.")
    if address.is_loopback:
        return
    if not allow_lan or not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError("Use --allow-lan and a specific private IPv4 address for iPad access.")


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _receipt(raw):
    if type(raw) is not dict:
        return {}
    safe = {"layer": "pencilkit-document", "nativePencil": False}
    for key in RECEIPT_COUNTS:
        value = raw.get(key)
        if type(value) is int and 0 <= value < 2**53:
            safe[key] = value
    for key in RECEIPT_FLAGS:
        if type(raw.get(key)) is bool:
            safe[key] = raw[key]
    return safe


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False
    request_queue_size = 8
    daemon_threads = True

    def __init__(self, address, project, session_id, assets, lifetime):
        self.project = project
        self.session_id = session_id
        self.assets = assets
        self.token = secrets.token_urlsafe(32)
        self.commands = threading.Lock()
        self.connections = threading.BoundedSemaphore(8)
        super().__init__(address, _Handler)
        host, port = self.server_address
        self.host = host if port == 80 else f"{host}:{port}"
        self.origin = f"http://{self.host}"
        self.deadline = time.monotonic() + lifetime

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "AppLoop"
    sys_version = ""

    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._error(code, "HTTP_ERROR", "The request could not be accepted.")

    def _send(self, code, kind, data):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, data):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(data, separators=(",", ":")).encode())

    def _error(self, code, label, message, exit_code=None):
        if exit_code is None:
            exit_code = 3 if code in (401, 403, 409, 410, 503) else 2
        self._json(code, {"error": {"code": label, "message": message}, "exitCode": exit_code})

    def _expired(self):
        if time.monotonic() >= self.server.deadline:
            self._error(410, "PAD_EXPIRED", "This Pencil Pad link has expired.")
            return True
        return False

    def _guard(self, browser_origin=False):
        origins = self.headers.get_all("Origin")
        if (self.headers.get_all("Host") != [self.server.host]
                or ((browser_origin or origins is not None) and origins != [self.server.origin])):
            self._error(403, "BAD_ORIGIN", "Open the original Pencil Pad URL.")
            return False
        return not self._expired()

    def do_GET(self):
        if not self._guard():
            return
        asset = self.server.assets.get(self.path)
        if asset is None:
            self._error(404, "NOT_FOUND", "This page is unavailable.")
            return
        self._send(200, *asset)

    def do_POST(self):
        if not self._guard(browser_origin=True):
            return
        if self.path != "/api/pencil":
            self._error(404, "NOT_FOUND", "This action is unavailable.")
            return
        tokens = self.headers.get_all("X-AppLoop-Token") or []
        if (len(tokens) != 1 or not tokens[0].isascii()
                or not secrets.compare_digest(tokens[0], self.server.token)):
            self._error(401, "PAD_LINK_REQUIRED", "Open the complete Pencil Pad link.")
            return
        content_types = self.headers.get_all("Content-Type") or []
        if (len(content_types) != 1 or self.headers.get_content_type() != "application/json"
                or self.headers.get_content_charset("utf-8") != "utf-8"
                or self.headers.get_all("Transfer-Encoding")
                or self.headers.get_all("Content-Encoding")):
            self._error(415, "JSON_REQUIRED", "Send a UTF-8 JSON command.")
            return
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
            self._error(411, "LENGTH_REQUIRED", "A valid request length is required.")
            return
        size = int(lengths[0])
        if size > REQUEST_LIMIT:
            self._error(413, "TOO_LARGE", "The Pencil command exceeds the size limit.")
            return
        try:
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("Incomplete body.")
            payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
            if type(payload) is not dict or not payload.keys() <= {"action", "points", "requestId"}:
                raise ValueError("Invalid payload.")
            request_id = payload.get("requestId")
            if type(request_id) is not str or not re.fullmatch(r"[a-f0-9]{32}", request_id):
                raise ValueError("Invalid request identifier.")
            args = validate("pencil", {**payload, "sessionId": self.server.session_id,
                                       "requestId": f"pad-{request_id}"})
            if args.get("points") and args["points"][-1]["time"] > MAX_POINT_TIME:
                raise ValueError("Invalid point time.")
        except (ValueError, RecursionError, SessionError):
            self._error(400, "INVALID_COMMAND", "The Pencil command or its point order is invalid.")
            return
        except OSError:
            self._error(408, "REQUEST_TIMEOUT", "The Pencil command did not arrive in time.")
            return
        if not self.server.commands.acquire(blocking=False):
            self._error(409, "PAD_BUSY", "Another Pencil command is still in progress.")
            return
        try:
            if not self._expired():
                result = sessions.call(self.server.project, "pencil", args)
                self._send_result(result)
        finally:
            self.server.commands.release()

    def _send_result(self, result):
        if result.get("ok") is True:
            receipt = _receipt(result.get("receipt"))
            self._json(200, {"ok": True, "exitCode": 0, "receipt": receipt,
                             "remainingSeconds": max(0, int(self.server.deadline - time.monotonic()))})
            return
        label = result.get("error", {}).get("code")
        if label in SESSION_ERRORS:
            code, message = SESSION_ERRORS[label]
            self._error(code, label, message, exit_code=result["exitCode"])
            return
        self._error(502, "PENCIL_DELIVERY_FAILED", "The simulator did not confirm Pencil delivery.", 4)


def _load_assets():
    asset_root = ROOT / "providers" / "pencil-pad" / "assets"
    return {route: (kind, (asset_root / name).read_bytes()) for route, (name, kind) in ASSETS.items()}


def serve(project: Path, session_id: str, bind="127.0.0.1", port=0, seconds=600, allow_lan=False) -> int:
    """Print a short-lived browser link for an already running session."""
    try:
        _check_bind(bind, allow_lan)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Choose a port from 0 through 65535.")
        if type(seconds) is not int or not 1 <= seconds <= MAX_LIFETIME:
            raise ValueError("Choose a Pencil Pad lifetime from 1 through 3600 seconds.")
        if type(session_id) is not str or not SESSION_ID.fullmatch(session_id):
            raise ValueError("Choose a valid AppLoop session ID.")
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2

    result = sessions.call(project, "status", {"sessionId": session_id})
    if not result.get("ok"):
        print("The selected AppLoop session is unavailable.", file=sys.stderr)
        return result["exitCode"]
    session = result["session"]
    lifetime = min(seconds, session["expiresAt"] - time.time())
    if session["state"] != "running" or lifetime <= 0:
        print("The selected AppLoop session is not running.", file=sys.stderr)
        return 3

    try:
        with _Server((bind, port), project, session_id, _load_assets(), lifetime) as server:
            if not ipaddress.IPv4Address(bind).is_loopback:
                print("LAN access is unencrypted. Open the link only on a trusted network.", file=sys.stderr)
            print(f"{server.origin}/#token={server.token}", flush=True)
            while (remaining := server.deadline - time.monotonic()) > 0:
                server.timeout = remaining
                server.handle_request()
    except KeyboardInterrupt:
        return 0
    except OSError:
        print("The Pencil Pad could not load its assets or bind to the requested address.", file=sys.stderr)
        return 3
    return 0

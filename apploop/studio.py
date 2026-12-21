"""Serve the AppLoop Studio shell and project-scoped controls on loopback."""

from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import re
import secrets
import signal
from socketserver import TCPServer
import stat
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, review, studio_layout
from .studio_lab import MobileLab
from .core import Engine
from .inventory import STUDIO_TOOLS
from .pairing import Pairings
from .session_protocol import DIGEST, PREVIEW_LIMIT, REQUEST_LIMIT, REQUIRED, SESSION_ID, SessionError

ROOT = Path(__file__).resolve().parents[1]
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/review.js": ("review.js", "text/javascript; charset=utf-8"),
    "/review.css": ("review.css", "text/css; charset=utf-8"),
    "/evidence.js": ("evidence.js", "text/javascript; charset=utf-8"),
    "/evidence.css": ("evidence.css", "text/css; charset=utf-8"),
    "/inventory.js": ("inventory.js", "text/javascript; charset=utf-8"),
    "/virtual-pencil.js": ("virtual-pencil.js", "text/javascript; charset=utf-8"),
    "/virtual-pencil.css": ("virtual-pencil.css", "text/css; charset=utf-8"),
    "/studio.js": ("studio.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/icons.svg": ("icons.svg", "image/svg+xml"),
    "/phone.svg": ("phone.svg", "image/svg+xml"),
    "/tablet.svg": ("tablet.svg", "image/svg+xml"),
}
_ASSET_LIMIT = 2 * 1024 * 1024
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob: data:; connect-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
_JSON_TYPE = re.compile(r'application/json(?:\s*;\s*charset\s*=\s*(?:"utf-8"|utf-8))?', re.I)
_PREVIEW_PATH = "/api/preview/"
_LAYOUT_PATH = "/api/layout"
_PAD_PATH = "/api/pad"


def _read_asset(directory: Path, name: str) -> bytes:
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            entry = os.fstat(stream.fileno())
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                raise OSError("Invalid Studio asset.")
            body = stream.read(_ASSET_LIMIT + 1)
            if len(body) > _ASSET_LIMIT:
                raise OSError("Studio asset exceeds its size limit.")
            return body
    finally:
        os.close(folder)


class _StudioServer(ThreadingHTTPServer):
    # Chrome can open six connections per origin while restoring a tab.
    # Keep the stylesheet / script burst out of the TCP listen limit.
    request_queue_size = 32
    timeout = 0.2

    def server_bind(self):
        # This service only listens on numeric loopback. HTTPServer's
        # reverse DNS lookup can stall startup on an offline or hosted Mac.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(self, engine: Engine, port: int, assets: Path):
        self.engine = engine
        self.lab = None
        self.assets = {route: (_read_asset(assets, name), media_type)
                       for route, (name, media_type) in _ASSETS.items()}
        self.token = secrets.token_hex(32)
        self.pairings = Pairings(engine.project)
        super().__init__(("127.0.0.1", port), _StudioRequest)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def shutdown(self):
        super().shutdown()
        self.pairings.close()

    def server_close(self):
        self.pairings.close()
        super().server_close()

    def handle_error(self, request, client_address):
        # Disconnected clients must not send request details to stderr.
        pass


class _StudioRequest(BaseHTTPRequestHandler):
    timeout = 5
    server_version = "AppLoop Studio"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._error(code, "INVALID_REQUEST", "Studio could not handle the HTTP request.")

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, result):
        try:
            body = json.dumps(result, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            self._error(500, "STUDIO_ERROR", "Studio could not encode the response.", 4)
            return
        self._send(status, "application/json; charset=utf-8", body)

    def _error(self, status, code, message, exit_code=2):
        self._json(status, {"error": {"code": code, "message": message}, "exitCode": exit_code})

    def _not_found(self):
        self._error(404, "NOT_FOUND", "Studio route not found.")

    def _same_origin(self):
        host = self.headers.get_all("Host", [])
        origin = self.headers.get_all("Origin", [])
        if host == [self.server.host] and origin in ([], [self.server.origin]):
            return True
        self._error(403, "ORIGIN_FORBIDDEN", "Studio only accepts requests from its loopback origin.", 3)
        return False

    def _authorized(self):
        tokens = self.headers.get_all("X-AppLoop-Token", [])
        if len(tokens) == 1 and DIGEST.fullmatch(tokens[0]) and hmac.compare_digest(tokens[0], self.server.token):
            return True
        self._error(403, "TOKEN_REQUIRED", "Studio requires a valid launch token.", 3)
        return False

    def do_GET(self):
        if not self._same_origin():
            return
        asset = self.server.assets.get(self.path)
        if asset is not None:
            body, media_type = asset
            self._send(200, media_type, body)
            return
        if not self.path.startswith("/api/"):
            self._not_found()
            return
        if not self._authorized():
            return
        if self.path == "/api/info":
            lab = self.server.lab
            self._json(200, {"ok": True, "exitCode": 0, "version": "P2", "productVersion": __version__,
                             **({"mobileLabSeconds": int(lab.remaining)} if lab else {}),
                             "projectName": self.server.engine.project.name,
                             "projectId": self.server.engine.project_id})
            return
        if self.path == _LAYOUT_PATH:
            self._json(200, {"ok": True, "exitCode": 0, "layout": studio_layout.load(self.server.engine)})
            return
        session_id = self.path[len(_PREVIEW_PATH):]
        if self.path.startswith(_PREVIEW_PATH) and SESSION_ID.fullmatch(session_id):
            if self.server.lab and not self.server.lab.allows("preview", {"sessionId": session_id}):
                self._not_found()
                return
            self._preview(session_id)
        else:
            self._not_found()

    def do_POST(self):
        if not self._same_origin() or not self._authorized():
            return
        action = self.path[len("/api/"):]
        lab = self.server.lab
        known = (action in REQUIRED or action in review.STUDIO or action in STUDIO_TOOLS or action in ("layout", "pad")
                 or lab and action in ("lab_check", "lab_end"))
        if not self.path.startswith("/api/") or not known:
            self._not_found()
            return
        args = self._read_json()
        if args is None:
            return
        if action == "android_stream" and (
                set(args) != {"serial", "leaseId", "package", "operation"}
                or args["operation"] != "snapshot"
                or not isinstance(args["leaseId"], str) or not SESSION_ID.fullmatch(args["leaseId"])):
            self._error(403, "STREAM_READ_ONLY", "Studio only reads live snapshots on project leases.", 3)
            return
        if action == "android_timeline" and (
                "allowDevice" in args or not isinstance(args.get("leaseId"), str)
                or not SESSION_ID.fullmatch(args["leaseId"])):
            self._error(403, "LEASE_REQUIRED", "Select a Studio emulator lease.", 3)
            return
        if action == "debug" and args.get("operation") not in ("status", "threads", "stack"):
            self._error(403, "DEBUG_READ_ONLY", "Use the CLI or MCP to control the debugger.", 3)
            return
        if lab and not lab.allows(action, args):
            self._error(403, "LAB_TARGET_ONLY", "This demo is limited to its two temporary devices.", 3)
            return
        if lab and action == "lab_end":
            lab.stop.set()
            self._json(200, {"ok": True, "exitCode": 0})
            return
        if self.path == _LAYOUT_PATH:
            self._save_layout(args)
            return
        if self.path == _PAD_PATH:
            self._pair_pad(args)
            return
        # Keep taps and RuntimeKit actions in a second tab from changing the
        # test accounts while the same pair is running a regression.
        editing = lab and action in ("lab_check", "android_tap", "tap", "runtime", "review_gesture", "review_freeze")
        if editing and not lab.edits.acquire(blocking=False):
            self._error(409, "LAB_BUSY", "演示设备正在执行另一个操作。", 3)
            return
        try:
            from .sessions import call

            # The session layer owns schema validation and public response fields.
            if lab and action == "devices_list":
                result = lab.devices(self.server.engine)
            elif lab and action == "lab_check":
                result = lab.check(self.server.engine, args)
            elif action in review.STUDIO:
                if lab and "serial" in args and action in ("review_freeze", "review_gesture"):
                    args = {**args, "package": "dev.apploop.androidlab"}
                result = review.studio_call(self.server.engine, action, args)
            elif action in STUDIO_TOOLS:
                result = self.server.engine.call("apploop_" + action, args)
            else:
                result = call(self.server.engine.project, action, args)
            status = {0: 200, 1: 422, 2: 400, 3: 409, 4: 500, 5: 409}[result["exitCode"]]
            if action == "stop" and result.get("ok") is True:
                self.server.pairings.stop(args["sessionId"])
        except Exception:
            self._error(500, "STUDIO_ERROR", "Studio could not complete the operation.", 4)
        else:
            self._json(status, result)
        finally:
            if editing:
                lab.edits.release()

    def _pair_pad(self, args):
        try:
            result = self.server.pairings.request(args)
        except SessionError as error:
            status = {2: 400, 3: 409, 4: 500}[error.exit_code]
            self._error(status, error.code, str(error), error.exit_code)
        except Exception:
            self._error(500, "STUDIO_ERROR", "Studio could not complete the pairing.", 4)
        else:
            self._json(200, result)

    def _save_layout(self, args):
        try:
            if args.keys() != {"layout"}:
                raise ValueError("Invalid layout request.")
            studio_layout.save(self.server.engine, args["layout"])
        except ValueError:
            self._error(400, "INVALID_LAYOUT", "Studio requires a valid canvas layout.")
        except (OSError, SessionError):
            self._error(500, "STUDIO_ERROR", "Studio could not save the canvas layout.", 4)
        else:
            self._json(200, {"ok": True, "exitCode": 0})

    def _read_json(self):
        media_types = self.headers.get_all("Content-Type", [])
        if (len(media_types) != 1 or not _JSON_TYPE.fullmatch(media_types[0])
                or self.headers.get_all("Content-Encoding")):
            self._error(415, "JSON_REQUIRED", "Studio accepts UTF-8 JSON request bodies.")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,20}", lengths[0])):
            self._error(400, "INVALID_LENGTH", "Studio requires a single body length.")
            return None
        size = int(lengths[0])
        if size > REQUEST_LIMIT:
            self._error(413, "BODY_TOO_LARGE", "The Studio request exceeds its size limit.")
            return None
        try:
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError("Incomplete JSON body.")
            args = studio_layout.parse_json(body)
            if isinstance(args, dict):
                return args
        except TimeoutError:
            self._error(408, "BODY_TIMEOUT", "Studio timed out reading the request.")
            return None
        except (ValueError, RecursionError):
            pass
        self._error(400, "INVALID_JSON", "Studio requires a valid JSON object.")
        return None

    def _preview(self, session_id):
        try:
            from .sessions import preview

            body = preview(self.server.engine.project, session_id)
            if (not isinstance(body, bytes) or not 4 <= len(body) <= PREVIEW_LIMIT
                    or not body.startswith(b"\xff\xd8")):
                raise RuntimeError("Invalid preview.")
        except ValueError:
            self._error(404, "PREVIEW_NOT_FOUND", "The preview session was not found.")
        except RuntimeError:
            self._error(409, "PREVIEW_UNAVAILABLE", "The session preview is unavailable.", 3)
        except Exception:
            self._error(500, "STUDIO_ERROR", "Studio could not complete the preview.", 4)
        else:
            self._send(200, "image/jpeg", body)


def serve(project: Path, port: int = 0, open_browser: bool = True, *, pencil: bool = False) -> int:
    """Run Studio until interrupted without changing detached sessions."""
    return _serve(project, port, open_browser, pencil=pencil)


def serve_mobile_lab(project: Path, session_id: str, serial: str, lease_id: str, *,
                     open_browser: bool, stop_event: threading.Event) -> int:
    lab = MobileLab(session_id, serial, lease_id, stop_event)
    return _serve(project, 0, open_browser, lab)


def _serve(project, port, open_browser, lab=None, *, pencil=False):
    if type(port) is not int or not 0 <= port <= 65535:
        print("Studio port must be between 0 and 65535.", file=sys.stderr)
        return 2
    try:
        server = _StudioServer(Engine(project), port, ROOT / "studio")
    except (OSError, RuntimeError):
        print("Studio could not load its assets or bind its loopback port.", file=sys.stderr)
        return 4

    stopping = lab.stop if lab else threading.Event()

    def stop(signum, frame):
        stopping.set()

    previous = {}
    try:
        with server:
            if lab:
                server.lab = lab
                # Finish any in-flight provider calls before removing the private workspace.
                server.daemon_threads = False
                studio_layout.save(server.engine, lab.layout())
            elif threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGINT, signal.SIGTERM):
                    previous[signum] = signal.signal(signum, stop)
            url = f"{server.origin}/#token={server.token}"
            if pencil:
                url += "&pencil=1"
            opened = False
            if open_browser:
                try:
                    opened = webbrowser.open(url)
                except Exception:
                    pass
            if not opened:
                print(url, flush=True)
            while not stopping.is_set() and (not lab or lab.remaining > 0):
                server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return 0

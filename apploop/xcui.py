"""Control the AppLoop UI test runner on an already booted simulator."""

import hmac
import json
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time

from .process_control import signal_group
from .build import _run_cancellable

_PROVIDER = Path(__file__).resolve().parents[1] / "providers" / "xcui"
_MAX_REPLY = 256 * 1024
INPUT_ACTIONS = {"typeText": "text", "swipe": "direction"}
SWIPE_DIRECTIONS = ("up", "down", "left", "right")


def validate_input_action(action, target, arguments):
    argument = INPUT_ACTIONS[action]
    if arguments.keys() != {argument}:
        raise ValueError(f"Expected {argument} for {action}")
    if (not isinstance(target, str) or not target.strip() or len(target) > 256
            or not target.isprintable()):
        raise ValueError("Expected a printable accessibility identifier")
    value = arguments[argument]
    if action == "typeText":
        if not isinstance(value, str) or not 0 < len(value) <= 256 or not value.isprintable():
            raise ValueError("Expected 1–256 printable characters of synthetic text")
    elif value not in SWIPE_DIRECTIONS:
        raise ValueError("Expected swipe direction up, down, left, or right")


class XCUIError(RuntimeError):
    """The XCTest bridge could not complete its request."""


class XCUISession:
    """Query and interact with one foreground app during a device lease."""

    def __init__(self, udid, bundle, work, cancelled):
        if not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", udid):
            raise ValueError("Expected a simulator UDID.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", bundle):
            raise ValueError("Expected an app bundle identifier.")
        self.udid = udid
        self.bundle = bundle
        self.work = Path(work)
        self.cancelled = cancelled
        self._server = None
        self._connection = None
        self._process = None
        self._token = None
        self._buffer = bytearray()
        self._failed = False
        self._derived = None

    def __enter__(self):
        self._check_cancelled()
        self.work.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="xcui-", dir=self.work)).resolve()
        derived = self._derived = directory / "derived"
        cmd = [
            "xcodebuild", "build-for-testing", "-project", str(_PROVIDER / "Bridge.xcodeproj"),
            "-scheme", "AppLoopBridge", "-sdk", "iphonesimulator",
            "-destination", "generic/platform=iOS Simulator", "-derivedDataPath", str(derived),
            "CODE_SIGNING_ALLOWED=NO",
        ]
        try:
            try:
                code, out, err = _run_cancellable(cmd, timeout=150, cancelled=self.cancelled)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise XCUIError("Could not build the XCTest runner.") from exc
            (directory / "build.log").write_text(out + "\n" + err, encoding="utf-8")
            if code:
                raise XCUIError("The XCTest runner build failed.")
            plans = list((derived / "Build" / "Products").glob("*.xctestrun"))
            if len(plans) != 1:
                raise XCUIError("Could not identify the built XCTest plan.")

            self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server.bind(("127.0.0.1", 0))
            self._server.listen(4)
            self._server.settimeout(0.2)
            self._token = secrets.token_hex(32).encode("ascii")
            self._configure(plans[0], self._server.getsockname()[1])
            with (directory / "test.log").open("wb") as log:
                self._process = subprocess.Popen(
                    [
                        "xcodebuild", "test-without-building", "-xctestrun", str(plans[0]),
                        "-destination", f"platform=iOS Simulator,id={self.udid}",
                        "-parallel-testing-enabled", "NO", "-resultBundlePath",
                        str(directory / "test.xcresult"),
                    ],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            return self
        except BaseException:
            self._close()
            raise

    def _configure(self, plan, port):
        with plan.open("rb") as source:
            data = plistlib.load(source)
        # The standalone project emits format 1 and has no target application path.
        target = data.get("Bridge")
        if not isinstance(target, dict) or not target.get("UseUITargetAppProvidedByTests"):
            raise XCUIError("The XCTest plan does not support a runtime target bundle.")
        target.setdefault("EnvironmentVariables", {}).update(
            APPLOOP_XCUI_BUNDLE=self.bundle,
            APPLOOP_XCUI_TOKEN=self._token.decode("ascii"),
            APPLOOP_XCUI_PORT=str(port),
        )
        with plan.open("wb") as output:
            plistlib.dump(data, output)

    def __exit__(self, exc_type, exc, tb):
        self._close()

    def _close(self):
        try:
            self._stop_runner()
        finally:
            derived, self._derived = self._derived, None
            if derived is not None and derived.is_dir() and not derived.is_symlink():
                shutil.rmtree(derived)

    def _stop_runner(self):
        if self._connection is not None:
            try:
                self._connection.sendall(b'{"action":"close"}\n')
            except OSError:
                pass
            finally:
                self._connection.close()
                self._connection = None
        if self._server is not None:
            self._server.close()
            self._server = None
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            signal_group(process, signal.SIGTERM)
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                signal_group(process, signal.SIGKILL)
                process.wait()

    def _check_cancelled(self):
        if self.cancelled and self.cancelled():
            raise InterruptedError("XCTest request cancelled.")

    def _check_wait(self, deadline):
        self._check_cancelled()
        if self._process.poll() is not None:
            raise XCUIError("The XCTest runner exited before replying.")
        if time.monotonic() >= deadline:
            raise XCUIError("The XCTest runner did not reply before the timeout.")

    def _read_line(self, connection, deadline):
        while b"\n" not in self._buffer:
            self._check_wait(deadline)
            try:
                chunk = connection.recv(4096)
            except socket.timeout:
                continue
            if not chunk or len(self._buffer) + len(chunk) > _MAX_REPLY:
                raise XCUIError("The XCTest runner connection closed or sent an oversized reply.")
            self._buffer.extend(chunk)
        line, _, rest = self._buffer.partition(b"\n")
        self._buffer = rest
        return bytes(line)

    def _connect(self):
        deadline = time.monotonic() + 90
        while True:
            self._check_wait(deadline)
            try:
                connection, _ = self._server.accept()
            except socket.timeout:
                continue
            connection.settimeout(0.2)
            try:
                token = self._read_line(connection, min(deadline, time.monotonic() + 1))
                if hmac.compare_digest(token, self._token):
                    self._connection = connection
                    return
            except (OSError, XCUIError):
                pass
            finally:
                if self._connection is None:
                    connection.close()
                    self._buffer.clear()

    def request(self, action, target=None, **arguments):
        """Perform one synchronous UI request."""
        if not isinstance(action, str):
            raise ValueError("Unsupported XCTest request.")
        if action in INPUT_ACTIONS:
            validate_input_action(action, target, arguments)
        elif action not in ("snapshot", "hittable", "tap") or arguments:
            raise ValueError("Unsupported XCTest request.")
        if action != "snapshot" and (not isinstance(target, str) or not 0 < len(target) <= 1024):
            raise ValueError("The action needs an accessibility identifier.")
        if self._server is None or self._failed:
            return {"ok": False, "ready": False, "visible": [], "error": "No active XCTest session."}
        try:
            self._check_cancelled()
            if self._connection is None:
                self._connect()
            payload = json.dumps({"action": action, "target": target, **arguments}, ensure_ascii=False)
            self._connection.sendall(payload.encode("utf-8") + b"\n")
            reply = json.loads(self._read_line(self._connection, time.monotonic() + 30))
            if (not isinstance(reply, dict) or type(reply.get("ok")) is not bool
                    or type(reply.get("ready")) is not bool or type(reply.get("visible")) is not list
                    or not all(isinstance(item, str) for item in reply["visible"])):
                raise XCUIError("Invalid XCTest reply.")
            return {**reply, "error": reply.get("error")}
        except InterruptedError:
            raise
        except (OSError, ValueError, XCUIError) as exc:
            self._failed = True
            return {"ok": False, "ready": False, "visible": [], "error": str(exc)}

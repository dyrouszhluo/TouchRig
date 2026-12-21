"""Own a session's simulator, inputs and app for the lifetime of its lease."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import socket
import stat
import sys
import time
import threading
import uuid
from contextlib import ExitStack
from pathlib import Path

from .app_exit import Launch, alive
from .core import _atomic_json
from .debug_session import SessionDebugger
from .preview import Preview
from .ui_checks import check_evidence
from .session_protocol import (
    IDENTIFIER, MEDIA_DEFAULTS, REQUEST_LIMIT, SessionError, failure, finite, ok,
    read_json, safe_media, validate,
)
from .sessions import (
    CONTROLS, ROOT, Store, _ready, _saved_reply, check_project_path, finish,
    remove_work, request_entry, save,
)

BRIDGE_TIMEOUT = 5
POLL_INTERVAL = 0.20


def app_alive(pid):
    """Probe only the PID returned by this session's launch."""
    try:
        return alive(pid)
    except ValueError as exc:
        raise SessionError("LAUNCH_FAILED", "The app launch returned an invalid process identifier.", 4) from exc


LAB_FIELDS = (
    "videoFrames", "audioPackets", "width", "height", "sampleRate", "strokeCount",
    "pointCount", "nativePencilCount", "sdkCount",
    "forceMinPermille", "forceMaxPermille", "altitudeMinMrad", "altitudeMaxMrad",
    "azimuthMinMrad", "azimuthMaxMrad",
)


def count_fields(raw, fields):
    return {key: raw[key] for key in fields if type(raw.get(key)) is int and 0 <= raw[key] < 2**53}


def pencil_receipt(raw):
    receipt = count_fields(raw, ("strokeCount", "pointCount", "injectedStrokeCount", "sdkPosted",
                                 "hoverCount", "cancelCount"))
    receipt.update(layer="pencilkit-document", nativePencil=False)
    for key in ("canvasFound", "cancelled", "hover", "cursorVisible"):
        if type(raw.get(key)) is bool:
            receipt[key] = raw[key]
    rect = raw.get("canvasRect")
    keys = {"x", "y", "width", "height"}
    if isinstance(rect, dict) and keys <= rect.keys() and all(finite(rect[key]) and 0 <= rect[key] <= 1 for key in keys):
        if rect["width"] > 0 and rect["height"] > 0:
            receipt["canvasRect"] = {key: rect[key] for key in keys}
    return receipt


def _script(path, output, cancelled, label):
    from .runner import _RunnerError, _run_subprocess_bounded
    if not path.is_file():
        raise SessionError("MISSING_CAPABILITY", f"The bundled {label} build is unavailable.", 3)
    try:
        _run_subprocess_bounded(["bash", str(path), str(output)], 120, cancelled, "BUILD_FAILED", label)
    except _RunnerError as exc:
        raise SessionError(exc.code, f"The bundled {label} could not be built.", exc.exit_code) from exc


class Worker:
    def __init__(self, store, session_id):
        self.store = store
        self.session_id = session_id
        self.directory, record = store.load(session_id)
        self.work = self.directory / "work"
        self.params = record["params"]
        self.device = None
        self.relay = None
        self.preview = None
        self.docs = None
        self.docs_identity = None
        self.token = secrets.token_hex(32)
        self.stream = None
        self.timeline = None
        self.action_id = None
        self.debugger = SessionDebugger(self)
        self._legacy_ready = False
        self._probe_after = 0.0
        self.readers = threading.BoundedSemaphore(8)
        self.media = record["session"]["media"]
        self.source_error = None
        self.launch = self.exit_error = None
        self.app_target = None
        self.pencil = {}
        self.lab = {}
        self.ink_deadline = 0.0

    def current(self):
        return self.store.load(self.session_id)[1]

    def cancelled(self):
        public = self.current()["session"]
        return public["state"] == "stopping" or time.time() >= public["expiresAt"]

    def check_cancelled(self):
        if self.cancelled():
            raise InterruptedError("Session expired or stopped.")

    def check_app(self):
        self.check_cancelled()
        if self.exit_error:
            raise self.exit_error
        if self.launch and not app_alive(self.launch.pid):
            # Share one diagnosis between an in-flight bridge request and the terminal record.
            if getattr(self, "timeline", None):
                self.timeline.event("lifecycle", {"state": "exited"})
                self.timeline.freeze("APP_EXITED")
            self.stage("diagnose_exit", "The app exited. Checking for a matching crash report.")
            details = self.launch.diagnose(self.cancelled)
            self.check_cancelled()
            if getattr(self, "timeline", None) and details["code"] == "APP_CRASHED":
                self.timeline.freeze("APP_CRASHED")
            self.exit_error = SessionError(details["code"], details["message"], 4, crash=details.get("crash"))
            raise self.exit_error

    def stage(self, name, message, **fields):
        with self.store.lock():
            self.check_cancelled()
            record = self.current()
            record["session"].update(stage=name, **fields)
            save(self.directory, record, (name, message))

    def app(self):
        if self.params["demo"]:
            app = self.work / "derived" / "InputLab.app"
            app.parent.mkdir(mode=0o700)
            _script(ROOT / "examples" / "input-lab" / "build.sh", app, self.cancelled, "InputLab")
            bundle = "dev.apploop.inputlab"
        else:
            from .build import build, discover
            project = self.store.project
            path, scheme = self.params.get("path"), self.params.get("scheme")
            if path is None or scheme is None:
                targets = [item for item in discover(project) if (path is None or path == item["path"])
                           and (scheme is None or scheme == item["scheme"])]
                self.check_cancelled()
                if not targets:
                    raise SessionError("TARGET_NOT_FOUND", "No matching Xcode app target was found.")
                if len(targets) != 1:
                    raise SessionError("AMBIGUOUS_TARGET", "Select an Xcode container and scheme.")
                path, scheme = targets[0]["path"], targets[0]["scheme"]
            check_project_path(project, path)
            self.app_target = {"path": path, "scheme": scheme}
            result = build(project, path, scheme, self.work / "derived", cancelled=self.cancelled)
            if not result["ok"]:
                code = result.get("exitCode")
                raise SessionError("BUILD_FAILED", "The selected simulator app build failed.",
                                   3 if code == 3 else 4)
            app, bundle = Path(result["app"]).resolve(), result["bundleId"]
        if (not app.is_dir() or app.suffix != ".app" or self.work.resolve() not in app.resolve().parents
                or not isinstance(bundle, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", bundle)):
            raise SessionError("BUILD_FAILED", "The build did not produce an owned simulator app.", 4)
        return app, bundle

    def providers(self):
        paths = []
        builds = (("ios-ui", "AppLoopUI.dylib"), ("ios-camera", "AppLoopCamera.dylib"),
                  ("pencil", "AppLoopPencil.dylib"))
        providers = self.work / "providers"
        providers.mkdir(mode=0o700)
        for name, output in builds:
            artifact = providers / output
            _script(ROOT / "providers" / name / "build.sh", artifact, self.cancelled, name)
            if not artifact.is_file() or artifact.stat().st_size == 0:
                raise SessionError("MISSING_CAPABILITY", f"The {name} provider build produced no plugin.", 3)
            paths.append(artifact)
        return paths

    def _check_docs(self):
        meta = self.docs.lstat()
        if not stat.S_ISDIR(meta.st_mode) or (meta.st_dev, meta.st_ino) != self.docs_identity:
            raise SessionError("BRIDGE_UNAVAILABLE", "The simulator app bridge is unavailable.", 3)

    def bridge(self, name, action, fields, *, timeout=BRIDGE_TIMEOUT):
        self.check_cancelled()
        self._check_docs()
        request_id = uuid.uuid4().hex
        request = self.docs / f"apploop-{name}.in"
        response = self.docs / f"apploop-{name}.out"
        _atomic_json(request, {"id": request_id, "action": action, **fields})
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                self.check_app()
                self.debugger.require_running()
                self._check_docs()
                raw = read_json(response, private=False)
                if raw and raw.get("id") == request_id:
                    if raw.get("ok") is not True:
                        raise SessionError("BRIDGE_REJECTED", f"The {name} bridge rejected the request.", 4)
                    return raw
                time.sleep(0.05)
        finally:
            self._check_docs()
            request.unlink(missing_ok=True)
            response.unlink(missing_ok=True)
        raise SessionError("BRIDGE_TIMEOUT", f"The {name} bridge did not respond in time.", 4)

    def collect(self):
        if self.relay is not None:
            self.media = safe_media(self.relay.status(), self.media)
            if self.source_error:
                self.media["error"] = self.source_error
        if self.params["demo"] and self.docs is not None:
            self._check_docs()
            raw = read_json(self.docs / "apploop-lab.json", max_bytes=8192, private=False)
            if raw:
                self.lab = count_fields(raw, LAB_FIELDS)

    def _connection(self, result):
        if result["state"] == "waiting":
            if not self._legacy_ready and time.monotonic() >= self._probe_after:
                from .runtime_bridge import legacy_ready
                self._legacy_ready = legacy_ready(self)
                self._probe_after = time.monotonic() + 1
            if self._legacy_ready:
                return {**result, "state": "legacy"}
        return result

    def publish(self, event=None):
        with self.store.lock():
            record = self.current()
            public = record["session"]
            fields = {"media": self.media, "pencil": self.pencil}
            if self.stream is not None:
                summary = self._connection(self.stream.status())
                fields["runtimeStream"] = {key: summary[key] for key in (
                    "state", "connected", "freshness", "processInstance", "seq", "staleReason") if key in summary}
                if summary["ageMs"] is not None:
                    previous = public.get("runtimeStream", {})
                    fields["runtimeStream"]["observedAt"] = (
                        previous["observedAt"] if previous.get("seq") == summary["seq"] and "observedAt" in previous
                        else round(time.time() - summary["ageMs"] / 1000, 3))
            if self.debugger.used:
                fields["debugger"] = self.debugger.status()
            if self.timeline and self.stream:
                connection = fields["runtimeStream"]["state"]
                if (connection in ("stale", "disconnected", "connected")
                        and public.get("runtimeStream", {}).get("state") != connection):
                    self.timeline.event("lifecycle", {"state": connection})
            if self.lab:
                fields["lab"] = self.lab
            if event or any(public.get(key) != value for key, value in fields.items()):
                if self.media.get("error") and self.media.get("error") != public["media"].get("error"):
                    event = event or ("media_error", "The requested media source failed to deliver.")
                public.update(fields)
                save(self.directory, record, event)
            return public

    def _control(self, action, args):
        if action == "debug":
            result = self.debugger.invoke(args["operation"], args["params"])
            status = self.debugger.status()
            return None, {**result, **status, "debugger": status}
        self.debugger.require_running()
        if action in ("runtime", "gatt"):
            from .runtime_bridge import request
            fields = request(self, action, args)
            event = None if args["operation"] == "inspect" else (action, f"{action}: {args['operation']}")
            return event, fields
        if action == "gallery":
            from .gallery import import_media
            self.device.verify_ownership()
            asset = args["asset"].removeprefix("apploop/media/")
            receipt = import_media(self.device.udid, self.store.project, asset)
            receipt.pop("udid", None)
            receipt.pop("asset", None)
            return ("gallery", "Media imported into the session photo library."), {"receipt": receipt}
        if action == "source":
            try:
                self.relay.start({key: args[key] for key in MEDIA_DEFAULTS})
            except ValueError as exc:
                raise SessionError("INVALID_SOURCE", "The requested media configuration is invalid.") from exc
            except RuntimeError as exc:
                error = SessionError("SOURCE_UNAVAILABLE", "The requested media source is unavailable.", 3)
                self.source_error = error.public()
                raise error from exc
            self.source_error = None
            return ("source", "Session sources changed."), {}
        if action == "pencil":
            fields = {"points": args.get("points", [])}
            raw = self.bridge("pencil", args["action"], fields)
            previous_count = self.pencil.get("strokeCount")
            self.pencil = pencil_receipt(raw)
            if (self.params["demo"] and args["action"] != "status"
                    and self.pencil.get("strokeCount") != previous_count):
                # Allow one Input Lab report cycle without blocking drawing commands.
                self.ink_deadline = time.monotonic() + 0.45
            return None, {"receipt": self.pencil}
        if action == "snapshot" and "check" in args:
            raw = self.bridge("ui", args["check"], {"target": args["target"]})
            try:
                if raw.get("ready") is not True:
                    raise ValueError("No foreground UI is ready.")
                evidence = check_evidence(args["check"], raw.get("check"))
            except ValueError as exc:
                raise SessionError("UI_UNAVAILABLE", str(exc), 4) from exc
            return None, {"receipt": {"check": evidence}}
        fields = {"target": args["target"]} if action == "tap" else {}
        raw = self.bridge("ui", action, fields)
        if action == "tap":
            return None, {"receipt": {"activated": True}}
        visible = raw.get("visible")
        safe = [item for item in visible[:256] if isinstance(item, str) and IDENTIFIER.fullmatch(item)
                and not re.fullmatch(r"[0-9a-fA-F]{32,}", item)] if isinstance(visible, list) else []
        return None, {"receipt": {"visible": safe}}

    def wait_for_ink(self):
        # A PencilKit acknowledgement precedes the next app refresh. Do not
        # redisplay the pre-stroke frame if the Lab has a pending update.
        while time.monotonic() < self.ink_deadline:
            self.check_app()
            self.collect()
            if self.lab.get("strokeCount") == self.pencil.get("strokeCount"):
                break
            time.sleep(0.02)
        self.ink_deadline = 0.0

    def handle(self, action, args):
        if type(action) is not str or action not in CONTROLS | {"preview"}:
            raise SessionError("UNKNOWN_ACTION", "Unknown session action.")
        args = validate("status" if action == "preview" else action, args)
        if args["sessionId"] != self.session_id:
            raise SessionError("SESSION_NOT_FOUND", "Session does not exist in the selected project.")
        with self.store.lock():
            public = self.current()["session"]
            saved = _saved_reply(self.store, action, args, public)
            if saved is not None:
                return saved
            _ready(public, action)
            path = None
            if "requestId" in args:
                path, fingerprint, existing = request_entry(self.store, action, args)
                if existing:
                    raise SessionError("CONTROL_INTERRUPTED", "A prior attempt reserved this request.", 4)
                reservation = {"fingerprint": fingerprint, "sessionId": self.session_id}
                _atomic_json(path, reservation)
        if action == "timeline":
            from .trace_tools import read
            return ok(**read(self.directory, args, self.timeline), platform="ios", sessionId=self.session_id)
        if action == "stream":
            from .stream_query import query
            if self.stream is None:
                raise SessionError("SDK_UNAVAILABLE", "No stream for this session.", 3)
            result = self._connection(query(self.stream, args))
            if getattr(self, "debugger", None) and self.debugger.used:
                result["debugger"] = self.debugger.status()
            _ready(self.current()["session"], action)
            return ok(**result, platform="ios", sessionId=self.session_id)
        if action == "preview":
            self.debugger.require_running()
            if self.preview is None:
                raise SessionError("PREVIEW_UNAVAILABLE", "The app preview is unavailable.", 3)
            self.device.verify_ownership()
            self.wait_for_ink()
            image = self.preview.capture(self.cancelled)
            _ready(self.current()["session"], action)
            return image
        trace = self.timeline and (action != "debug" or "requestId" in args)
        action_id = self.timeline.begin(action, args) if trace else None
        try:
            self.check_cancelled()
            self.action_id = action_id
            try:
                event, fields = self._control(action, args)
            finally:
                self.action_id = None
            self.collect()
            public = self.publish(event)
            reply = ok(**fields)
        except SessionError as exc:
            if action == "source":
                self.collect()
                public = self.publish()
            reply = failure(exc)
        except InterruptedError:
            reply = failure(SessionError("SESSION_NOT_RUNNING", "The session is stopping.", 3))
        if action_id:
            code = reply.get("error", {}).get("code")
            self.timeline.finish(action_id, ok=reply.get("ok") is True, code=code)
            reply["actionId"] = action_id
        if self.debugger.stopped.is_set():
            reply["debugger"] = self.debugger.status()
        if path is not None:
            with self.store.lock():
                _atomic_json(path, {**reservation, "reply": reply})
        return {**reply, "session": public} if reply.get("ok") else reply

    def _read_stream(self, conn, args):
        # A condition wait must never block the action that would satisfy it.
        try:
            with conn:
                self._reply(conn, "stream", args)
        except OSError:
            pass
        finally:
            self.readers.release()

    def accept(self, conn):
        deadline = time.monotonic() + 1
        line = bytearray()
        while len(line) <= REQUEST_LIMIT and not line.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            conn.settimeout(remaining)
            chunk = conn.recv(min(65536, REQUEST_LIMIT + 1 - len(line)))
            if not chunk:
                return
            line.extend(chunk)
        if len(line) > REQUEST_LIMIT:
            return
        request = json.loads(line)
        token = request.get("token") if isinstance(request, dict) else None
        if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(token, self.token):
            return
        if request.get("action") == "stream":
            if not self.readers.acquire(blocking=False):
                error = SessionError("SDK_BUSY", "Too many concurrent stream reads.", 3)
                conn.sendall(json.dumps(failure(error)).encode() + b"\n")
                return
            reader = conn.dup()
            threading.Thread(target=self._read_stream, args=(reader, request.get("args")), daemon=True).start()
            return
        self._reply(conn, request.get("action"), request.get("args"))

    def _reply(self, conn, action, args):
        try:
            if action in ("_review_freeze", "_review_gesture"):
                from .review_capture import ios_worker
                reply = ios_worker(self, action, args)
            elif action == "_native_lldb" and isinstance(args, dict) and args.get("sessionId") == self.session_id:
                self.check_app()
                reply = ok(**self.debugger.local(args.get("command"), expression=args.get("expression"),
                                                 stop_id=args.get("stopId")))
                self.publish()
            else:
                reply = self.handle(action, args)
        except SessionError as exc:
            reply = failure(exc)
        except Exception:
            reply = failure(SessionError("CONTROL_FAILED", "The simulator control failed.", 4))
        conn.settimeout(2)
        if isinstance(reply, bytes):
            conn.sendall(json.dumps(ok(size=len(reply))).encode() + b"\n")
            conn.sendall(reply)
        else:
            conn.sendall(json.dumps(reply, allow_nan=False).encode() + b"\n")

    def run(self, stack):
        from .device import Device
        from .live import Relay, prepare
        from .timeline import Timeline
        from .provenance import measure, tree_digest
        self.timeline = stack.enter_context(Timeline(self.directory))
        self.timeline.event("lifecycle", {"state": "starting"})
        stack.callback(self.timeline.event, "lifecycle", {"state": "stopped"})
        self.stage("build_app", "Building the simulator app.")
        project = ROOT / "examples" / "input-lab" if self.params["demo"] else self.store.project
        before = tree_digest(project, source=True, cancelled=self.cancelled)
        app, bundle = self.app()
        self.stage("build_providers", "Building simulator input bridges.")
        dylibs = self.providers()
        host = prepare(self.work, self.cancelled)
        self.stage("booting", "Starting a disposable simulator.")
        self.device = Device(self.work, self.cancelled, model=self.params["model"], journal_create=True)
        stack.enter_context(self.device)
        self.device.release_boot_lock()
        self.stage("installing", "Installing the simulator app.")
        provenance = measure(project, app, self.device, before, "fixed", self.cancelled)
        self.docs = self.device.install(app, bundle)
        meta = self.docs.lstat()
        self.docs_identity = (meta.st_dev, meta.st_ino)
        self._check_docs()
        from .runtime_bridge import prepare as prepare_sdk
        prepare_sdk(self)
        stack.callback(self.final_telemetry)
        self.relay = stack.enter_context(Relay(host, self.docs))
        environment = {**self.relay.env, "APPLOOP_UI": "1", "APPLOOP_PENCIL": "1",
                       "APPLOOP_RUNTIME": "1", "APPLOOP_GATT": "1", "APPLOOP_TARGET_BUNDLE": bundle}
        if self.params["allowPreview"]:
            self.preview = stack.enter_context(Preview())
            environment.update(self.preview.env)
        from .runtime_stream import RuntimeStream
        from .inventory import _key
        self.stream = stack.enter_context(RuntimeStream("ios", bundle, on_state=self.timeline.observe,
                                                       on_disconnect=self.timeline.runtime_disconnected))
        stack.callback(self.debugger.close)
        environment.update(APPLOOP_STREAM_PORT=str(self.stream.port), APPLOOP_STREAM_KEY=self.stream.key)
        self.stage("launching", "Launching the simulator app.", bundleId=bundle,
                   deviceKey=_key("simulator", self.device.udid), provenance=provenance, app=self.app_target)
        started = time.time()
        launch_flags = {"wait_for_debugger": True} if self.params.get("debug") else {}
        app_pid = self.device.launch(bundle, environment, dylibs, **launch_flags)
        if type(app_pid) is not int or app_pid <= 1:
            raise SessionError("LAUNCH_FAILED", "The app launch returned an invalid process identifier.", 4)
        self.stream.bind_pid(app_pid)
        self.launch = Launch(app, bundle, self.device.udid, started, app_pid)
        self.check_app()
        if self.params.get("debug"):
            self.stage("attaching", "Attaching LLDB before the app starts.")
            self.debugger.invoke("attach", {"waitForDebugger": True,
                                           "stopOnEntry": self.params.get("stopOnEntry", False),
                                           "breakpoints": self.params.get("breakpoints", [])})
            self.publish()
        options = {key: self.params[key] for key in MEDIA_DEFAULTS}
        try:
            self.relay.start(options)
        except (ValueError, RuntimeError):
            self.source_error = {"code": "SOURCE_UNAVAILABLE", "message": "The requested media source is unavailable."}
            self.collect()
            self.publish(("media_error", "The requested media source is unavailable."))
        listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(POLL_INTERVAL)
        _atomic_json(self.directory / ".endpoint", {"port": listener.getsockname()[1], "token": self.token})
        self.stage("running", "Simulator session is running.", state="running")
        self.timeline.event("lifecycle", {"state": "running"})
        if self.params["demo"] and not self.debugger.stopped.is_set():
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                self.check_app()
                try:
                    self.pencil = pencil_receipt(self.bridge("pencil", "status", {"points": []}, timeout=1))
                    if self.pencil.get("canvasFound"):
                        break
                except SessionError:
                    if self.exit_error:
                        raise
                    if self.debugger.stopped.is_set():
                        break
                time.sleep(0.2)
        while True:
            self.check_app()
            self.collect()
            self.publish()
            try:
                conn, _ = listener.accept()
                with conn:
                    self.accept(conn)
            except (OSError, ValueError, RecursionError):
                continue

    def final_telemetry(self):
        try:
            self.collect()
            self.publish()
        except (OSError, SessionError, RuntimeError):
            return


def main():
    project, session_id, worker_lease, slot_lease = sys.argv[1:]
    os.umask(0o077)
    for fd in (worker_lease, slot_lease):
        os.set_inheritable(int(fd), False)
    store = Store(Path(project))
    worker = Worker(store, session_id)
    error = None
    try:
        with ExitStack() as stack:
            worker.run(stack)
    except InterruptedError:
        pass
    except SessionError as exc:
        error = exc
    except (FileNotFoundError, ImportError):
        error = SessionError("MISSING_CAPABILITY", "A required session provider is unavailable.", 3)
    except Exception:
        error = SessionError("WORKER_ERROR", "The simulator session failed during execution.", 4)
    with store.lock():
        record = worker.current()
        if error and error.code in ("APP_EXITED", "APP_CRASHED") and (
            record["session"]["state"] == "stopping" or time.time() >= record["session"]["expiresAt"]
        ):
            error = None
        cleanup = remove_work(worker.directory)
        if worker.device is not None and worker.device.cleanup == "failed":
            cleanup = "failed"
        if time.time() >= record["session"]["expiresAt"] and record["session"]["state"] != "stopping":
            save(worker.directory, record, ("expired", "Session time limit reached."))
        finish(worker.directory, record, cleanup, error)


if __name__ == "__main__":
    main()

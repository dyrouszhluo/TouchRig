"""Project-scoped, detached interactive iOS Simulator sessions."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path

from .core import Engine, _atomic_json
from .session_protocol import (
    DIGEST, LIVE_STATES, PREVIEW_LIMIT, REQUEST_LIMIT, SESSION_ID, SessionError,
    digest, failure, initial_media, invalid, lease, ok, open_private, private_directory,
    read_json, validate,
)

ROOT = Path(__file__).resolve().parents[1]
MAX_SLOTS = 2
MAX_LIST = 100
EVENT_LIMIT = 200
CONTROL_TIMEOUT = 22  # A control can observe a crash and wait for its bounded diagnosis.
CONTROLS = {"debug", "timeline", "stream", "gallery", "runtime", "gatt", "source", "pencil", "tap", "snapshot"}


class Store:
    def __init__(self, project):
        engine = Engine(project)
        if not engine.project.is_dir():
            raise SessionError("PROJECT_NOT_FOUND", "The selected project does not exist.")
        self.project = engine.project
        self.home = engine.root.parent
        self.project_id = engine.project_id
        self.root = engine.root / "sessions"
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        private_directory(engine.root, create=True)
        private_directory(self.root, create=True)
        self.requests = private_directory(self.root / "requests", create=True)

    def lock(self):
        return lease(self.root / ".lock")

    def directory(self, session_id, *, root=None):
        if type(session_id) is not str or not SESSION_ID.fullmatch(session_id):
            raise SessionError("SESSION_NOT_FOUND", "Session does not exist in the selected project.")
        return private_directory((root or self.root) / session_id)

    def load(self, session_id):
        try:
            directory = self.directory(session_id)
        except FileNotFoundError:
            directory = None
        record = read_json(directory / "state.json") if directory else None
        if not record or record.get("session", {}).get("id") != session_id:
            raise SessionError("SESSION_NOT_FOUND", "Session does not exist in the selected project.")
        return directory, record


def save(directory, record, event=None):
    if event:
        kind, message = event
        record["seq"] = record.get("seq", 0) + 1
    _atomic_json(directory / "state.json", record)
    if event:
        line = json.dumps({"seq": record["seq"], "ts": time.time(), "kind": kind,
                           "message": message}, separators=(",", ":")).encode() + b"\n"
        fd = open_private(directory / "events.jsonl", os.O_CREAT | os.O_WRONLY | os.O_APPEND)
        with os.fdopen(fd, "ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())


def events(directory, after):
    try:
        fd = open_private(directory / "events.jsonl")
    except FileNotFoundError:
        return []
    output = []
    with os.fdopen(fd, "rb") as stream:
        for line in stream:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if item["seq"] > after:
                output.append(item)
                if len(output) == EVENT_LIMIT:
                    break
    return output


def finish(directory, record, cleanup, error=None):
    public = record["session"]
    public.update(state="error" if error else "stopped", stage="finished", cleanup=cleanup)
    public["media"]["active"] = False
    if "debugger" in public:
        public["debugger"] = {"state": "detached", "used": True,
                              "nativeCommandUsed": public["debugger"].get("nativeCommandUsed", False)}
    if "runtimeStream" in public:
        public["runtimeStream"] = {"state": "stopped", "connected": False, "freshness": "unknown"}
    if error:
        public["error"] = error.public()
    (directory / ".endpoint").unlink(missing_ok=True)
    save(directory, record, ("error" if error else "stopped",
                            str(error) if error else "Session stopped."))


def remove_work(directory):
    work = directory / "work"
    if (work / ".device.json").exists() or (work / ".device-intent.json").exists():
        return "failed"
    try:
        shutil.rmtree(work)
    except FileNotFoundError:
        pass
    except OSError:
        return "failed"
    return "complete"


def recover(directory, record):
    public = record["session"]
    if public["state"] not in LIVE_STATES and public["cleanup"] != "failed":
        return
    try:
        with lease(directory / "worker.lock", nonblocking=True):
            work = directory / "work"
            # Only the verified simulator journal authorizes recovery operations.
            if os.path.lexists(work / ".device.json") or os.path.lexists(work / ".device-intent.json"):
                from .device import recover_device
                if not recover_device(work, allow_intent=True):
                    cleanup = "failed"
                else:
                    cleanup = remove_work(directory)
            else:
                cleanup = remove_work(directory)
            if public["state"] in LIVE_STATES:
                error = SessionError("WORKER_LOST", "The session worker exited unexpectedly.", 4)
                finish(directory, record, cleanup, error)
            elif cleanup == "complete":
                public["cleanup"] = cleanup
                save(directory, record, ("recovered", "Session cleanup recovered."))
    except BlockingIOError:
        return


def request_entry(store, action, args):
    path = store.requests / digest(args["requestId"])
    fingerprint = digest([action, {key: value for key, value in args.items() if key != "requestId"}])
    saved = read_json(path)
    if saved is not None and saved.get("fingerprint") != fingerprint:
        raise SessionError("REQUEST_CONFLICT", "requestId is already bound to another operation or arguments.")
    return path, fingerprint, saved


def check_project_path(project, relative):
    path = project / relative
    metadata = {"xcodeproj": "project.pbxproj", "xcworkspace": "contents.xcworkspacedata"}
    try:
        path.resolve().relative_to(project)
        marker = path / metadata[path.suffix[1:]]
        marker.resolve().relative_to(project)
    except (OSError, RuntimeError, ValueError) as exc:
        raise invalid("path") from exc
    if not path.is_dir() or not marker.is_file():
        raise SessionError("TARGET_NOT_FOUND", "The selected Xcode container does not exist.")
    return path


def _prior_slot(store, marker):
    owner = read_json(marker, 512)
    if not owner:
        if marker.exists():
            raise SessionError("UNSAFE_STORAGE", "A simulator slot has an invalid ownership record.", 3)
        return False
    project_id, session_id = owner.get("project"), owner.get("session")
    if (not isinstance(project_id, str) or not DIGEST.fullmatch(project_id)
            or not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id)):
        raise SessionError("UNSAFE_STORAGE", "A simulator slot has an invalid ownership record.", 3)
    resource = private_directory(store.home / project_id)
    root = private_directory(resource / "sessions")
    directory = store.directory(session_id, root=root)
    with (nullcontext() if root == store.root else lease(root / ".lock")):
        record = read_json(directory / "state.json")
        if not record or record.get("session", {}).get("id") != session_id:
            raise SessionError("UNSAFE_STORAGE", "A simulator slot has an invalid session record.", 3)
        recover(directory, record)
        return record["session"]["cleanup"] != "complete"


def _spawn(store, directory, public, worker_lock, slot_lock):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH"))))
    env["APPLOOP_HOME"] = str(store.home)
    child = subprocess.Popen(
        [sys.executable, "-m", "apploop.session_worker", str(store.project), public["id"],
         str(worker_lock), str(slot_lock)], cwd=directory, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, pass_fds=(worker_lock, slot_lock),
    )
    threading.Thread(target=child.wait, daemon=True).start()


def start(store, args):
    with lease(store.home / ".session-admission"), store.lock():
        request, fingerprint, existing = request_entry(store, "start", args)
        if existing:
            directory, record = store.load(existing["sessionId"])
            recover(directory, record)
            return ok(session=record["session"])
        if "path" in args:
            check_project_path(store.project, args["path"])
        for index in range(MAX_SLOTS):
            marker = store.home / f".session-slot-{index}.json"
            try:
                with lease(store.home / f".session-slot-{index}.lock", nonblocking=True) as slot_lock:
                    if _prior_slot(store, marker):
                        continue
                    return _create(store, args, request, fingerprint, marker, slot_lock)
            except BlockingIOError:
                continue
        raise SessionError("SESSION_CAPACITY", "Both simulator session slots are occupied or awaiting cleanup.", 3)


def _create(store, args, request, fingerprint, marker, slot_lock):
    session_id = uuid.uuid4().hex
    directory = private_directory(store.root / session_id, create=True)
    private_directory(directory / "work", create=True)
    now = time.time()
    params = {key: value for key, value in args.items() if key != "requestId"}
    public = {
        "id": session_id, "name": args.get("name", "InputLab" if args["demo"] else "iOS app"),
        "model": args["model"], "demo": args["demo"], "state": "starting", "stage": "queued",
        "createdAt": now, "expiresAt": now + args["ttl"], "allowPreview": args["allowPreview"],
        "media": initial_media(args), "pencil": {}, "cleanup": "pending",
    }
    record = {"session": public, "params": params}
    with lease(directory / "worker.lock") as worker_lock:
        save(directory, record, ("starting", "Session queued."))
        _atomic_json(request, {"sessionId": session_id, "fingerprint": fingerprint})
        _atomic_json(marker, {"project": store.project_id, "session": session_id})
        try:
            _spawn(store, directory, public, worker_lock, slot_lock)
        except OSError:
            error = SessionError("WORKER_START_FAILED", "Could not start the session worker.", 4)
            finish(directory, record, remove_work(directory), error)
    return ok(session=public)


def _list(store):
    sessions = []
    for directory in store.root.iterdir():
        if not SESSION_ID.fullmatch(directory.name):
            continue
        try:
            _, record = store.load(directory.name)
        except SessionError as exc:
            if exc.code == "SESSION_NOT_FOUND":
                continue
            raise
        if record["session"]["state"] in LIVE_STATES:
            recover(directory, record)
        sessions.append(record["session"])
    sessions.sort(key=lambda item: (item["createdAt"], item["id"]), reverse=True)
    return sessions[:MAX_LIST]


def _contact(directory, action, args):
    endpoint = read_json(directory / ".endpoint", 512)
    if not endpoint:
        raise SessionError("SESSION_UNAVAILABLE", "The session worker is unavailable.", 3)
    token, port = endpoint.get("token"), endpoint.get("port")
    if (not isinstance(token, str) or not DIGEST.fullmatch(token)
            or type(port) is not int or not 1 <= port <= 65535):
        raise SessionError("SESSION_UNAVAILABLE", "The session worker is unavailable.", 3)
    payload = json.dumps({"token": token, "action": action, "args": args}, allow_nan=False).encode() + b"\n"
    if len(payload) > REQUEST_LIMIT:
        raise invalid("request")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout={"gallery": 180, "debug": 85}.get(action, CONTROL_TIMEOUT)) as conn:
            conn.sendall(payload)
            with conn.makefile("rb") as stream:
                limit = 5 * 1024 * 1024 if action == "_review_freeze" else REQUEST_LIMIT
                line = stream.readline(limit + 1)
                if len(line) > limit:
                    raise ValueError("Oversize worker response.")
                reply = json.loads(line)
                if type(reply) is not dict:
                    raise ValueError("Invalid worker response.")
                if action == "preview" and reply.get("ok"):
                    size = reply.get("size")
                    if type(size) is not int or not 4 <= size <= PREVIEW_LIMIT:
                        raise ValueError("Invalid preview response.")
                    image = stream.read(size)
                    if len(image) != size or not image.startswith(b"\xff\xd8"):
                        raise ValueError("Incomplete preview response.")
                    return image
                if type(reply.get("exitCode")) is int:
                    return reply
    except (OSError, ValueError, RecursionError) as exc:
        raise SessionError("SESSION_UNAVAILABLE", "The session worker did not return a response.", 3) from exc
    raise SessionError("SESSION_UNAVAILABLE", "The session worker returned an invalid response.", 3)


def _saved_reply(store, action, args, public):
    if "requestId" not in args:
        return None
    _, _, saved = request_entry(store, action, args)
    if saved is None:
        return None
    reply = saved.get("reply")
    if reply is None:
        return None
    return {**reply, "session": public} if reply.get("ok") else reply


def _ready(public, action):
    if action == "preview" and public["allowPreview"] is not True:
        raise SessionError("PREVIEW_FORBIDDEN", "Preview was not enabled for this session.", 3)
    if public.get("stage") == "diagnose_exit":
        raise SessionError("SESSION_NOT_RUNNING", "The simulator app exited. Check session status for the diagnosis.", 3)
    if public["state"] != "running" or time.time() >= public["expiresAt"]:
        raise SessionError("SESSION_NOT_RUNNING", "The session is not running.", 3)


def call(project: Path, action: str, args: dict) -> dict:
    """Apply a validated session request scoped to the selected project."""
    try:
        args = validate(action, args)
        if action == "devices":
            from .live import devices
            probe = devices()
            if not isinstance(probe, dict):
                raise SessionError("DEVICES_UNAVAILABLE", "Could not check input device permissions.", 3)
            if probe.get("error"):
                raise SessionError("DEVICES_UNAVAILABLE", "Could not check input device permissions.", 3)
            fields = {}
            for modality in ("camera", "microphone"):
                item = probe.get(modality, {})
                status = item.get("authorization", "unknown") if isinstance(item, dict) else "unknown"
                if status not in ("authorized", "notDetermined", "denied", "restricted", "unknown"):
                    status = "unknown"
                fields[modality] = {"available": isinstance(item, dict) and item.get("available") is True,
                                    "authorization": status}
            return ok(**fields)
        if action == "preview":
            if args["allowPreview"] is not True:
                raise SessionError("PREVIEW_FORBIDDEN", "Preview requires explicit permission.", 3)
            image = _preview_frame(project, args["sessionId"])
            return ok(mimeType="image/jpeg", data=base64.b64encode(image).decode("ascii"))
        store = Store(project)
        if action == "start":
            return start(store, args)
        with store.lock():
            if action == "list":
                return ok(sessions=_list(store))
            directory, record = store.load(args["sessionId"])
            recover(directory, record)
            public = record["session"]
            if action == "status":
                return ok(session=public)
            if action == "events":
                return ok(events=events(directory, args["after"]))
            if action == "timeline" and (public["state"] != "running" or public.get("stage") == "diagnose_exit"):
                from .trace_tools import read
                return ok(**read(directory, args), platform="ios", sessionId=public["id"])
            if action == "stop":
                if public["state"] in ("starting", "running"):
                    public.update(state="stopping", stage="stopping")
                    save(directory, record, ("stopping", "Session stop requested."))
                return ok(session=public)
            saved = _saved_reply(store, action, args, public)
            if saved is not None:
                return saved
            _ready(public, action)
        return _contact(directory, action, args)
    except SessionError as exc:
        return failure(exc)
    except ImportError:
        return failure(SessionError("MISSING_CAPABILITY", "A required session provider is unavailable.", 3))
    except Exception:
        return failure(SessionError("SESSION_ERROR", "AppLoop could not complete the session operation.", 4))


def local_lldb(project: Path, session_id: str, consent: bool, *, expression=False):
    """Native interpreter output stays on the terminal and out of stored receipts."""
    try:
        if not consent or not sys.stdin.isatty() or not sys.stdout.isatty():
            raise SessionError("LOCAL_CONSENT_REQUIRED", "Use an interactive local terminal.", 3)
        from .debugger import LOCAL_COMMANDS, validate_local_expression
        store = Store(project)
        with store.lock():
            folder, record = store.load(session_id)
            _ready(record["session"], "debug")
        current = call(project, "debug", {"sessionId": session_id, "operation": "status"})
        if current.get("error"):
            return current
        debugger = current.get("debugger", {})
        stop_id = debugger.get("stopId")
        if not stop_id or debugger.get("state") != "stopped":
            raise SessionError("DEBUGGER_NOT_STOPPED", "Pause this session before using LLDB.", 3)
        payload = {"sessionId": session_id, "stopId": stop_id}
        print("Use a disposable Debug process. Native output may contain private data.", file=sys.stderr)
        if expression:
            print("An expression can run app code and change state. Never paste untrusted input.", file=sys.stderr)
            value = validate_local_expression(input("Expression > ").strip())
            approval = "EVALUATE " + stop_id[:8]
            if input(f"Run on session {session_id[:8]} at this stop? Type {approval} > ").strip() != approval:
                raise SessionError("LOCAL_CONSENT_REQUIRED", "Expression cancelled.", 3)
            return _contact(folder, "_native_lldb", {**payload, "expression": value})
        print("Choose one command from " + ", ".join(sorted(LOCAL_COMMANDS)), file=sys.stderr)
        command = input("LLDB > ").strip()
        if command not in LOCAL_COMMANDS:
            raise invalid("native command")
        return _contact(folder, "_native_lldb", {**payload, "command": command})
    except SessionError as exc:
        return failure(exc)
    except (EOFError, OSError):
        return failure(SessionError("LOCAL_CONSENT_REQUIRED", "No command was authorized.", 3))


def _preview_frame(project: Path, session_id: str) -> bytes:
    store = Store(project)
    with store.lock():
        directory, record = store.load(session_id)
        recover(directory, record)
        _ready(record["session"], "preview")
    result = _contact(directory, "preview", {"sessionId": session_id})
    if not isinstance(result, bytes):
        raise SessionError("PREVIEW_UNAVAILABLE", "Simulator preview could not be captured.", 3)
    return result


def preview(project: Path, session_id: str) -> bytes:
    """Return an allowed, live simulator JPEG without writing a capture file."""
    try:
        validate("status", {"sessionId": session_id})
        return _preview_frame(project, session_id)
    except SessionError as exc:
        kind = ValueError if exc.exit_code == 2 else RuntimeError
        raise kind(str(exc)) from None
    except Exception:
        raise RuntimeError("Simulator preview could not be captured.") from None

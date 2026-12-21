"""Durable, project-scoped control API used by the CLI and MCP."""

import base64
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import uuid

from .catalog import SESSION_TOOL_PREFIX, TOOLS
from . import __version__, extensions

_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_TYPES = {"string": str, "boolean": bool, "integer": int}
_RUN_ID = re.compile(r"[a-f0-9]{32}")
_ARTIFACT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


class _Error(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _validate(name, args):
    if not isinstance(name, str) or name not in _SCHEMAS:
        raise _Error("UNKNOWN_TOOL", "Unknown AppLoop tool.")
    schema = _SCHEMAS[name]
    properties = schema["properties"]
    if (type(args) is not dict or args.keys() - properties.keys()
            or set(schema["required"]) - args.keys()):
        raise _Error("INVALID_ARGUMENTS", "Arguments do not match the tool schema.")
    result = {}
    for key, field in properties.items():
        if key not in args:
            if "default" in field:
                result[key] = field["default"]
            continue
        value = args[key]
        if (type(value) is not _TYPES[field["type"]]
                or ("minLength" in field and (not value.strip() or "\x00" in value))
                or ("enum" in field and value not in field["enum"])
                or ("minimum" in field and value < field["minimum"])
                or ("maximum" in field and value > field["maximum"])):
            raise _Error("INVALID_ARGUMENTS", f"Invalid value for {key}.")
        result[key] = value
    return result


def _atomic_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        pending = Path(output.name)
        try:
            output.write(json.dumps(data, allow_nan=False).encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def _failure(scenario, code, message, cleanup="failed"):
    return {
        "scenario": scenario, "outcome": "error", "exitCode": 4, "cleanup": cleanup,
        "failure": {"code": code, "message": message, "step": 0},
        "assertions": [], "inputs": {}, "unverified": [],
    }


def _list_scenarios(project):
    from .runner import list_scenarios
    try:
        return list_scenarios(project)
    except ValueError:
        raise _Error("INVALID_SCENARIO", "Project scenario configuration is invalid or has duplicate names.") from None


def _status(run):
    report = run.get("report")
    status = {
        "runId": run["runId"], "scenario": run["params"]["scenario"],
        "requestId": run["params"]["requestId"], "state": run["state"],
        "done": report is not None, "exitCode": report["exitCode"] if report else None,
    }
    if "progress" in run:
        status["progress"] = run["progress"]
    return status


@contextmanager
def _artifacts(work):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with_fd = os.open(work, flags)
    try:
        directory = os.open("artifacts", flags, dir_fd=with_fd)
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(with_fd)


@contextmanager
def _artifact(directory, name):
    if not _ARTIFACT_ID.fullmatch(name):
        raise FileNotFoundError(name)
    file_stat = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
        raise FileNotFoundError(name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (file_stat.st_dev, file_stat.st_ino)):
            raise FileNotFoundError(name)
        yield fd, opened.st_size
    finally:
        os.close(fd)


def _index_artifacts(work):
    artifacts = []
    try:
        with _artifacts(work) as directory:
            for name in sorted(os.listdir(directory)):
                try:
                    with _artifact(directory, name) as (_, size):
                        artifacts.append({"id": name, "size": size})
                except OSError:
                    continue
    except OSError:
        pass
    return artifacts


def _build(project, args):
    from .build_product import build_product
    from .reports import redact

    result = build_product(project, **args)
    if "error" in result:
        return redact(result)

    result["diagnostics"] = redact(result["diagnostics"])
    if not result["ok"]:
        result["error"] = {"code": "BUILD_FAILED", "message": "Xcode app build failed. See diagnostics."}
    return result


class Engine:
    def __init__(self, project: Path):
        self.project = Path(project).expanduser().resolve()
        self.project_id = hashlib.sha256(os.fsencode(self.project)).hexdigest()
        home = Path(os.environ.get("APPLOOP_HOME") or
                    Path.home() / "Library" / "Application Support" / "AppLoop")
        home = home.expanduser().resolve()
        identity = os.fsencode(socket.gethostname()) + b"\0" + os.fsencode(home)
        self.engine_id = hashlib.sha256(identity).hexdigest()
        self.root = home / self.project_id

    def call(self, name: str, args: dict, *, profile: str = "all") -> dict:
        """Apply the tool schema and return a JSON-compatible object."""
        if extensions.supports(name):
            return extensions.call(self, name, args, profile=profile)
        if isinstance(name, str) and name.startswith(SESSION_TOOL_PREFIX) and name in _SCHEMAS:
            from . import sessions
            return sessions.call(self.project, name[len(SESSION_TOOL_PREFIX):], args)

        try:
            args = _validate(name, args)
            if name == "apploop_describe":
                return {"protocol": "1.0", "version": __version__, "engineId": self.engine_id,
                        "projectId": self.project_id, "tools": deepcopy(TOOLS)}
            if name == "apploop_doctor":
                from .runner import doctor
                return {**doctor(self.project), "engineId": self.engine_id,
                        "projectId": self.project_id}
            if name == "apploop_project_state":
                from .project_state import project_state
                # Deliberately before _locked: discovering a project must never create state.
                state = project_state(self.project, self.root.parent, profile)
                return {**state, "engineId": self.engine_id, "projectId": self.project_id}
            if name == "apploop_build":
                return _build(self.project, args)
            if name == "apploop_scenario_list":
                return {"scenarios": _list_scenarios(self.project)}
            with self._locked():
                if name == "apploop_scenario_run":
                    return self._submit(args)
                run = self._load(args["runId"])
                self._recover(run)
                if name == "apploop_run_cancel":
                    return self._cancel(run, args["requestId"])
                if name == "apploop_run_status":
                    return _status(run)
                if not run.get("report"):
                    raise _Error("RUN_ACTIVE", "The run is still active.")
                if name == "apploop_run_report":
                    return run["report"]
                return self._read_artifact(run, args)
        except _Error as error:
            return {"error": {"code": error.code, "message": str(error)}, "exitCode": 2}
        except Exception:
            return {"error": {"code": "CONTROL_ERROR", "message": "AppLoop could not complete this operation."},
                    "exitCode": 2}

    @contextmanager
    def _locked(self):
        self.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _load(self, run_id):
        if not _RUN_ID.fullmatch(run_id):
            raise _Error("RUN_NOT_FOUND", "Run does not exist in the selected project.")
        try:
            return json.loads((self.root / run_id / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise _Error("RUN_NOT_FOUND", "Run does not exist in the selected project.") from None

    def _save(self, run):
        _atomic_json(self.root / run["runId"] / "state.json", run)

    def _find_request(self, request_id):
        for directory in self.root.iterdir():
            if not _RUN_ID.fullmatch(directory.name):
                continue
            try:
                run = self._load(directory.name)
            except _Error:
                continue  # Creation interrupted before the request was recorded.
            if run["params"]["requestId"] == request_id:
                return "submit", run
            if request_id in run["cancelRequests"]:
                return "cancel", run
        return None, None

    def _submit(self, args):
        operation, existing = self._find_request(args["requestId"])
        if existing:
            if operation != "submit" or existing["params"] != args:
                raise _Error("REQUEST_CONFLICT", "requestId is already bound to another operation or arguments.")
            self._recover(existing)
            # A replay returns the same immutable run. It is not another verification.
            status = {**_status(existing), "replayed": True}
            if "parentRun" in args:
                from .regression import compare
                status["fixCheck"] = compare({}, {}, replayed=True)
            return status

        if "parentRun" in args:
            parent_complete = bool(self._load(args["parentRun"]).get("report"))
        if not any(scenario["name"] == args["scenario"] for scenario in _list_scenarios(self.project)):
            raise _Error("SCENARIO_NOT_FOUND", "Scenario does not exist in the selected project.")

        run_id = uuid.uuid4().hex
        directory = self.root / run_id
        directory.mkdir(mode=0o700)
        (directory / "work").mkdir(mode=0o700)
        run = {"runId": run_id, "params": args, "state": "queued", "cancelRequests": []}
        if "parentRun" in args:
            run["parentCompleteAtSubmit"] = parent_complete
        with self._lease(run_id) as lease:
            self._save(run)
            env = dict(os.environ)
            # Locate this installation even when the adapter runs outside it.
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (
                str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH"),
            )))
            env["APPLOOP_HOME"] = str(self.root.parent)
            try:
                worker = subprocess.Popen(
                    [sys.executable, "-m", "apploop.worker", str(self.project), run_id, str(lease)],
                    cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(lease,),
                )
                threading.Thread(target=worker.wait, daemon=True).start()
            except OSError:
                self._finish(run, _failure(args["scenario"], "WORKER_START_FAILED",
                                           "Could not start the run worker.", cleanup="complete"))
        return {**_status(run), "replayed": False}

    @contextmanager
    def _lease(self, run_id):
        fd = os.open(self.root / run_id / "worker.lock",
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield fd
        finally:
            # Closing, rather than unlocking, preserves the child's inherited lease.
            os.close(fd)

    def _recover(self, run):
        if run.get("report"):
            return
        try:
            with self._lease(run["runId"]):
                from .device import recover_device
                work = self.root / run["runId"] / "work"
                cleanup = "complete" if recover_device(work) else "failed"
                self._finish(run, _failure(run["params"]["scenario"], "WORKER_LOST",
                                           "Run worker exited before recording its result.", cleanup=cleanup))
        except BlockingIOError:
            pass

    def _cancel(self, run, request_id):
        operation, existing = self._find_request(request_id)
        if existing and (operation != "cancel" or existing["runId"] != run["runId"]):
            raise _Error("REQUEST_CONFLICT", "requestId is already bound to another operation or arguments.")
        if not existing:
            run["cancelRequests"].append(request_id)
            if not run.get("report"):
                run["state"] = "cancelling"
            self._save(run)
        return _status(run)

    def _finish(self, run, report):
        run_id = run["runId"]
        params = run["params"]
        report = {**report, "runId": run_id, "requestId": params["requestId"],
                  "scenario": params["scenario"], "variant": params["variant"],
                  "fresh": params["fresh"],
                  "artifacts": _index_artifacts(self.root / run_id / "work")}
        if "parentRun" in params:
            report["parentRun"] = params["parentRun"]
        if report["cleanup"] == "failed":
            report["exitCode"] = 4
        if "parentRun" in params:
            report["fixCheck"] = self._fix_check(run, report)
        run["report"] = report
        run["state"] = report["outcome"]
        self._save(run)

    def _fix_check(self, run, report):
        from .regression import compare, verdict
        if not run.get("parentCompleteAtSubmit"):
            return verdict("PARENT_NOT_COMPLETE")
        try:
            parent = self._load(report["parentRun"]).get("report")
            return compare(parent, report)
        except (_Error, OSError, KeyError, ValueError, TypeError, RecursionError):
            # A missing or damaged historical record cannot turn into a successful fix.
            return verdict("INCOMPLETE_EVIDENCE")

    def _read_artifact(self, run, args):
        artifact_id = args["artifactId"]
        offset = args["offset"]
        if not any(artifact["id"] == artifact_id for artifact in run["report"]["artifacts"]):
            raise _Error("ARTIFACT_NOT_FOUND", "Artifact does not exist in the run report.")
        try:
            with _artifacts(self.root / run["runId"] / "work") as directory:
                with _artifact(directory, artifact_id) as (fd, size):
                    data = os.pread(fd, args["limit"], offset) if offset < size else b""
        except OSError:
            raise _Error("ARTIFACT_NOT_FOUND", "Artifact is no longer available.") from None
        return {
            "runId": run["runId"], "artifactId": artifact_id, "offset": offset, "size": size,
            "data": base64.b64encode(data).decode("ascii"), "encoding": "base64",
            "eof": offset + len(data) >= size,
        }

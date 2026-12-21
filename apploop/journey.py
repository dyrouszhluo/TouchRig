"""Run a bounded set of registered RuntimeKit operations on explicit targets."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat

from . import android_sdk
from .android_emulator import SERIAL
from .android_ui import PACKAGE
from .delivery_support import write_json
from .extension_api import Fault, tool
from .runtime_contract import ENDPOINTS, _safe, public_snapshot, validate_params
from .session_protocol import (
    SESSION_ID, SessionError, digest, lease, private_directory, read_json,
)

_NAME = r"[a-z0-9][a-z0-9-]{0,63}"
_RUN_ID = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_SOURCE = Path(__file__).resolve().parent.parent
_BUNDLED_PARTS = ("examples", "journeys")
_BUILT_INS = ("runtime-login", "runtime-recovery")
_FILE_LIMIT = 32 * 1024
_REPORT_LIMIT = 1024 * 1024
_MAX_STEPS = 32
_PLATFORMS = ("ios", "android")
_LOGIN = ("signed-out", "signed-in", "expired", "unknown")
_LEVELS = ("info", "warning", "error")
_MISSING = object()


def _string(pattern, length=64):
    return {"type": "string", "pattern": pattern, "maxLength": length}


def _object(properties, required):
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


TOOLS = [
    tool("journey_list", "List project and bundled RuntimeKit journeys."),
    tool("journey_run", "Run one RuntimeKit journey on explicit iOS and/or Android targets.",
         {"name": _string(_NAME), "requestId": _string(_RUN_ID),
          "bundled": {"type": "boolean", "description": "Use the bundled journey."},
          "ios": _object({"sessionId": _string(SESSION_ID.pattern, 32)}, ["sessionId"]),
          "android": _object({"package": _string(PACKAGE, 240), "serial": _string(SERIAL.pattern, 240),
                              "leaseId": _string(r"[a-f0-9]{32}", 32),
                              "allowDevice": {"type": "boolean"}}, ["package", "serial"])},
         ("name", "requestId")),
]


def _match(value, pattern, maximum=64):
    return type(value) is str and len(value) <= maximum and re.fullmatch(pattern, value) is not None


def _require(condition, location):
    if not condition:
        raise Fault("INVALID_JOURNEY", f"Invalid journey definition at {location}.", 2)


def _keys(value, required, optional=()):
    return type(value) is dict and set(required) <= value.keys() <= set(required) | set(optional)


def _pairs(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate JSON key")
    return obj


@contextmanager
def _directory(root, components):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parents = [os.open(root, flags)]
    try:
        for component in components:
            parents.append(os.open(component, flags, dir_fd=parents[-1]))
        yield parents[-1]
    finally:
        for fd in reversed(parents):
            os.close(fd)


def _field(value):
    return type(value) is bool or type(value) is int and abs(value) < 2**53 or _safe(value)


def _fields(fields):
    return (type(fields) is dict and 0 < len(fields) <= 16
            and all(_safe(key) and _field(value) for key, value in fields.items()))


def _event(event, location):
    _require(_keys(event, ("name",), ("level", "fields")), location)
    name = event["name"]
    _require(_safe(name) or _keys(name, _PLATFORMS) and all(_safe(v) for v in name.values()), location)
    _require("level" not in event or event["level"] in _LEVELS, location)
    _require("fields" not in event or _fields(event["fields"]), location)


def _expect(expect, location):
    _require(_keys(expect, (), ("login", "route", "storage", "network", "events")) and expect, location)
    for kind, value in expect.items():
        field_path = f"{location}.{kind}"
        if kind == "login":
            _require(_keys(value, (), ("status", "alias")) and value, field_path)
            _require("status" not in value or value["status"] in _LOGIN, field_path)
            _require("alias" not in value or value["alias"] is None or _safe(value["alias"]), field_path)
        elif kind == "route":
            _require(_safe(value), field_path)
        elif kind == "storage":
            _require(_fields(value), field_path)
        elif kind == "network":
            _require(type(value) is dict and 0 < len(value) <= 8, field_path)
            for endpoint, checks in value.items():
                _require(_safe(endpoint) and _keys(checks, (), ("outcome", "hits", "misses")) and checks,
                         field_path)
                _require("outcome" not in checks or checks["outcome"] in (None, *ENDPOINTS), field_path)
                _require(all(type(checks[key]) is int and 0 <= checks[key] < 2**53
                             for key in ("hits", "misses") if key in checks), field_path)
        else:
            _require(type(value) is list and 0 < len(value) <= 8, field_path)
            for index, event in enumerate(value, 1):
                _event(event, f"{field_path}[{index}]")


def _load(project, name, bundled):
    if bundled and name not in _BUILT_INS:
        raise Fault("JOURNEY_NOT_FOUND", "No bundled journey matches the selected name.", 2)
    root, parts = (_SOURCE, _BUNDLED_PARTS) if bundled else (Path(project).resolve(), ("apploop", "journeys"))
    try:
        with _directory(root, parts) as parent:
            fd = os.open(f"{name}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                meta = os.fstat(stream.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                    raise OSError("Journey is not a regular file")
                content = stream.read(_FILE_LIMIT + 1)
    except OSError:
        raise Fault("JOURNEY_NOT_FOUND", "The selected journey file is unavailable.", 2) from None
    _require(len(content) <= _FILE_LIMIT, "file size")
    try:
        data = json.loads(content.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise Fault("INVALID_JOURNEY", "The journey must contain a UTF-8 JSON object with unique keys.", 2) from None
    _require(_keys(data, ("version", "steps")) and type(data["version"]) is int and data["version"] == 1,
             "version or top-level fields")
    _require(type(data["steps"]) is list and 0 < len(data["steps"]) <= _MAX_STEPS, "steps")
    names = set()
    for index, step in enumerate(data["steps"], 1):
        location = f"steps[{index}]"
        _require(_keys(step, ("id", "operation", "expect"), ("params",)), location)
        _require(_match(step["id"], _NAME) and step["id"] not in names, f"{location}.id")
        names.add(step["id"])
        _require(step["operation"] in ("inspect", "perform", "mock"), f"{location}.operation")
        try:
            step["params"] = validate_params("runtime", step["operation"], step.get("params", {}))
        except SessionError:
            _require(False, f"{location}.params")
        _expect(step["expect"], f"{location}.expect")
    return data


def _list(project):
    names = []
    try:
        with _directory(Path(project).resolve(), ("apploop", "journeys")) as parent, os.scandir(parent) as entries:
            for entry in entries:
                if entry.name.endswith(".json") and _match(entry.name[:-5], _NAME):
                    if entry.is_file(follow_symlinks=False):
                        names.append(entry.name[:-5])
    except FileNotFoundError:
        pass
    except OSError:
        raise Fault("JOURNEY_DIRECTORY_UNAVAILABLE", "Could not read the project journey directory.", 2) from None
    return {"journeys": [{"name": name, "bundled": False} for name in sorted(names)] +
            [{"name": name, "bundled": True} for name in _BUILT_INS]}


def _targets(args):
    if "ios" not in args and "android" not in args:
        raise Fault("INVALID_ARGUMENTS", "Select at least one explicit journey target.", 2)
    if "ios" in args:
        ios = args["ios"]
        if not _keys(ios, ("sessionId",)) or not _match(ios["sessionId"], SESSION_ID):
            raise Fault("INVALID_ARGUMENTS", "Select an existing iOS session ID.", 2)
    if "android" in args:
        android = args["android"]
        if (not _keys(android, ("package", "serial"), ("leaseId", "allowDevice"))
                or not _match(android["package"], PACKAGE, 240)
                or not _match(android["serial"], SERIAL, 240)
                or "allowDevice" in android and type(android["allowDevice"]) is not bool
                or "leaseId" in android and not _match(android["leaseId"], r"[a-f0-9]{32}")):
            raise Fault("INVALID_ARGUMENTS", "Select an explicit Android package and serial.", 2)
        if "leaseId" not in android and android.get("allowDevice") is not True:
            raise Fault("ANDROID_DEVICE_CONSENT_REQUIRED", "Select an Android lease or set allowDevice=true.", 3)
    return {platform: args[platform] for platform in _PLATFORMS if platform in args}


def _call(project, home, platform, target, identity, slot, operation, params):
    request = {"operation": operation, "params": params, "requestId": digest([identity, platform, slot])[:32]}
    if platform == "ios":
        from . import sessions
        reply = sessions.call(project, "runtime", {**target, **request})
        if reply.get("ok") is not True:
            raise Fault(reply.get("error", {}).get("code", "SESSION_ERROR"),
                        "The iOS RuntimeKit operation failed.", reply.get("exitCode", 4))
    else:
        reply = android_sdk.handle("android_runtime", {**target, **request}, project, home)
    return public_snapshot("runtime", reply.get("snapshot"))


def _equal(value, expected):
    return type(value) is type(expected) and value == expected


def _checks(snapshot, expected, platform, previous_sequence):
    def fields(values, checks, prefix):
        return [{"field": prefix + key, "passed": _equal(values.get(key, _MISSING), value)}
                for key, value in checks.items()]

    result = fields(snapshot, {"route": expected["route"]}, "") if "route" in expected else []
    for group in ("login", "storage"):
        result.extend(fields(snapshot[group], expected.get(group, {}), group + "."))
    for endpoint, checks in expected.get("network", {}).items():
        result.extend(fields(snapshot["network"].get(endpoint, {}), checks, f"network.{endpoint}."))
    for index, event in enumerate(expected.get("events", []), 1):
        name = event["name"]
        name = name[platform] if type(name) is dict else name
        row = next((row for row in snapshot["logs"] if row["sequence"] > previous_sequence
                    and row["event"] == name and ("level" not in event or row["level"] == event["level"])
                    and all(_equal(row["fields"].get(key, _MISSING), value)
                            for key, value in event.get("fields", {}).items())), None)
        result.append({"field": f"events[{index}]", "passed": row is not None,
                       **({"sequence": row["sequence"]} if row is not None else {})})
    return result


def _failed(error, stage):
    code = error.code
    return {"code": code if _match(code, r"[A-Z_]{1,64}") else "JOURNEY_TARGET_ERROR",
            "exitCode": error.exit_code if error.exit_code in (1, 2, 3, 4) else 4, "stage": stage}


def _run_target(project, home, platform, target, identity, steps):
    target_key = [target["sessionId"]] if platform == "ios" else [target["serial"], target["package"]]
    lock = home / "journeys" / f"target-{digest([platform, target_key])}.lock"

    def call(slot, operation, params=None):
        return _call(project, home, platform, target, identity, slot, operation, params or {})

    result = {"platform": platform, "steps": [], "exitCode": 0, "cleanup": {"status": "not-started"}}
    try:
        with lease(lock, nonblocking=True):
            try:
                previous = call("setup", "reset")
            except (Fault, SessionError) as error:
                result["failure"] = _failed(error, "setup")
                result["exitCode"] = result["failure"]["exitCode"]
                return result
            try:
                for index, step in enumerate(steps, 1):
                    detail = {"step": step["id"], "index": index, "operation": step["operation"]}
                    result["steps"].append(detail)
                    try:
                        snapshot = call(index, step["operation"], step["params"])
                        previous_sequence = max((row["sequence"] for row in previous["logs"]), default=-1)
                        detail["checks"] = _checks(snapshot, step["expect"], platform, previous_sequence)
                        if not all(check["passed"] for check in detail["checks"]):
                            raise Fault("JOURNEY_ASSERTION_FAILED", "A RuntimeKit assertion failed.", 1)
                        previous = snapshot
                        detail["passed"] = True
                    except (Fault, SessionError) as error:
                        detail.update(passed=False, error=_failed(error, "step"))
                        result["failure"] = {**detail["error"], "step": step["id"], "index": index}
                        result["exitCode"] = detail["error"]["exitCode"]
                        break
            finally:
                try:
                    call("cleanup", "reset")
                    result["cleanup"] = {"status": "passed"}
                except (Fault, SessionError) as error:
                    failure = _failed(error, "cleanup")
                    result["cleanup"] = {"status": "failed", "error": failure}
                    result.setdefault("failure", failure)
                    result["exitCode"] = max(result["exitCode"], failure["exitCode"])
    except BlockingIOError:
        result["failure"] = {"code": "JOURNEY_TARGET_BUSY", "exitCode": 3, "stage": "setup"}
        result["exitCode"] = 3
    return result


def _run(project, home, name, request_id, bundled, targets, journey):
    home = Path(home)
    directory = private_directory(home / "journeys", create=True)
    identity = digest([str(Path(project).resolve()), request_id])
    fingerprint = digest([name, bundled, journey, targets])
    receipt = directory / f"{identity}.json"
    try:
        with lease(directory / f"{identity}.lock", nonblocking=True):
            saved = read_json(receipt, _REPORT_LIMIT)
            if saved is not None:
                if saved.get("fingerprint") != fingerprint:
                    raise Fault("JOURNEY_REQUEST_CONFLICT", "The request ID already names different journey inputs.", 2)
                if "result" not in saved:
                    raise Fault("JOURNEY_INTERRUPTED", "The request ended without a receipt. Use a new request ID.", 3)
                return {**saved["result"], "replayed": True}
            if receipt.exists():
                raise Fault("JOURNEY_STORAGE_FAILED", "The private journey receipt is invalid.", 4)
            write_json(receipt, {"fingerprint": fingerprint})
            results = [_run_target(project, home, platform, target, identity, journey["steps"])
                       for platform, target in targets.items()]
            code = max(target["exitCode"] for target in results)
            result = {"ok": code == 0, "exitCode": code, "journey": name, "bundled": bundled,
                      "targets": results, "replayed": False}
            write_json(receipt, {"fingerprint": fingerprint, "result": result})
            return result
    except BlockingIOError:
        raise Fault("JOURNEY_REQUEST_BUSY", "A run with this request ID is in progress.", 3) from None
    except OSError:
        raise Fault("JOURNEY_STORAGE_FAILED", "Could not read or persist the private journey receipt.", 4) from None


def handle(name, args, project, home):
    if name == "journey_list" and args == {}:
        return _list(project)
    if name != "journey_run":
        raise Fault("UNKNOWN_TOOL", "Unknown journey operation.", 2)
    if (not _keys(args, ("name", "requestId"), ("bundled", *_PLATFORMS))
            or not _match(args["name"], _NAME) or not _match(args["requestId"], _RUN_ID)
            or type(args.get("bundled", False)) is not bool):
        raise Fault("INVALID_ARGUMENTS", "Invalid journey name, request ID, or selection.", 2)
    targets = _targets(args)
    bundled = args.get("bundled", False)
    journey = _load(project, args["name"], bundled)
    return _run(project, home, args["name"], args["requestId"], bundled, targets, journey)
